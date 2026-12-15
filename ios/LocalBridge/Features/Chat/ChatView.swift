import SwiftUI

struct ChatView: View {
    @Environment(AppModel.self) private var app
    @State private var model: ChatViewModel
    @State private var shownSource: Source?
    @State private var atBottom = true          // is the end of the conversation on screen?
    @State private var follow = true            // keep the newest text in view while streaming
    @FocusState private var inputFocused: Bool

    private static let bottomID = "bottom"

    init(conversationID: String?) {
        _model = State(initialValue: ChatViewModel(conversationID: conversationID))
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 14) {
                        if model.hasOlder {
                            Button {
                                Task { await model.loadOlder() }
                            } label: {
                                if model.loadingOlder { ProgressView() } else { Text("載入更早的訊息") }
                            }
                            .font(.footnote)
                            .frame(maxWidth: .infinity)
                        }
                        ForEach(model.messages) { message in
                            MessageRow(message: message) { shownSource = $0 }
                                .id(message.id)
                        }
                        if let error = model.error {
                            Text(error).font(.footnote).foregroundStyle(.red)
                        }
                        // Sentinel: visible only when the user is at the end of the conversation.
                        Color.clear
                            .frame(height: 1)
                            .id(Self.bottomID)
                            .onAppear { atBottom = true; follow = true }
                            .onDisappear { atBottom = false }
                    }
                    .padding()
                }
                .scrollDismissesKeyboard(.interactively)
                // Dragging toward older messages stops auto-follow. Growing text alone never does,
                // even though it pushes the bottom sentinel off screen for a moment.
                .simultaneousGesture(DragGesture(minimumDistance: 10).onChanged { drag in
                    if drag.translation.height > 0 { follow = false }
                })
                .onChange(of: model.messages.last?.content) { _, _ in
                    if follow { proxy.scrollTo(Self.bottomID, anchor: .bottom) }
                }
                // A message the user just sent always brings the view to the end.
                .onChange(of: model.messages.last?.id) { _, _ in
                    if model.messages.last?.role == "assistant" && model.isStreaming {
                        follow = true
                        withAnimation { proxy.scrollTo(Self.bottomID, anchor: .bottom) }
                    }
                }
                .overlay(alignment: .bottomTrailing) {
                    if !atBottom && !model.messages.isEmpty {
                        Button {
                            follow = true
                            withAnimation { proxy.scrollTo(Self.bottomID, anchor: .bottom) }
                        } label: {
                            Image(systemName: "arrow.down.circle.fill")
                                .font(.title)
                                .symbolRenderingMode(.hierarchical)
                        }
                        .padding()
                        .accessibilityLabel("捲到最新訊息")
                    }
                }
            }
            Divider()
            composer
        }
        .navigationTitle(model.title)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar { ToolbarItem(placement: .topBarTrailing) { StatusPill() } }
        .sheet(item: $shownSource) { SourceSheet(source: $0) }
        .task(id: app.connection.isConnected) {
            // (Re)attach after every reconnect: the RPC client gets a new DataChannel.
            guard app.connection.isConnected else { return }
            model.attach(app.rpc)
            await model.load()
        }
        .onDisappear { model.detach() }
    }

    private var composer: some View {
        VStack(spacing: 8) {
            HStack {
                Toggle(isOn: $model.useRAG) {
                    Label("文件庫", systemImage: "books.vertical")
                }
                .toggleStyle(.button)
                .controlSize(.small)

                Picker("思考", selection: $model.effort) {
                    Text("不思考").tag("off")
                    Text("低").tag("low")
                    Text("中").tag("medium")
                    Text("高").tag("high")
                }
                .pickerStyle(.menu)
                .controlSize(.small)
                Spacer()
            }
            HStack(alignment: .bottom) {
                TextField("輸入訊息", text: $model.input, axis: .vertical)
                    .lineLimit(1...6)
                    .focused($inputFocused)
                    .textFieldStyle(.roundedBorder)
                if model.isStreaming {
                    Button { Task { await model.cancel() } } label: {
                        Image(systemName: "stop.circle.fill").font(.title2)
                    }
                } else {
                    Button { Task { await model.send() } } label: {
                        Image(systemName: "arrow.up.circle.fill").font(.title2)
                    }
                    .disabled(model.input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                              || !app.connection.isConnected)
                }
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 8)
    }
}

private struct MessageRow: View {
    let message: ChatMessage
    let onSource: (Source) -> Void

    var body: some View {
        if message.role == "user" {
            HStack {
                Spacer(minLength: 40)
                Text(message.content)
                    .padding(10)
                    .background(Color.accentColor.opacity(0.15), in: .rect(cornerRadius: 12))
                    .textSelection(.enabled)
            }
        } else {
            VStack(alignment: .leading, spacing: 8) {
                if !message.reasoning.isEmpty {
                    DisclosureGroup("思考過程") {
                        Text(message.reasoning).font(.footnote).foregroundStyle(.secondary)
                    }
                    .font(.footnote)
                }
                if message.content.isEmpty && message.status == "streaming" {
                    ProgressView().controlSize(.small)
                } else {
                    Text(markdown(message.content)).textSelection(.enabled)
                }
                RAGStatusLabel(state: message.rag, round: message.trace.last?.round)
                if !message.trace.isEmpty {
                    RetrievalTraceView(steps: message.trace)
                }
                if message.truncated {
                    Text("此訊息過長，僅顯示部分內容").font(.caption).foregroundStyle(.secondary)
                }
                if !message.sources.isEmpty {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack {
                            ForEach(message.sources) { source in
                                Button(source.label) { onSource(source) }
                                    .buttonStyle(.bordered)
                                    .controlSize(.mini)
                            }
                        }
                    }
                }
                switch message.status {
                case "cancelled": Text("已中止").font(.caption).foregroundStyle(.secondary)
                case "interrupted": Text("伺服器重新啟動，回答中斷").font(.caption).foregroundStyle(.orange)
                case "error": Text(message.error ?? "錯誤").font(.caption).foregroundStyle(.red)
                default: EmptyView()
                }
            }
        }
    }

    private func markdown(_ text: String) -> AttributedString {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        return (try? AttributedString(markdown: text, options: options)) ?? AttributedString(text)
    }
}

/// Makes the retrieval outcome explicit, so an answer written without the document
/// library is never mistaken for one grounded in it.
private struct RAGStatusLabel: View {
    let state: RAGState
    let round: Int?

    var body: some View {
        switch state {
        case .off:
            EmptyView()
        case .pending:
            Label(round.map { "檢索文件庫中…（第 \($0) 輪）" } ?? "檢索文件庫中…", systemImage: "books.vertical")
                .font(.caption).foregroundStyle(.secondary)
        case .found(let n):
            Label("已參考文件庫 \(n) 段", systemImage: "books.vertical.fill").font(.caption).foregroundStyle(.secondary)
        case .empty:
            Label("文件庫中沒有找到相關資料，回答未引用文件", systemImage: "exclamationmark.magnifyingglass")
                .font(.caption).foregroundStyle(.orange)
        case .failed(let reason):
            Label("文件庫檢索失敗：\(reason)", systemImage: "exclamationmark.triangle.fill")
                .font(.caption).foregroundStyle(.red)
        }
    }
}

/// The searches the server ran for this answer: rewritten queries, follow-up rounds and
/// passages whose surrounding text was read.
private struct RetrievalTraceView: View {
    let steps: [RetrievalStep]

    var body: some View {
        DisclosureGroup("檢索過程（\(steps.count) 輪）") {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(steps, id: \.round) { step in
                    VStack(alignment: .leading, spacing: 2) {
                        Text("第 \(step.round) 輪・新增 \(step.added) 段").fontWeight(.semibold)
                        ForEach(step.queries, id: \.self) { query in
                            Label(query, systemImage: "magnifyingglass")
                        }
                        ForEach(step.expanded, id: \.self) { name in
                            Label("讀取前後文：\(name)", systemImage: "text.magnifyingglass")
                        }
                        if !step.note.isEmpty {
                            Text(step.note).foregroundStyle(.orange)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .foregroundStyle(.secondary)
        }
        .font(.footnote)
    }
}

private struct SourceSheet: View {
    let source: Source

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    Text(source.label).font(.headline)
                    Text(String(format: "相似度 %.3f", source.score)).font(.caption).foregroundStyle(.secondary)
                    Text(source.text).textSelection(.enabled)
                }
                .padding()
            }
            .navigationTitle("引用來源")
            .navigationBarTitleDisplayMode(.inline)
        }
        .presentationDetents([.medium, .large])
    }
}
