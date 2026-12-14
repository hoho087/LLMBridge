import SwiftUI

struct PairingView: View {
    @Environment(AppModel.self) private var app
    @State private var showScanner = false
    @State private var pasted = ""
    @State private var deviceName = UIDevice.current.name
    @State private var candidate: PairingURI?
    @State private var busy = false
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                if app.revokedNotice {
                    Section {
                        Label("此裝置的授權已被撤銷，請重新配對。", systemImage: "exclamationmark.shield")
                            .foregroundStyle(.red)
                    }
                }

                Section {
                    Text("在主機上執行：")
                    Text("docker compose exec backend python -m app.cli pair")
                        .font(.system(.footnote, design: .monospaced))
                        .textSelection(.enabled)
                    Text("終端機會顯示一次性 QR Code（10 分鐘內有效）。")
                        .foregroundStyle(.secondary)
                } header: { Text("1. 產生配對碼") }

                Section {
                    Button {
                        showScanner = true
                    } label: {
                        Label("掃描 QR Code", systemImage: "qrcode.viewfinder")
                    }
                    .disabled(!QRScannerView.isSupported)
                    TextField("或貼上 localbridge://pair?… 連結", text: $pasted, axis: .vertical)
                        .font(.footnote)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button("使用貼上的連結") { accept(pasted) }
                        .disabled(pasted.isEmpty)
                } header: { Text("2. 掃描") }

                Section {
                    TextField("裝置名稱", text: $deviceName)
                } header: { Text("裝置名稱（顯示在裝置管理）") }

                if let error {
                    Section { Text(error).foregroundStyle(.red) }
                }
            }
            .navigationTitle("配對 LocalBridge")
            .sheet(isPresented: $showScanner) {
                QRScannerView { code in
                    showScanner = false
                    accept(code)
                }
                .ignoresSafeArea()
            }
            .alert("確認伺服器指紋", isPresented: Binding(get: { candidate != nil }, set: { if !$0 { candidate = nil } }),
                   presenting: candidate) { uri in
                Button("一致，配對") { Task { await pair(uri) } }
                Button("取消", role: .cancel) {}
            } message: { uri in
                Text("請確認與主機終端機顯示的指紋相同：\n\n\(uri.serverFingerprint)\n\n伺服器：\(uri.serverURL.host() ?? "")")
            }
            .overlay {
                if busy { ProgressView("配對中…").padding().background(.regularMaterial, in: .rect(cornerRadius: 12)) }
            }
            .onAppear(perform: consumePending)
            .onChange(of: app.pendingPairingURI) { _, _ in consumePending() }
        }
    }

    private func consumePending() {
        if let uri = app.pendingPairingURI {
            app.pendingPairingURI = nil
            accept(uri)
        }
    }

    private func accept(_ text: String) {
        error = nil
        guard let uri = PairingURI(string: text) else {
            error = "不是有效的 LocalBridge 配對連結"
            return
        }
        candidate = uri
    }

    private func pair(_ uri: PairingURI) async {
        busy = true
        defer { busy = false }
        do {
            let name = deviceName.trimmingCharacters(in: .whitespaces)
            let record = try await PairingService.pair(uri, deviceName: name.isEmpty ? "iPhone" : name)
            try app.didPair(record)
        } catch {
            self.error = error.localizedDescription
        }
    }
}
