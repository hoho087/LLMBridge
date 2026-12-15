import Foundation
@preconcurrency import WebRTC

/// One WebRTC peer connection with the "rpc" DataChannel.
///
/// WebRTC calls the delegate methods on its own signaling thread; callers receive the
/// events through the closures below and must hop to the main actor themselves.
final class PeerLink: NSObject {
    private static let factory: RTCPeerConnectionFactory = {
        RTCInitializeSSL()
        return RTCPeerConnectionFactory()
    }()

    let pc: RTCPeerConnection
    let channel: RTCDataChannel

    var onMessage: ((Data) -> Void)?
    var onChannelState: ((RTCDataChannelState) -> Void)?
    var onIceState: ((RTCIceConnectionState) -> Void)?

    /// After the first TURN relay candidate, gathering waits only this long for the rest.
    /// A relay candidate works behind any NAT, so the remaining ones (often an interface or an
    /// IPv6 path that never answers STUN) are not worth the seconds until gathering completes.
    static let relayGrace = 0.2

    private let lock = NSLock()
    private var gatheringWaiter: CheckedContinuation<Void, Never>?
    private var relaySeen = false        // a relay candidate was generated (grace timer started)
    private var gatheringDone = false    // complete, or relay + grace elapsed
    private var openWaiter: CheckedContinuation<Void, Error>?

    init(iceServers: [[String: Any]], forceRelay: Bool) throws {
        let config = RTCConfiguration()
        config.iceServers = iceServers.compactMap { server in
            guard let urls = server["urls"] as? [String] else { return nil }
            return RTCIceServer(urlStrings: urls,
                                username: server["username"] as? String,
                                credential: server["credential"] as? String)
        }
        // "Force relay" = gather only TURN relay candidates (used to verify the relay path).
        config.iceTransportPolicy = forceRelay ? .relay : .all
        config.continualGatheringPolicy = .gatherOnce

        let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
        guard let pc = Self.factory.peerConnection(with: config, constraints: constraints, delegate: nil) else {
            throw LinkError.webrtc("無法建立 RTCPeerConnection")
        }
        let dcConfig = RTCDataChannelConfiguration()
        dcConfig.isOrdered = true          // reliable + ordered (SCTP), like TCP but over DTLS/UDP
        guard let channel = pc.dataChannel(forLabel: "rpc", configuration: dcConfig) else {
            pc.close()
            throw LinkError.webrtc("無法建立 DataChannel")
        }
        self.pc = pc
        self.channel = channel
        super.init()
        pc.delegate = self
        channel.delegate = self
    }

    /// Create the offer once its candidates are good enough to send (vanilla ICE: one message
    /// carries every candidate, because the server, aiortc, does not trickle). That is when
    /// gathering completes, or `relayGrace` after the first relay candidate, or at the timeout.
    func createOffer(gatherTimeout: Double) async throws -> String {
        let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
        let offer: RTCSessionDescription = try await withCheckedThrowingContinuation { cont in
            pc.offer(for: constraints) { sdp, error in
                if let sdp { cont.resume(returning: sdp) }
                else { cont.resume(throwing: error ?? LinkError.webrtc("createOffer 失敗")) }
            }
        }
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            pc.setLocalDescription(offer) { error in
                if let error { cont.resume(throwing: error) } else { cont.resume() }
            }
        }
        await waitForGathering(timeout: gatherTimeout)
        guard let sdp = pc.localDescription?.sdp else { throw LinkError.webrtc("沒有 local description") }
        return sdp
    }

    func setRemoteAnswer(_ sdp: String) async throws {
        let answer = RTCSessionDescription(type: .answer, sdp: sdp)
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            pc.setRemoteDescription(answer) { error in
                if let error { cont.resume(throwing: error) } else { cont.resume() }
            }
        }
    }

    private func waitForGathering(timeout: Double) async {
        if pc.iceGatheringState == .complete { return }
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            lock.lock()
            if gatheringDone {               // the relay grace already elapsed before we got here
                lock.unlock()
                cont.resume()
                return
            }
            gatheringWaiter = cont
            lock.unlock()
            // If gathering stalls (e.g. an unreachable TURN server), go with what we have.
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [weak self] in
                self?.resumeGathering()
            }
        }
    }

    private func resumeGathering() {
        lock.lock()
        gatheringDone = true
        let waiter = gatheringWaiter
        gatheringWaiter = nil
        lock.unlock()
        waiter?.resume()
    }

    /// Wait until ICE + DTLS + SCTP are up and the DataChannel is open.
    func waitForOpen(timeout: Double) async throws {
        if channel.readyState == .open { return }
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            lock.lock()
            openWaiter = cont
            lock.unlock()
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [weak self] in
                self?.finishOpen(.failure(LinkError.timeout("ICE 連通性檢查 / DTLS 握手")))
            }
        }
    }

    private func finishOpen(_ result: Result<Void, Error>) {
        lock.lock()
        let waiter = openWaiter
        openWaiter = nil
        lock.unlock()
        waiter?.resume(with: result)
    }

    @discardableResult
    func send(_ data: Data) -> Bool {
        channel.sendData(RTCDataBuffer(data: data, isBinary: false))
    }

    func statistics() async -> RTCStatisticsReport {
        await withCheckedContinuation { cont in
            pc.statistics { report in cont.resume(returning: report) }
        }
    }

    func close() {
        finishOpen(.failure(LinkError.closed))
        resumeGathering()
        channel.delegate = nil
        pc.delegate = nil
        channel.close()
        pc.close()
    }
}

extension PeerLink: RTCPeerConnectionDelegate {
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange stateChanged: RTCSignalingState) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didAdd stream: RTCMediaStream) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove stream: RTCMediaStream) {}
    func peerConnectionShouldNegotiate(_ peerConnection: RTCPeerConnection) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didGenerate candidate: RTCIceCandidate) {
        guard candidate.sdp.contains(" typ relay") else { return }
        lock.lock()
        let first = !relaySeen
        relaySeen = true
        lock.unlock()
        if first {
            DispatchQueue.global().asyncAfter(deadline: .now() + Self.relayGrace) { [weak self] in
                self?.resumeGathering()
            }
        }
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove candidates: [RTCIceCandidate]) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didOpen dataChannel: RTCDataChannel) {}

    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceGatheringState) {
        if newState == .complete { resumeGathering() }
    }

    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceConnectionState) {
        if newState == .failed || newState == .closed {
            finishOpen(.failure(LinkError.webrtc("ICE 連線失敗")))
        }
        onIceState?(newState)
    }
}

extension PeerLink: RTCDataChannelDelegate {
    func dataChannelDidChangeState(_ dataChannel: RTCDataChannel) {
        let state = dataChannel.readyState
        if state == .open { finishOpen(.success(())) }
        if state == .closed { finishOpen(.failure(LinkError.closed)) }
        onChannelState?(state)
    }

    func dataChannel(_ dataChannel: RTCDataChannel, didReceiveMessageWith buffer: RTCDataBuffer) {
        onMessage?(buffer.data)
    }
}
