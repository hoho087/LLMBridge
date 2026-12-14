import Foundation

struct RPCError: LocalizedError {
    let code: Int
    let message: String

    var errorDescription: String? { message }

    static let notConnected = RPCError(code: -1, message: "尚未連線")
    static let timeout = RPCError(code: -2, message: "請求逾時")
    static let disconnected = RPCError(code: -3, message: "連線中斷")
}

/// JSON-RPC 2.0 over the DataChannel: matches responses to requests by id and
/// fans notifications (no id) out to subscribers.
@MainActor
final class RPCClient {
    private var link: PeerLink?
    private var nextID = 1
    private var pending: [Int: CheckedContinuation<Data, Error>] = [:]
    private var subscribers: [UUID: (String, Data) -> Void] = [:]

    let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    var isReady: Bool { link?.channel.readyState == .open }

    func attach(_ link: PeerLink) {
        self.link = link
        link.onMessage = { [weak self] data in
            Task { @MainActor in self?.receive(data) }
        }
    }

    func detach() {
        link = nil
        let waiting = pending
        pending.removeAll()
        for (_, cont) in waiting { cont.resume(throwing: RPCError.disconnected) }
    }

    /// Call a method and decode its `result` into T.
    func call<T: Decodable>(_ method: String, _ params: [String: Any] = [:], as type: T.Type = T.self,
                            timeout: Double = 30) async throws -> T {
        let data = try await callRaw(method, params, timeout: timeout)
        return try decoder.decode(T.self, from: data)
    }

    func callRaw(_ method: String, _ params: [String: Any], timeout: Double) async throws -> Data {
        guard let link, link.channel.readyState == .open else { throw RPCError.notConnected }
        let id = nextID
        nextID += 1
        let body = try JSONSerialization.data(withJSONObject: [
            "jsonrpc": "2.0", "id": id, "method": method, "params": params,
        ] as [String: Any])

        return try await withCheckedThrowingContinuation { cont in
            pending[id] = cont
            guard link.send(body) else {
                pending.removeValue(forKey: id)
                cont.resume(throwing: RPCError.disconnected)
                return
            }
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(timeout))
                if let cont = self?.pending.removeValue(forKey: id) {
                    cont.resume(throwing: RPCError.timeout)
                }
            }
        }
    }

    /// Subscribe to notifications. The handler gets the method name and the raw `params` JSON.
    func subscribe(_ handler: @escaping (String, Data) -> Void) -> UUID {
        let token = UUID()
        subscribers[token] = handler
        return token
    }

    func unsubscribe(_ token: UUID?) {
        if let token { subscribers.removeValue(forKey: token) }
    }

    private func receive(_ data: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        if let id = (obj["id"] as? NSNumber)?.intValue {
            guard let cont = pending.removeValue(forKey: id) else { return }
            if let error = obj["error"] as? [String: Any] {
                cont.resume(throwing: RPCError(code: (error["code"] as? NSNumber)?.intValue ?? 0,
                                               message: error["message"] as? String ?? "error"))
            } else {
                let result = obj["result"] ?? NSNull()
                let raw = (try? JSONSerialization.data(withJSONObject: result, options: [.fragmentsAllowed])) ?? Data("null".utf8)
                cont.resume(returning: raw)
            }
        } else if let method = obj["method"] as? String {
            let params = obj["params"] ?? [String: Any]()
            let raw = (try? JSONSerialization.data(withJSONObject: params)) ?? Data("{}".utf8)
            for handler in subscribers.values { handler(method, raw) }
        }
    }
}
