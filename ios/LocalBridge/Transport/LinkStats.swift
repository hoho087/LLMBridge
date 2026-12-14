import Foundation
@preconcurrency import WebRTC

/// How the data actually flows, derived from the candidate pair ICE selected.
///
/// The primary category comes from the candidate *types* (what ICE knows); the address
/// scope is only a refinement, because host <-> host does not imply "same LAN" — two hosts
/// with globally routable IPv6 addresses also pair as host <-> host.
enum LinkMode: Equatable {
    case directHost(AddressScope)   // host <-> host: no NAT mapping involved
    case directReflexive            // srflx/prflx: NAT traversal (hole punching) succeeded
    case relay                      // a relay candidate: packets go through TURN on the VPS

    enum AddressScope: Equatable {
        case lan        // RFC 1918, IPv6 ULA (except Tailscale), link-local
        case vpn        // Tailscale / CGNAT range: an overlay tunnel, not the physical network
        case global     // publicly routable (typically IPv6)
        case unknown
    }

    var isRelay: Bool { self == .relay }

    var title: String {
        switch self {
        case .directHost(.lan): return "直連・Host（區網）"
        case .directHost(.vpn): return "直連・Host（VPN 隧道）"
        case .directHost(.global): return "直連・Host（公網位址）"
        case .directHost(.unknown): return "直連・Host"
        case .directReflexive: return "直連・NAT 穿透"
        case .relay: return "中繼・TURN"
        }
    }

    var explanation: String {
        switch self {
        case .directHost(.lan):
            return "兩端以本機網卡位址直接連線，位址屬於區域網路，封包不經過 NAT 也不經過 VPS。"
        case .directHost(.vpn):
            return "兩端以 VPN（例如 Tailscale）位址直接連線：走的是 VPN 的隧道，而不是 ICE 的 NAT 穿透。"
        case .directHost(.global):
            return "兩端以可公開路由的位址（通常是 IPv6）直接連線，不需要 NAT 穿透，封包不經過 VPS。"
        case .directHost(.unknown):
            return "兩端以本機網卡位址直接連線，封包不經過 VPS。"
        case .directReflexive:
            return "透過 STUN 得知 NAT 對外位址並成功打洞，封包直接在兩端之間傳送，不經過 VPS。"
        case .relay:
            return "直連失敗，封包經 VPS 上的 TURN 轉送；內容仍以 DTLS 端對端加密，VPS 無法解讀。"
        }
    }

    static func scope(of address: String?) -> AddressScope {
        guard let raw = address?.lowercased(), !raw.isEmpty else { return .unknown }
        if raw.contains(":") {                                   // IPv6
            if raw.hasPrefix("fd7a:115c:a1e0:") { return .vpn }   // Tailscale ULA
            if raw.hasPrefix("fc") || raw.hasPrefix("fd") || raw.hasPrefix("fe80:") { return .lan }
            return .global
        }
        let o = raw.split(separator: ".").compactMap { Int($0) }
        guard o.count == 4 else { return .unknown }
        if o[0] == 100 && (64...127).contains(o[1]) { return .vpn }           // 100.64.0.0/10 (Tailscale, CGNAT)
        if o[0] == 10 || (o[0] == 172 && (16...31).contains(o[1])) || (o[0] == 192 && o[1] == 168)
            || (o[0] == 169 && o[1] == 254) { return .lan }
        return .global
    }
}

struct CandidateInfo: Equatable {
    var type: String            // host | srflx | prflx | relay
    var address: String?
    var port: Int?
    var transport: String?      // udp | tcp
    var relayProtocol: String?  // for relay candidates: how we reach the TURN server
    var networkType: String?    // wifi | cellular | ... (local candidates only)

    var summary: String {
        var s = type
        if let address { s += "  \(address)" + (port.map { ":\($0)" } ?? "") }
        if let transport { s += "  \(transport)" }
        if let relayProtocol { s += " (TURN/\(relayProtocol))" }
        return s
    }
}

struct LinkStats: Equatable {
    var iceRttMs: Double?       // from STUN consent checks on the selected pair
    var local: CandidateInfo
    var remote: CandidateInfo
    var bytesSent: Int64
    var bytesReceived: Int64

    var mode: LinkMode {
        if local.type == "relay" || remote.type == "relay" { return .relay }
        if local.type == "host" && remote.type == "host" {
            let scopes = [LinkMode.scope(of: local.address), LinkMode.scope(of: remote.address)]
            if scopes.contains(.vpn) { return .directHost(.vpn) }
            if scopes.allSatisfy({ $0 == .lan }) { return .directHost(.lan) }
            if scopes.contains(.global) { return .directHost(.global) }
            return .directHost(.unknown)
        }
        return .directReflexive
    }

    /// Read the selected candidate pair from the W3C WebRTC stats report.
    static func from(_ report: RTCStatisticsReport) -> LinkStats? {
        let stats = report.statistics
        var pair: RTCStatistics?
        if let transport = stats.values.first(where: { $0.type == "transport" }),
           let id = transport.values["selectedCandidatePairId"] as? String {
            pair = stats[id]
        }
        if pair == nil {
            pair = stats.values.first {
                $0.type == "candidate-pair"
                    && ($0.values["nominated"] as? NSNumber)?.boolValue == true
                    && ($0.values["state"] as? String) == "succeeded"
            }
        }
        guard let pair,
              let local = stats[pair.values["localCandidateId"] as? String ?? ""],
              let remote = stats[pair.values["remoteCandidateId"] as? String ?? ""] else { return nil }

        func candidate(_ s: RTCStatistics) -> CandidateInfo {
            CandidateInfo(
                type: s.values["candidateType"] as? String ?? "?",
                address: (s.values["address"] as? String) ?? (s.values["ip"] as? String),
                port: (s.values["port"] as? NSNumber)?.intValue,
                transport: s.values["protocol"] as? String,
                relayProtocol: s.values["relayProtocol"] as? String,
                networkType: s.values["networkType"] as? String
            )
        }

        return LinkStats(
            iceRttMs: (pair.values["currentRoundTripTime"] as? NSNumber).map { $0.doubleValue * 1000 },
            local: candidate(local),
            remote: candidate(remote),
            bytesSent: (pair.values["bytesSent"] as? NSNumber)?.int64Value ?? 0,
            bytesReceived: (pair.values["bytesReceived"] as? NSNumber)?.int64Value ?? 0
        )
    }
}
