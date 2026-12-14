import SwiftUI

/// Compact connection indicator shown in every tab's toolbar: mode + RTT.
struct StatusPill: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        let c = app.connection
        HStack(spacing: 6) {
            Circle().fill(color(c)).frame(width: 8, height: 8)
            Text(text(c)).font(.caption.monospacedDigit())
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .background(.thinMaterial, in: Capsule())
    }

    private func text(_ c: ConnectionManager) -> String {
        switch c.state {
        case .connected:
            let mode = c.stats?.mode.title ?? "已連線"
            if let rtt = c.stats?.iceRttMs ?? c.rpcRttMs { return "\(mode) \(Int(rtt.rounded())) ms" }
            return mode
        case .connecting: return "連線中…"
        case .waitingRetry: return "重新連線中…"
        case .revoked: return "已撤銷"
        case .idle: return "未連線"
        }
    }

    private func color(_ c: ConnectionManager) -> Color {
        switch c.state {
        case .connected: return c.stats?.mode == .relay ? .orange : .green
        case .connecting, .waitingRetry: return .yellow
        case .revoked: return .red
        case .idle: return .gray
        }
    }
}

/// Shown in place of content that needs the DataChannel.
struct NotConnectedView: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        ContentUnavailableView {
            Label("尚未連線到主機", systemImage: "antenna.radiowaves.left.and.right.slash")
        } description: {
            if case .connecting(let step) = app.connection.state {
                Text(step)
            } else if let error = app.connection.lastError {
                Text(error)
            }
        } actions: {
            Button("立即重試") { app.connection.reconnectNow(reason: "使用者重試") }
        }
    }
}
