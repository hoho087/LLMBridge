import Foundation

enum LinkError: LocalizedError {
    case timeout(String)
    case revoked
    case server(String)
    case protocolError(String)
    case answerSignatureInvalid
    case webrtc(String)
    case closed

    var errorDescription: String? {
        switch self {
        case .timeout(let what): return "逾時：\(what)"
        case .revoked: return "此裝置已被撤銷授權"
        case .server(let msg): return "伺服器錯誤：\(msg)"
        case .protocolError(let msg): return "信令協定錯誤：\(msg)"
        case .answerSignatureInvalid: return "answer 簽章驗證失敗，可能遭到中間人竄改，已中止連線"
        case .webrtc(let msg): return "WebRTC：\(msg)"
        case .closed: return "連線已關閉"
        }
    }
}

/// A thread-safe boolean, set once.
final class Flag: @unchecked Sendable {
    private let lock = NSLock()
    private var isSet = false
    func set() { lock.withLock { isSet = true } }
    var value: Bool { lock.withLock { isSet } }
}

/// The signaling WebSocket (wss://<server>/ws/signal). Lives only until the DataChannel opens.
final class SignalingClient {
    private let task: URLSessionWebSocketTask

    init(baseURL: URL) {
        var comps = URLComponents(url: baseURL.appending(path: "ws/signal"), resolvingAgainstBaseURL: false)!
        comps.scheme = baseURL.scheme == "https" ? "wss" : "ws"
        task = URLSession.shared.webSocketTask(with: comps.url!)
        task.maximumMessageSize = 1 << 20
        task.resume()
    }

    func send(_ object: [String: Any]) async throws {
        let data = try JSONSerialization.data(withJSONObject: object)
        try await task.send(.string(String(decoding: data, as: UTF8.self)))
    }

    /// Receive one JSON message. Server-side errors ({"type":"error"}) are turned into LinkError.
    func receive(timeout seconds: Double, waitingFor what: String) async throws -> [String: Any] {
        let fired = Flag()
        let timer = Task { [task] in
            try await Task.sleep(for: .seconds(seconds))
            fired.set()
            task.cancel(with: .goingAway, reason: nil)   // makes the pending receive() throw
        }
        defer { timer.cancel() }

        let message: URLSessionWebSocketTask.Message
        do {
            message = try await task.receive()
        } catch {
            if fired.value { throw LinkError.timeout(what) }
            throw error
        }

        let data: Data
        switch message {
        case .string(let s): data = Data(s.utf8)
        case .data(let d): data = d
        @unknown default: throw LinkError.protocolError("unknown frame")
        }
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw LinkError.protocolError("not a JSON object")
        }
        if obj["type"] as? String == "error" {
            let code = obj["code"] as? String ?? "error"
            if code == "revoked" || code == "unknown_device" { throw LinkError.revoked }
            throw LinkError.server("\(code): \(obj["message"] as? String ?? "")")
        }
        return obj
    }

    func close() {
        task.cancel(with: .normalClosure, reason: nil)
    }
}
