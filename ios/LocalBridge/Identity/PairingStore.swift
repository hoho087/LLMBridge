import Foundation
import Security

/// Everything the app remembers after pairing.
struct PairingRecord: Codable, Equatable {
    var serverURL: URL
    var deviceID: String
    var deviceName: String
    var serverPublicKey: Data       // pinned from the QR code
    var key: DeviceKey
    var pairedAt: Date

    var serverFingerprint: String { keyFingerprint(serverPublicKey) }

    static func == (a: PairingRecord, b: PairingRecord) -> Bool {
        a.deviceID == b.deviceID && a.serverURL == b.serverURL
    }
}

/// Keeps the pairing record in the Keychain, readable after first unlock, never synced or backed up
/// to other devices ("ThisDeviceOnly"): the Secure Enclave key handle is useless elsewhere anyway.
enum PairingStore {
    private static let service = "io.github.hoho087.localbridge"
    private static let account = "pairing"

    private static var baseQuery: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    static func load() -> PairingRecord? {
        var query = baseQuery
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess, let data = item as? Data else {
            return nil
        }
        return try? JSONDecoder().decode(PairingRecord.self, from: data)
    }

    static func save(_ record: PairingRecord) throws {
        let data = try JSONEncoder().encode(record)
        SecItemDelete(baseQuery as CFDictionary)
        var attrs = baseQuery
        attrs[kSecValueData as String] = data
        attrs[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(attrs as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw NSError(domain: NSOSStatusErrorDomain, code: Int(status))
        }
    }

    static func delete() {
        SecItemDelete(baseQuery as CFDictionary)
    }
}
