import CryptoKit
import Foundation
import Security

/// base64url without padding (RFC 4648 §5), the encoding the server uses for keys and signatures.
enum B64URL {
    static func encode(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    static func decode(_ text: String) -> Data? {
        var s = text.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        while s.count % 4 != 0 { s += "=" }
        return Data(base64Encoded: s)
    }
}

/// Context labels; must match app/identity.py on the server byte for byte.
enum SignContext {
    static let pair = "LB-PAIR-v1"
    static let paired = "LB-PAIRED-v1"
    static let auth = "LB-AUTH-v1"
    static let sdp = "LB-SDP-v1"
}

/// "context\nfield1\nfield2..." as UTF-8. Only the last field may contain newlines (the SDP).
func signedMessage(_ context: String, _ fields: String...) -> Data {
    Data(([context] + fields).joined(separator: "\n").utf8)
}

func sha256Hex(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

/// Short fingerprint shown on both the host CLI and the phone, e.g. "EFA4 99B4 457A 099F".
func keyFingerprint(_ publicKeyX963: Data) -> String {
    let hex = String(sha256Hex(publicKeyX963).prefix(16)).uppercased()
    return stride(from: 0, to: 16, by: 4).map { i in
        let start = hex.index(hex.startIndex, offsetBy: i)
        return String(hex[start..<hex.index(start, offsetBy: 4)])
    }.joined(separator: " ")
}

enum CryptoError: LocalizedError {
    case accessControl
    case badKey

    var errorDescription: String? {
        switch self {
        case .accessControl: return "無法建立 Secure Enclave 存取控制"
        case .badKey: return "裝置金鑰損毀"
        }
    }
}

/// The device identity key (ECDSA P-256).
///
/// On real iPhones the private key is generated inside the Secure Enclave and never leaves it;
/// `blob` is then an encrypted handle that only this device's Secure Enclave can use.
/// The simulator has no Secure Enclave, so it falls back to a software key (development only).
struct DeviceKey: Codable {
    enum Kind: String, Codable { case secureEnclave, software }

    let kind: Kind
    let blob: Data

    static func generate() throws -> DeviceKey {
        if SecureEnclave.isAvailable {
            var error: Unmanaged<CFError>?
            guard let access = SecAccessControlCreateWithFlags(
                nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, .privateKeyUsage, &error
            ) else { throw CryptoError.accessControl }
            let key = try SecureEnclave.P256.Signing.PrivateKey(accessControl: access)
            return DeviceKey(kind: .secureEnclave, blob: key.dataRepresentation)
        }
        return DeviceKey(kind: .software, blob: P256.Signing.PrivateKey().rawRepresentation)
    }

    func publicKeyX963() throws -> Data {
        switch kind {
        case .secureEnclave:
            return try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: blob).publicKey.x963Representation
        case .software:
            return try P256.Signing.PrivateKey(rawRepresentation: blob).publicKey.x963Representation
        }
    }

    /// ECDSA-SHA256 signature in DER, the format Python's `cryptography` verifies.
    func sign(_ message: Data) throws -> Data {
        switch kind {
        case .secureEnclave:
            return try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: blob).signature(for: message).derRepresentation
        case .software:
            return try P256.Signing.PrivateKey(rawRepresentation: blob).signature(for: message).derRepresentation
        }
    }

    func signB64(_ message: Data) throws -> String {
        B64URL.encode(try sign(message))
    }
}

/// Verify a server signature with the server key pinned at pairing time.
func verifyServerSignature(publicKeyX963: Data, message: Data, signatureB64: String) -> Bool {
    guard let der = B64URL.decode(signatureB64),
          let key = try? P256.Signing.PublicKey(x963Representation: publicKeyX963),
          let signature = try? P256.Signing.ECDSASignature(derRepresentation: der)
    else { return false }
    return key.isValidSignature(signature, for: message)
}
