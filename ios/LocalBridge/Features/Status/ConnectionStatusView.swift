import SwiftUI

/// Connection diagnostics: state, path mode, RTT, selected candidate pair, identity.
struct ConnectionStatusView: View {
    @Environment(AppModel.self) private var app
    @State private var info: ServerInfo?
    @State private var confirmUnpair = false

    var body: some View {
        @Bindable var connection = app.connection
        NavigationStack {
            List {
                Section("狀態") {
                    LabeledContent("連線", value: stateText)
                    if let stats = connection.stats {
                        LabeledContent("模式", value: stats.mode.title)
                        Text(stats.mode.explanation).font(.footnote).foregroundStyle(.secondary)
                    }
                    if let rtt = connection.stats?.iceRttMs {
                        LabeledContent("RTT（ICE / STUN）", value: String(format: "%.1f ms", rtt))
                    }
                    if let rtt = connection.rpcRttMs {
                        LabeledContent("RTT（RPC ping）", value: String(format: "%.1f ms", rtt))
                    }
                    if let setup = connection.setupMs {
                        LabeledContent("建連耗時", value: String(format: "%.0f ms", setup))
                    }
                    if let error = connection.lastError, !connection.isConnected {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                }

                if let stats = connection.stats {
                    Section("選中的 candidate pair") {
                        LabeledContent("本機", value: stats.local.summary)
                        if let net = stats.local.networkType { LabeledContent("本機網路", value: net) }
                        LabeledContent("對端", value: stats.remote.summary)
                        LabeledContent("已傳送", value: ByteCountFormatter.string(fromByteCount: stats.bytesSent, countStyle: .binary))
                        LabeledContent("已接收", value: ByteCountFormatter.string(fromByteCount: stats.bytesReceived, countStyle: .binary))
                    }
                }

                Section {
                    Toggle("強制走 TURN 中繼", isOn: $connection.forceRelay)
                    Button("重新連線") { connection.reconnectNow(reason: "使用者要求") }
                } header: {
                    Text("診斷")
                } footer: {
                    Text("強制中繼時只收集 relay candidate，可比較直連與中繼的 RTT。")
                }

                if let record = app.record {
                    Section("身分") {
                        LabeledContent("伺服器", value: record.serverURL.host() ?? "")
                        LabeledContent("伺服器指紋", value: record.serverFingerprint)
                        LabeledContent("本機名稱", value: record.deviceName)
                        LabeledContent("金鑰", value: record.key.kind == .secureEnclave ? "Secure Enclave" : "軟體金鑰（模擬器）")
                        if let info {
                            LabeledContent("伺服器版本", value: info.version)
                            LabeledContent("模型", value: info.defaultModel ?? info.llmError ?? "-")
                            LabeledContent("已索引段落", value: "\(info.indexedChunks)")
                        }
                    }
                    Section {
                        Button("解除本機配對", role: .destructive) { confirmUnpair = true }
                    } footer: {
                        Text("只刪除本機的金鑰與設定。若要讓伺服器也拒絕此裝置，請在「裝置」頁撤銷。")
                    }
                }
            }
            .navigationTitle("連線")
            .toolbar { ToolbarItem(placement: .topBarTrailing) { StatusPill() } }
            .confirmationDialog("解除配對？", isPresented: $confirmUnpair) {
                Button("解除配對", role: .destructive) { app.unpair() }
            }
            .task(id: connection.isConnected) {
                if connection.isConnected { info = try? await app.rpc.call("server.info", as: ServerInfo.self) }
            }
        }
    }

    private var stateText: String {
        switch app.connection.state {
        case .idle: return "未連線"
        case .connecting(let step): return "連線中：\(step)"
        case .connected: return "已連線"
        case .waitingRetry(let attempt, let at):
            return "第 \(attempt) 次重試，\(max(0, Int(at.timeIntervalSinceNow.rounded()))) 秒後"
        case .revoked: return "已撤銷"
        }
    }
}
