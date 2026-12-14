import Foundation
@preconcurrency import WebRTC

/// How the data actually flows, derived from the candidate pair ICE selected.
enum LinkMode: Equatable {
    case lan        // host <-> host: same network, no NAT in between
    case p2p        // involves srflx/prflx: NAT traversal succeeded, still end-to-end
    case relay      // a relay candidate: packets go through TURN on the VPS (still DTLS-encrypted)

    var title: String {
        switch self {
        case .lan: return "直連・區網"
        case .p2p: return "直連・NAT 穿透"
        case .relay: return "中繼・TURN"
        }
    }

    var explanation: String {
        switch self {
        case .lan: return "兩端在同一個網路，封包不經過 NAT 也不經過 VPS。"
        case .p2p: return "透過 STUN 得知 NAT 對外位址並成功打洞，封包直接在兩端之間傳送，不經過 VPS。"
        case .relay: return "直連失敗，封包經 VPS 上的 TURN 轉送；內容仍以 DTLS 端對端加密，VPS 無法解讀。"
        }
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
        if local.type == "host" && remote.type == "host" { return .lan }
        return .p2p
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
