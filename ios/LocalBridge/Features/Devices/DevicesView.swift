import SwiftUI

struct DevicesView: View {
    @Environment(AppModel.self) private var app
    @State private var devices: [DeviceDTO] = []
    @State private var toRevoke: DeviceDTO?
    @State private var error: String?

    private var active: [DeviceDTO] { devices.filter { $0.revokedAt == nil } }
    private var revoked: [DeviceDTO] { devices.filter { $0.revokedAt != nil } }

    var body: some View {
        NavigationStack {
            Group {
                if !app.connection.isConnected && devices.isEmpty {
                    NotConnectedView()
                } else {
                    List {
                        if let error { Section { Text(error).foregroundStyle(.red) } }
                        Section {
                            ForEach(active) { device in
                                DeviceRow(device: device)
                                    .swipeActions {
                                        Button("撤銷", role: .destructive) { toRevoke = device }
                                    }
                            }
                        } header: {
                            Text("已授權")
                        } footer: {
                            Text("撤銷後伺服器立即中斷該裝置的連線，之後的身分驗證都會被拒絕。新增裝置請在主機上執行 app.cli pair。")
                        }
                        if !revoked.isEmpty {
                            Section("已撤銷") {
                                ForEach(revoked) { DeviceRow(device: $0).foregroundStyle(.secondary) }
                            }
                        }
                    }
                    .refreshable { await load() }
                }
            }
            .navigationTitle("裝置")
            .toolbar { ToolbarItem(placement: .topBarLeading) { StatusPill() } }
            .confirmationDialog("撤銷「\(toRevoke?.name ?? "")」？",
                                isPresented: Binding(get: { toRevoke != nil }, set: { if !$0 { toRevoke = nil } }),
                                titleVisibility: .visible, presenting: toRevoke) { device in
                Button(device.isCurrent ? "撤銷本機（將需要重新配對）" : "撤銷", role: .destructive) {
                    Task { await revoke(device) }
                }
            }
            .task(id: app.connection.isConnected) { await load() }
        }
    }

    private func load() async {
        guard app.connection.isConnected else { return }
        do {
            devices = try await app.rpc.call("devices.list", as: DeviceList.self).devices
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func revoke(_ device: DeviceDTO) async {
        do {
            let result = try await app.rpc.call("devices.revoke", ["device_id": device.id], as: RevokeResult.self)
            if result.isSelf {
                app.unpair()
                app.revokedNotice = true
                return
            }
            await load()
        } catch {
            self.error = error.localizedDescription
        }
    }
}

private struct DeviceRow: View {
    let device: DeviceDTO

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Circle().fill(device.online ? Color.green : Color.gray.opacity(0.4)).frame(width: 8, height: 8)
                Text(device.name)
                if device.isCurrent { Text("本機").font(.caption).padding(.horizontal, 6).background(.tint.opacity(0.15), in: Capsule()) }
            }
            Text(device.fingerprint).font(.caption.monospaced()).foregroundStyle(.secondary)
            HStack {
                Text("配對於 \(device.createdAt.date.formatted(date: .abbreviated, time: .shortened))")
                if let seen = device.lastSeenAt {
                    Text("・最後上線 \(seen.date.formatted(.relative(presentation: .named)))")
                }
            }
            .font(.caption2)
            .foregroundStyle(.tertiary)
        }
    }
}
