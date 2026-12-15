import Foundation
import Darwin

/// A public locator and certificate pin. It contains no media/session credential
/// and is useful while the game and capture service are both stopped.
struct TrustInvitation: Equatable {
    let hostID: String
    let serviceName: String
    let domain: String
    let endpoint: URL
    let url: URL

    static func validHostID(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }
    static func localHost(_ input: String) -> String? {
        let host = input.lowercased()
        if host.hasSuffix(".local") || host.hasSuffix(".local.") {
            let canonical = host.hasSuffix(".") ? String(host.dropLast()) : host
            let labels = canonical.split(separator: ".", omittingEmptySubsequences: false)
            guard canonical.utf8.count <= 253, labels.count >= 2,
                  labels.allSatisfy({ label in
                      !label.isEmpty && label.utf8.count <= 63 && label.first != "-" && label.last != "-" &&
                      label.utf8.allSatisfy { (97...122).contains($0) || (48...57).contains($0) || $0 == 45 }
                  }) else { return nil }
            return canonical
        }
        let fields = host.split(separator: ".", omittingEmptySubsequences: false)
        guard fields.count == 4 else { return nil }
        let numbers = fields.compactMap { field -> Int? in
            guard !field.isEmpty, field.utf8.allSatisfy({ (48...57).contains($0) }),
                  field.count == 1 || field.first != "0", let number = Int(field), (0...255).contains(number) else { return nil }
            return number
        }
        guard numbers.count == 4,
              numbers[0] == 10 || (numbers[0] == 172 && (16...31).contains(numbers[1])) ||
              (numbers[0] == 192 && numbers[1] == 168) || (numbers[0] == 169 && numbers[1] == 254) else { return nil }
        return numbers.map(String.init).joined(separator: ".")
    }
    /// Prefer an already resolved LAN IPv4, then a link-local IPv4, so the
    /// address method also works without a later mDNS hostname lookup.
    static func endpointHost(hostname: String?, addresses: [Data]) -> String? {
        let ipv4 = Set(addresses.compactMap { data -> String? in
            guard data.count >= MemoryLayout<sockaddr_in>.size else { return nil }
            var address = sockaddr_in()
            _ = withUnsafeMutableBytes(of: &address) { data.copyBytes(to: $0) }
            guard address.sin_family == sa_family_t(AF_INET) else { return nil }
            let host = withUnsafeBytes(of: address.sin_addr.s_addr) { $0.map(String.init).joined(separator: ".") }
            return localHost(host)
        }).sorted { lhs, rhs in
            let leftLink = lhs.hasPrefix("169.254.")
            let rightLink = rhs.hasPrefix("169.254.")
            if leftLink != rightLink { return !leftLink }
            return lhs < rhs
        }
        if let host = ipv4.first { return host }
        return hostname.flatMap(localHost)
    }
    init?(hostname: String, port: Int, hostID: String, serviceName: String, domain: String) {
        guard let host = Self.localHost(hostname), (1...65535).contains(port), Self.validHostID(hostID),
              domain == "local.", !serviceName.isEmpty, serviceName.utf8.count <= 128,
              serviceName.unicodeScalars.allSatisfy({ !CharacterSet.controlCharacters.contains($0) }) else { return nil }
        var address = URLComponents()
        address.scheme = "https"; address.host = host; address.port = port; address.path = "/"
        guard let endpoint = address.url else { return nil }
        var fragment = URLComponents()
        fragment.queryItems = [URLQueryItem(name: "gs-pair", value: "1"),
            URLQueryItem(name: "host_id", value: hostID), URLQueryItem(name: "service", value: serviceName),
            URLQueryItem(name: "domain", value: domain)]
        address.percentEncodedFragment = fragment.percentEncodedQuery
        guard let url = address.url else { return nil }
        self.hostID = hostID; self.serviceName = serviceName; self.domain = domain
        self.endpoint = endpoint; self.url = url
    }
}

/// Reads this app's existing advertisement. No network settings, route probes,
/// game/window enumeration, or service startup are used to produce the address.
final class TrustInvitationResolver: NSObject, NetServiceBrowserDelegate, NetServiceDelegate {
    var onChange: ((TrustInvitation?) -> Void)?
    var onError: ((String) -> Void)?
    private var expectedHostID: String?
    private var browser: NetServiceBrowser?
    private var services: [NetService] = []
    private var invitations: [String: TrustInvitation] = [:]
    func start(hostID: String) {
        guard TrustInvitation.validHostID(hostID) else { stop(); return }
        guard expectedHostID != hostID else { return }
        stop(); expectedHostID = hostID
        let browser = NetServiceBrowser(); self.browser = browser
        browser.delegate = self; browser.includesPeerToPeer = true
        browser.searchForServices(ofType: "_genshin-start._tcp.", inDomain: "local.")
    }
    func stop() {
        browser?.stop(); browser?.delegate = nil; browser = nil
        services.forEach { $0.stop(); $0.delegate = nil }
        services.removeAll(); invitations.removeAll(); expectedHostID = nil
        onChange?(nil)
    }
    private func key(_ service: NetService) -> String { service.domain + "\n" + service.name }
    private func publish() {
        onChange?(invitations.sorted { $0.key < $1.key }.first?.value)
    }
    func netServiceBrowser(_ browser: NetServiceBrowser, didFind service: NetService, moreComing: Bool) {
        guard browser === self.browser else { return }
        services.append(service); service.delegate = self; service.includesPeerToPeer = true
        service.resolve(withTimeout: 5)
    }
    func netServiceBrowser(_ browser: NetServiceBrowser, didRemove service: NetService, moreComing: Bool) {
        guard browser === self.browser else { return }
        services.filter { key($0) == key(service) }.forEach { $0.stop(); $0.delegate = nil }
        services.removeAll { key($0) == key(service) }
        invitations.removeValue(forKey: key(service)); publish()
    }
    func netServiceBrowser(_ browser: NetServiceBrowser, didNotSearch errorDict: [String: NSNumber]) {
        guard browser === self.browser else { return }
        let hostID = expectedHostID
        stop()
        // A failed browse needs an explicit refresh, not a new browse every
        // status-poll tick (which could repeatedly surface system prompts).
        expectedHostID = hostID
        onError?("暂时无法读取本机配对地址，请稍后刷新。")
    }
    func netService(_ service: NetService, didNotResolve errorDict: [String: NSNumber]) {
        guard services.contains(where: { $0 === service }), invitations.isEmpty else { return }
        onError?("配对地址尚未就绪，可刷新重试；证书连接仍可发现这台 Mac。")
    }
    func netServiceDidResolveAddress(_ service: NetService) {
        guard services.contains(where: { $0 === service }), let expectedHostID,
              let data = service.txtRecordData() else { return }
        let txt = NetService.dictionary(fromTXTRecord: data)
        guard txt["protocol"] == Data("1".utf8), txt["host_id"] == Data(expectedHostID.utf8),
              let hostname = TrustInvitation.endpointHost(hostname: service.hostName, addresses: service.addresses ?? []),
              let invitation = TrustInvitation(hostname: hostname, port: service.port, hostID: expectedHostID,
                  serviceName: service.name, domain: service.domain) else { return }
        invitations[key(service)] = invitation; publish()
    }
}
