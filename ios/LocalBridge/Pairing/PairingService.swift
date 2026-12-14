import Foundation

/// Parsed `localbridge://pair?v=1&u=<url>&t=<token>&k=<server public key>`.
struct PairingURI {
    let serverURL: URL
    let token: String
    let serverPublicKey: Data

    var serverFingerprint: String { keyFingerprint(serverPublicKey) }

    init?(string: String) {
        guard let comps = URLComponents(string: string.trimmingCharacters(in: .whitespacesAndNewlines)),
              comps.scheme == "localbridge", comps.host == "pair" else { return nil }
        let q = Dictionary((comps.queryItems ?? []).map { ($0.name, $0.value ?? "") }, uniquingKeysWith: { a, _ in a })
        guard q["v"] == "1",
              let u = q["u"], let url = URL(string: u), url.scheme == "https" || url.scheme == "http",
              let token = q["t"], !token.isEmpty,
              let k = q["k"], let key = B64URL.decode(k), key.count == 65 else { return nil }
        self.serverURL = url
        self.token = token
        self.serverPublicKey = key
    }
}

enum PairingError: LocalizedError {
    case server(code: String, message: String)
    case badResponse
    case serverSignatureInvalid

    var errorDescription: String? {
        switch self {
        case let .server(code, message):
            switch code {
            case "token_used": return "這個配對碼已經用過了，請在主機上重新產生。"
            case "token_expired": return "配對碼已過期（10 分鐘），請在主機上重新產生。"
            case "invalid_token": return "配對碼無效。"
            default: return "配對失敗：\(message)"
            }
        case .badResponse: return "伺服器回應格式錯誤"
        case .serverSignatureInvalid:
            return "伺服器簽章與 QR Code 中的公鑰不符，可能遭到中間人攻擊，已中止配對。"
        }
    }
}

enum PairingService {
    private struct Response: Decodable {
        let deviceId: String
        let serverSignature: String
    }

    private struct ErrorBody: Decodable {
        let error: String
        let message: String
    }

    /// Generate the device key, register it with the server, and verify the server's answer
    /// against the key pinned from the QR code.
    static func pair(_ uri: PairingURI, deviceName: String) async throws -> PairingRecord {
        let key = try DeviceKey.generate()
        let publicKey = B64URL.encode(try key.publicKeyX963())
        let signature = try key.signB64(signedMessage(SignContext.pair, uri.token, publicKey))

        var request = URLRequest(url: uri.serverURL.appending(path: "api/pair"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.timeoutInterval = 20
        request.httpBody = try JSONSerialization.data(withJSONObject: [
            "token": uri.token, "name": deviceName, "public_key": publicKey, "signature": signature,
        ])

        let (data, response) = try await URLSession.shared.data(for: request)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let http = response as? HTTPURLResponse else { throw PairingError.badResponse }
        guard http.statusCode == 200 else {
            if let body = try? decoder.decode(ErrorBody.self, from: data) {
                throw PairingError.server(code: body.error, message: body.message)
            }
            throw PairingError.server(code: "http_\(http.statusCode)", message: "HTTP \(http.statusCode)")
        }
        let body = try decoder.decode(Response.self, from: data)
        let paired = signedMessage(SignContext.paired, body.deviceId, publicKey)
        guard verifyServerSignature(publicKeyX963: uri.serverPublicKey, message: paired,
                                    signatureB64: body.serverSignature) else {
            throw PairingError.serverSignatureInvalid
        }
        return PairingRecord(serverURL: uri.serverURL, deviceID: body.deviceId, deviceName: deviceName,
                             serverPublicKey: uri.serverPublicKey, key: key, pairedAt: Date())
    }
}
