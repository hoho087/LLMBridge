import Foundation
import Observation

/// App-wide state: the pairing record and the single connection to the home server.
@MainActor
@Observable
final class AppModel {
    private(set) var record: PairingRecord?
    var pendingPairingURI: String?          // from a scanned QR or a localbridge:// link
    var revokedNotice = false
    let connection = ConnectionManager()

    var rpc: RPCClient { connection.rpc }

    init() {
        record = PairingStore.load()
        connection.onRevoked = { [weak self] in self?.handleRevoked() }
        if let record { connection.start(record: record) }
    }

    func didPair(_ record: PairingRecord) throws {
        try PairingStore.save(record)
        self.record = record
        revokedNotice = false
        connection.start(record: record)
    }

    /// Forget this pairing locally (the server still lists the device until it is revoked).
    func unpair() {
        connection.stop()
        PairingStore.delete()
        record = nil
    }

    private func handleRevoked() {
        unpair()
        revokedNotice = true
    }
}
