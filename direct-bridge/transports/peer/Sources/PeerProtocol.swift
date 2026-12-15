import Foundation
import Network
import Security
import CryptoKit

/// All callbacks are delivered on the owning component's serial queue.
public enum PeerProtocol {
    public static let serviceType = "_gstpeer._tcp"
    public static let connectionLimit = 8
    public static let handshakeTimeout: TimeInterval = 8

    public static func validateToken(_ token: String) throws {
        guard (16...256).contains(token.utf8.count), token.utf8.allSatisfy({
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }) else { throw PeerError.invalidConfiguration }
    }

    public static func secureParameters(token: String) throws -> NWParameters {
        try validateToken(token)
        let key = HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: Data(token.utf8)),
            salt: Data("GenshinStream.peer.v1".utf8), info: Data("TLS-PSK".utf8), outputByteCount: 32)
        let psk = key.withUnsafeBytes { DispatchData(bytes: $0) }
        let identity = Data("gstpeer-v1".utf8).withUnsafeBytes { DispatchData(bytes: $0) }
        let tls = NWProtocolTLS.Options()
        sec_protocol_options_add_pre_shared_key(tls.securityProtocolOptions, psk as __DispatchData, identity as __DispatchData)
        // Apple's NWConnection TLS-PSK supports TLS 1.2, not TLS 1.3 (TN3213).
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv12)
        sec_protocol_options_set_max_tls_protocol_version(tls.securityProtocolOptions, .TLSv12)
        sec_protocol_options_append_tls_ciphersuite(tls.securityProtocolOptions,
            tls_ciphersuite_t(rawValue: UInt16(TLS_PSK_WITH_AES_128_GCM_SHA256))!)
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.connectionTimeout = 8
        let result = NWParameters(tls: tls, tcp: tcp)
        result.includePeerToPeer = true
        return result
    }

    static func tcpParameters(loopbackPort: UInt16? = nil) -> NWParameters {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.connectionTimeout = 8
        let result = NWParameters(tls: nil, tcp: tcp)
        if let port = loopbackPort {
            result.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: port)!)
        }
        return result
    }
}

public enum PeerError: Error, LocalizedError {
    case invalidConfiguration, invalidHTTP, headersTooLarge, connectionLimit, stopped
    public var errorDescription: String? {
        switch self {
        case .invalidConfiguration: return "附近连接参数无效。"
        case .invalidHTTP: return "附近连接请求未通过协议校验。"
        case .headersTooLarge: return "附近连接请求超过大小限制。"
        case .connectionLimit: return "附近连接数达到上限。"
        case .stopped: return "附近连接已停止。"
        }
    }
}

/// Interface names describe available path interfaces, not proof of AWDL/P2P.
/// This object deliberately excludes addresses, service names, and credentials.
public struct PeerPathEvidence: Codable, Sendable {
    public let status: String
    public let usesWiFi: Bool
    public let usesWiredEthernet: Bool
    public let usesCellular: Bool
    public let usesLoopback: Bool
    public let usesOther: Bool
    public let availableInterfaceNames: [String]
    public let isExpensive: Bool
    public let isConstrained: Bool
    public let peerToPeerAllowed: Bool
    public let directPeerToPeerVerified: Bool

    public init(_ path: NWPath) {
        status = String(describing: path.status)
        usesWiFi = path.usesInterfaceType(.wifi)
        usesWiredEthernet = path.usesInterfaceType(.wiredEthernet)
        usesCellular = path.usesInterfaceType(.cellular)
        usesLoopback = path.usesInterfaceType(.loopback)
        usesOther = path.usesInterfaceType(.other)
        availableInterfaceNames = path.availableInterfaces.map(\.name).sorted()
        isExpensive = path.isExpensive
        isConstrained = path.isConstrained
        peerToPeerAllowed = true
        directPeerToPeerVerified = false
    }
}

/// Parses requests only. Responses (including the native media body) are streamed
/// without decoding. Absolute URLs, CONNECT, upgrades, chunking, ambiguous headers,
/// and non-native endpoints never reach the single fixed upstream.
struct PeerHTTPRewriter {
    static let maximumHeader = 16_384
    static let maximumBody = 8_192
    private var buffer = Data()
    private var bodyRemaining = 0
    private let authority: String
    private let token: String

    init(upstreamHost: String = "127.0.0.1", upstreamPort: UInt16, token: String) {
        authority = "\(upstreamHost):\(upstreamPort)"
        self.token = token
    }

    mutating func append(_ input: Data) throws -> Data {
        guard input.count <= 65_536 else { throw PeerError.headersTooLarge }
        buffer.append(input)
        var output = Data()
        while !buffer.isEmpty {
            if bodyRemaining > 0 {
                let count = min(bodyRemaining, buffer.count)
                output.append(buffer.prefix(count))
                buffer.removeFirst(count); bodyRemaining -= count
                continue
            }
            guard let boundary = buffer.range(of: Data([13, 10, 13, 10])) else {
                guard buffer.count <= Self.maximumHeader else { throw PeerError.headersTooLarge }
                break
            }
            let size = buffer.distance(from: buffer.startIndex, to: boundary.upperBound)
            guard size <= Self.maximumHeader else { throw PeerError.headersTooLarge }
            let header = Data(buffer.prefix(size))
            buffer.removeFirst(size)
            guard header.allSatisfy({ $0 == 9 || $0 == 10 || $0 == 13 || (32...126).contains($0) }),
                  let text = String(data: header, encoding: .ascii) else { throw PeerError.invalidHTTP }
            let lines = text.components(separatedBy: "\r\n")
            let request = lines[0].split(separator: " ", omittingEmptySubsequences: false)
            guard request.count == 3, request[2] == "HTTP/1.1" else { throw PeerError.invalidHTTP }
            let method = String(request[0]), path = String(request[1])
            let allowed = (method == "GET" && ["/status", "/native/status", "/native/stream"].contains(path)) ||
                (method == "POST" && ["/session", "/frame", "/reset"].contains(path))
            guard allowed else { throw PeerError.invalidHTTP }
            var fields: [(String, String)] = []
            var seen = Set<String>()
            for line in lines.dropFirst() where !line.isEmpty {
                guard let colon = line.firstIndex(of: ":"), colon != line.startIndex,
                      line.first != " ", line.first != "\t" else { throw PeerError.invalidHTTP }
                let name = String(line[..<colon]).lowercased()
                guard name.utf8.allSatisfy({ (97...122).contains($0) || (48...57).contains($0) || $0 == 45 }),
                      seen.insert(name).inserted else { throw PeerError.invalidHTTP }
                let value = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                guard !value.contains("\r"), !value.contains("\n"),
                      name != "transfer-encoding", name != "upgrade", name != "expect" else { throw PeerError.invalidHTTP }
                fields.append((name, value))
            }
            let map = Dictionary(uniqueKeysWithValues: fields)
            guard map["host"] != nil, map["x-session-token"] == token else { throw PeerError.invalidHTTP }
            if let origin = map["origin"], origin != "http://\(map["host"]!)" { throw PeerError.invalidHTTP }
            if let connection = map["connection"], connection.lowercased().split(separator: ",").contains(where: { $0.trimmingCharacters(in: .whitespaces) == "upgrade" }) { throw PeerError.invalidHTTP }
            let length: Int
            if let raw = map["content-length"] {
                guard !raw.isEmpty, raw.utf8.allSatisfy({ (48...57).contains($0) }), raw.count <= 5,
                      let value = Int(raw), value <= Self.maximumBody else { throw PeerError.invalidHTTP }
                length = value
            } else {
                guard method == "GET" else { throw PeerError.invalidHTTP }
                length = 0
            }
            guard method == "POST" || length == 0 else { throw PeerError.invalidHTTP }
            var rewritten = "\(method) \(path) HTTP/1.1\r\nHost: \(authority)\r\nOrigin: http://\(authority)\r\n"
            for (name, value) in fields where name != "host" && name != "origin" {
                rewritten += "\(name): \(value)\r\n"
            }
            rewritten += "\r\n"
            output.append(Data(rewritten.utf8))
            bodyRemaining = length
        }
        return output
    }

    var hasPartialRequest: Bool { !buffer.isEmpty || bodyRemaining > 0 }
}
