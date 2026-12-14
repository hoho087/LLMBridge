import SwiftUI

@main
struct LocalBridgeApp: App {
    @State private var app = AppModel()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(app)
                .onOpenURL { url in
                    if url.scheme == "localbridge" { app.pendingPairingURI = url.absoluteString }
                }
        }
        .onChange(of: scenePhase) { _, phase in
            // iOS suspends the app (and its sockets) in the background; rebuild on return.
            if phase == .active { app.connection.resume() }
        }
    }
}

struct RootView: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        if app.record == nil {
            PairingView()
        } else {
            TabView {
                ConversationListView()
                    .tabItem { Label("對話", systemImage: "bubble.left.and.bubble.right") }
                DocumentsView()
                    .tabItem { Label("文件", systemImage: "doc.text.magnifyingglass") }
                DevicesView()
                    .tabItem { Label("裝置", systemImage: "iphone.gen3") }
                ConnectionStatusView()
                    .tabItem { Label("連線", systemImage: "point.3.connected.trianglepath.dotted") }
            }
        }
    }
}
