import SwiftUI

struct ChatView: View {
    @Environment(AppModel.self) private var app
    @State private var model: ChatViewModel
    @State private var shownSource: Source?
    @FocusState private var inputFocused: Bool

    init(conversationID: String?) {
        _model = State(initialValue: ChatViewModel(conversationID: conversationID))
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 14) {
                        ForEach(model.messages) { message in
                            MessageRow(message: message) { shownSource = $0 }
                                .id(message.id)
                        }
                        if let error = model.error {
                            Text(error).font(.footnote).foregroundStyle(.red)
                        }
                    }
                    .padding()
                }
                .scrollDismissesKeyboard(.interactively)
                .onChange(of: model.messages.last?.content) { _, _ in
                    if let last = model.messages.last { proxy.scrollTo(last.id, anchor: .bottom) }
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
