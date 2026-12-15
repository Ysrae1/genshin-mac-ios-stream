import Foundation
import Darwin

/// CLI integration entry point. Build separately from the iPhone target.
/// Reads only the private session file; credentials never enter argv or logs.
#if !PEER_HOST_TESTS
@main
#endif
struct PeerHostMain {
    struct Session: Decodable {
        let host: String
        let port: UInt16
        let token: String
        let pid: Int32
        let expires_at: Double
    }

    static func read(_ url: URL) throws -> Session {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        guard let permissions = attributes[.posixPermissions] as? NSNumber,
              permissions.intValue & 0o077 == 0,
              ((attributes[.size] as? NSNumber)?.intValue ?? 65_537) <= 65_536 else {
            throw PeerError.invalidConfiguration
        }
        let value = try JSONDecoder().decode(Session.self, from: Data(contentsOf: url))
        guard value.pid > 1, kill(value.pid, 0) == 0,
              value.expires_at.isFinite, value.expires_at > Date().timeIntervalSince1970 else {
            throw PeerError.invalidConfiguration
        }
        return value
    }

    final class StatusWriter {
        let url: URL?
        private let lock = NSLock()
        private var latest: [String: Any] = ["ready": false]
        init(url: URL?) { self.url = url }
        func emit(_ object: [String: Any]) {
            lock.lock(); defer { lock.unlock() }
            for (key, value) in object { latest[key] = value }
            latest["updated_at"] = Date().timeIntervalSince1970
            if object["event"] as? String == "ready" { latest["ready"] = true }
            if object["event"] as? String == "stopped" { latest["ready"] = false }
            if let data = try? JSONSerialization.data(withJSONObject: object, options: .sortedKeys),
               let text = String(data: data, encoding: .utf8) { print(text) }
            guard let url else { return }
            let temporary = url.deletingLastPathComponent().appendingPathComponent(".peer-status-" + UUID().uuidString)
            do {
                let data = try JSONSerialization.data(withJSONObject: latest, options: .sortedKeys)
                guard FileManager.default.createFile(atPath: temporary.path, contents: nil,
                    attributes: [.posixPermissions: NSNumber(value: 0o600)]) else { throw PeerError.invalidConfiguration }
                let handle = try FileHandle(forWritingTo: temporary)
                do { try handle.write(contentsOf: data); try handle.close() }
                catch { try? handle.close(); throw error }
                guard rename(temporary.path, url.path) == 0 else { throw PeerError.invalidConfiguration }
            } catch {
                try? FileManager.default.removeItem(at: temporary)
                fputs("Peer status file write failed.\n", stderr)
            }
        }
    }

    static func main() {
        setbuf(stdout, nil)
        let args = Array(CommandLine.arguments.dropFirst())
        guard (args.count == 2 || args.count == 4), args[0] == "--session-file",
              args.count == 2 || args[2] == "--status-file" else {
            fputs("Usage: peer-host --session-file /private/path/session.json [--status-file /private/status.json]\n", stderr)
            exit(2)
        }
        do {
            let url = URL(fileURLWithPath: args[1])
            let statusURL = args.count == 4 ? URL(fileURLWithPath: args[3]) : nil
            guard statusURL?.standardizedFileURL != url.standardizedFileURL else { throw PeerError.invalidConfiguration }
            let session = try read(url)
            let writer = StatusWriter(url: statusURL)
            let emit: ([String: Any]) -> Void = writer.emit
            emit(["event": "starting", "p2p_allowed": true, "p2p_verified": false])
            let gateway = try PeerHostGateway(upstreamHost: session.host == "0.0.0.0" ? "127.0.0.1" : session.host,
                upstreamPort: session.port, token: session.token)
            gateway.onReady = { port, name in emit(["event": "ready", "port": port, "service_name": name,
                "service_type": PeerProtocol.serviceType, "p2p_allowed": true, "p2p_verified": false]) }
            gateway.onState = { value in emit(["event": "state", "message": value]) }
            gateway.onPath = { value in
                if let data = try? JSONEncoder().encode(value),
                   let object = try? JSONSerialization.jsonObject(with: data) {
                    emit(["event": "path", "evidence": object])
                }
            }
            let stop: (String) -> Void = { reason in
                gateway.stop(); emit(["event": "stopped", "reason": reason])
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { exit(0) }
            }
            gateway.onFailure = { reason in stop(reason) }
            let timer = DispatchSource.makeTimerSource(queue: .main)
            timer.schedule(deadline: .now() + 2, repeating: 2)
            timer.setEventHandler {
                guard let current = try? read(url), current.host == session.host,
                      current.port == session.port, current.token == session.token,
                      current.pid == session.pid else { stop("session_ended_or_changed"); return }
            }
            timer.resume()
            let signals = [SIGTERM, SIGINT].map { number -> DispatchSourceSignal in
                signal(number, SIG_IGN)
                let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
                source.setEventHandler { stop("signal") }
                source.resume()
                return source
            }
            gateway.start()
            withExtendedLifetime((gateway, timer, signals)) { dispatchMain() }
        } catch {
            // Deliberately do not print decoding/file errors that can embed secrets.
            fputs("Peer host configuration rejected; verify active private session file.\n", stderr)
            exit(2)
        }
    }
}
