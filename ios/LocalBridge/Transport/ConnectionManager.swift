import Foundation
import Network
import Observation
@preconcurrency import WebRTC

/// Owns the connection life cycle:
///   signaling (WSS via the VPS) -> ICE/DTLS/SCTP -> DataChannel open -> close the WebSocket
/// and keeps it alive: reconnect with exponential backoff on failure, on network change
/// (Wi-Fi <-> cellular) and when the app returns to the foreground.
///
/// The server (aiortc) cannot do an ICE restart, so "reconnect" always means a brand-new
/// peer connection and a fresh round of signaling.
@MainActor
@Observable
final class ConnectionManager {
    enum State: Equatable {
        case idle
        case connecting(String)                 // step description
        case connected
        case waitingRetry(attempt: Int, at: Date)
        case revoked
    }

    private(set) var state: State = .idle
    private(set) var stats: LinkStats?
    private(set) var rpcRttMs: Double?
    private(set) var lastError: String?
    private(set) var setupMs: Double?           // time from signaling start to DataChannel open
    private(set) var connectedSince: Date?

    var forceRelay: Bool = UserDefaults.standard.bool(forKey: "forceRelay") {
        didSet {
            UserDefaults.standard.set(forceRelay, forKey: "forceRelay")
            if record != nil { reconnectNow(reason: "切換中繼模式") }
        }
    }

    let rpc = RPCClient()
    var onRevoked: (() -> Void)?

    @ObservationIgnored private var record: PairingRecord?
    @ObservationIgnored private var link: PeerLink?
    @ObservationIgnored private var runTask: Task<Void, Never>?
    @ObservationIgnored private var monitorTask: Task<Void, Never>?
    @ObservationIgnored private var graceTask: Task<Void, Never>?
    @ObservationIgnored private var pathMonitor: NWPathMonitor?
    @ObservationIgnored private var lastPath: String?

    var isConnected: Bool { state == .connected }

    // MARK: - public control

    func start(record: PairingRecord) {
        self.record = record
        startPathMonitor()
        reconnectNow(reason: "啟動")
    }

    func stop() {
        runTask?.cancel()
        runTask = nil
        pathMonitor?.cancel()
        pathMonitor = nil
        record = nil
        teardown()
        state = .idle
    }

    /// Called when the app comes back to the foreground.
    func resume() {
        guard record != nil else { return }
        switch state {
        case .connected, .connecting, .revoked: return
        default: reconnectNow(reason: "回到前景")
        }
    }

    func reconnectNow(reason: String) {
        guard record != nil else { return }
        runTask?.cancel()
        runTask = Task { [weak self] in await self?.run(reason: reason) }
    }

    // MARK: - connect loop

    private func run(reason: String) async {
        var attempt = 0
        while !Task.isCancelled {
            teardown()
            do {
                try await connectOnce()
                return
            } catch LinkError.revoked {
                state = .revoked
                onRevoked?()
                return
            } catch {
                if Task.isCancelled { return }
                lastError = error.localizedDescription
                attempt += 1
                // 1, 2, 4, 8, 16, 30, 30... seconds, with ±20% jitter so many clients don't sync up.
                let delay = min(30, pow(2, Double(attempt - 1))) * Double.random(in: 0.8...1.2)
                state = .waitingRetry(attempt: attempt, at: Date().addingTimeInterval(delay))
                try? await Task.sleep(for: .seconds(delay))
            }
        }
    }

    private func connectOnce() async throws {
        guard let record else { throw LinkError.closed }
        let started = Date()
        state = .connecting("信令：驗證身分")

        let signaling = SignalingClient(baseURL: record.serverURL)
        defer { signaling.close() }

        // 1. challenge-response: prove we hold the Secure Enclave key registered at pairing.
        let challenge = try await signaling.receive(timeout: 10, waitingFor: "信令 challenge")
        guard challenge["type"] as? String == "challenge", let nonce = challenge["nonce"] as? String else {
            throw LinkError.protocolError("expected challenge")
        }
        try await signaling.send([
            "type": "auth", "device_id": record.deviceID,
            "sig": try record.key.signB64(signedMessage(SignContext.auth, nonce, record.deviceID)),
        ])
        let auth = try await signaling.receive(timeout: 10, waitingFor: "驗證結果")
        guard auth["type"] as? String == "auth_ok" else { throw LinkError.protocolError("expected auth_ok") }
        let iceServers = auth["ice_servers"] as? [[String: Any]] ?? []

        // 2. offer with the gathered candidates (host / srflx via STUN / relay via TURN); sent
        //    shortly after the relay candidate, without waiting for stragglers (see PeerLink).
        state = .connecting("收集 ICE 候選位址")
        let link = try PeerLink(iceServers: iceServers, forceRelay: forceRelay)
        self.link = link
        wire(link)
        let offer = try await link.createOffer(gatherTimeout: 4)
        try await signaling.send([
            "type": "offer", "sdp": offer,
            "sig": try record.key.signB64(signedMessage(SignContext.sdp, nonce, "offer", offer)),
        ])

        // 3. answer, accepted only with a valid signature from the pinned server key.
        state = .connecting("等待伺服器 answer")
        let answer = try await signaling.receive(timeout: 20, waitingFor: "answer")
        guard answer["type"] as? String == "answer", let answerSDP = answer["sdp"] as? String,
              let answerSig = answer["sig"] as? String else { throw LinkError.protocolError("expected answer") }
        let signed = signedMessage(SignContext.sdp, nonce, "answer", sha256Hex(Data(offer.utf8)), answerSDP)
        guard verifyServerSignature(publicKeyX963: record.serverPublicKey, message: signed, signatureB64: answerSig) else {
            throw LinkError.answerSignatureInvalid
        }

        // 4. ICE connectivity checks, DTLS handshake (fingerprints from the signed SDPs), SCTP.
        state = .connecting("ICE 連通性檢查・DTLS 握手")
        try await link.setRemoteAnswer(answerSDP)
        try await link.waitForOpen(timeout: 20)

        // 5. Done with the VPS: from here on, all traffic is on the DataChannel.
        try? await signaling.send(["type": "bye"])
        rpc.attach(link)
        setupMs = Date().timeIntervalSince(started) * 1000
        connectedSince = Date()
        lastError = nil
        state = .connected
        startMonitoring()
    }

    private func wire(_ link: PeerLink) {
        link.onIceState = { [weak self, weak link] ice in
            Task { @MainActor in
                guard let self, let link, self.link === link else { return }
                self.handleIce(ice)
            }
        }
        link.onChannelState = { [weak self, weak link] channelState in
            Task { @MainActor in
                guard let self, let link, self.link === link else { return }
                if channelState == .closed, self.state == .connected {
                    self.reconnectNow(reason: "DataChannel 關閉")
                }
            }
        }
    }

    private func handleIce(_ ice: RTCIceConnectionState) {
        guard state == .connected else { return }
        switch ice {
        case .failed, .closed:
            reconnectNow(reason: "ICE \(ice == .failed ? "failed" : "closed")")
        case .disconnected:
            // Often transient (a few lost consent checks). Give it 5 s before rebuilding.
            graceTask?.cancel()
            graceTask = Task { [weak self] in
                try? await Task.sleep(for: .seconds(5))
                guard let self, !Task.isCancelled, self.link?.pc.iceConnectionState == .disconnected else { return }
                self.reconnectNow(reason: "ICE disconnected 超過 5 秒")
            }
        case .connected, .completed:
            graceTask?.cancel()
        default:
            break
        }
    }

    private func teardown() {
        monitorTask?.cancel()
        graceTask?.cancel()
        rpc.detach()
        link?.close()
        link = nil
        stats = nil
        rpcRttMs = nil
        connectedSince = nil
    }

    // MARK: - monitoring

    /// Every 2 s read WebRTC stats (selected pair -> mode, ICE RTT); every 6 s an RPC ping.
    private func startMonitoring() {
        monitorTask?.cancel()
        monitorTask = Task { [weak self] in
            var tick = 0
            while !Task.isCancelled {
                guard let self, let link = self.link else { return }
                let report = await link.statistics()
                self.stats = LinkStats.from(report)
                if tick % 3 == 0 {
                    let t = Date()
                    if (try? await self.rpc.call("ping", as: Pong.self, timeout: 5)) != nil {
                        self.rpcRttMs = Date().timeIntervalSince(t) * 1000
                    }
                }
                tick += 1
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }

    /// Reconnect when the network path changes (e.g. leaving Wi-Fi): the old candidate pair
    /// is dead, and waiting for ICE to notice would take tens of seconds.
    private func startPathMonitor() {
        guard pathMonitor == nil else { return }
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self] path in
            let signature = "\(path.status)|" + path.availableInterfaces.map { "\($0.type)" }.joined(separator: ",")
            Task { @MainActor in
                guard let self else { return }
                defer { self.lastPath = signature }
                guard let previous = self.lastPath, previous != signature, path.status == .satisfied else { return }
                self.reconnectNow(reason: "網路路徑改變")
            }
        }
        monitor.start(queue: DispatchQueue(label: "localbridge.path"))
        pathMonitor = monitor
    }
}
