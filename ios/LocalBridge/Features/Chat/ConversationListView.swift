import SwiftUI

struct ConversationListView: View {
    @Environment(AppModel.self) private var app
    @State private var conversations: [ConversationSummary] = []
    @State private var error: String?
    @State private var path: [ChatRoute] = []

    var body: some View {
        NavigationStack(path: $path) {
            Group {
                if !app.connection.isConnected && conversations.isEmpty {
                    NotConnectedView()
                } else if conversations.isEmpty {
                    ContentUnavailableView("還沒有對話", systemImage: "bubble.left",
                                           description: Text("點右上角開始新對話"))
                } else {
                    List {
                        ForEach(conversations) { c in
                            NavigationLink(value: ChatRoute(conversationID: c.id)) {
                                VStack(alignment: .leading, spacing: 4) {
                                    Text(c.title).lineLimit(1)
                                    Text(c.preview).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                                    Text(c.updatedAt.date, style: .relative).font(.caption2).foregroundStyle(.tertiary)
                                }
                            }
                        }
                        .onDelete(perform: delete)
                    }
                    .refreshable { await load() }
                }
            }
            .navigationTitle("對話")
            .navigationDestination(for: ChatRoute.self) { route in
                ChatView(conversationID: route.conversationID)
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) { StatusPill() }
                ToolbarItem(placement: .topBarTrailing) {
                    Button { path.append(ChatRoute(conversationID: nil)) } label: {
                        Image(systemName: "square.and.pencil")
                    }
                    .disabled(!app.connection.isConnected)
                }
            }
            .task(id: app.connection.isConnected) { await load() }
            .onChange(of: path) { _, newPath in
                if newPath.isEmpty { Task { await load() } }   // back from a chat: refresh order/previews
            }
        }
    }

    private func load() async {
        guard app.connection.isConnected else { return }
        do {
            conversations = try await app.rpc.call("conversations.list", ["limit": 100], as: ConversationList.self).conversations
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func delete(at offsets: IndexSet) {
        let ids = offsets.map { conversations[$0].id }
        conversations.remove(atOffsets: offsets)
        Task {
            for id in ids { _ = try? await app.rpc.call("conversations.delete", ["id": id], as: OKResult.self) }
        }
    }
}

struct ChatRoute: Hashable {
    let conversationID: String?
    let nonce = UUID()   // each "new chat" tap is a distinct destination
}
