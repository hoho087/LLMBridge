import Foundation
import Observation

struct ChatMessage: Identifiable, Equatable {
    let id: String
    let role: String
    var content: String
    var reasoning: String
    var sources: [Source]
    var status: String      // streaming | done | error | cancelled | interrupted
    var error: String?

    init(_ dto: MessageDTO) {
        id = dto.id; role = dto.role; content = dto.content; reasoning = dto.reasoning
        sources = dto.sources; status = dto.status; error = dto.error
    }

    init(id: String, role: String, content: String, status: String) {
        self.id = id; self.role = role; self.content = content; reasoning = ""
        sources = []; self.status = status; error = nil
    }
}

/// One conversation: loads history, sends messages, applies streamed notifications.
@MainActor
@Observable
final class ChatViewModel {
    var conversationID: String?
    var title = "新對話"
    var messages: [ChatMessage] = []
    var input = ""
    var useRAG = UserDefaults.standard.bool(forKey: "useRAG") {
        didSet { UserDefaults.standard.set(useRAG, forKey: "useRAG") }
    }
    var effort = UserDefaults.standard.string(forKey: "effort") ?? "off" {
        didSet { UserDefaults.standard.set(effort, forKey: "effort") }
    }
    var error: String?

    var isStreaming: Bool { messages.contains { $0.status == "streaming" } }

    @ObservationIgnored private var rpc: RPCClient?
    @ObservationIgnored private var subscription: UUID?
    @ObservationIgnored private var pollTask: Task<Void, Never>?
    @ObservationIgnored private var early: [String: [(String, Data)]] = [:]

    init(conversationID: String?) {
        self.conversationID = conversationID
    }

    func attach(_ rpc: RPCClient) {
        guard self.rpc !== rpc || subscription == nil else { return }
        self.rpc = rpc
        rpc.unsubscribe(subscription)
        subscription = rpc.subscribe { [weak self] method, params in self?.handle(method, params) }
    }

    func detach() {
        rpc?.unsubscribe(subscription)
        subscription = nil
        pollTask?.cancel()
    }

    func load() async {
        guard let rpc, let conversationID else { return }
        do {
            let detail = try await rpc.call("conversations.get", ["id": conversationID], as: ConversationDetail.self)
            title = detail.conversation.title
            messages = detail.messages.map(ChatMessage.init)
            error = nil
            // An answer still generating on the server whose stream we are not receiving
            // (we reconnected mid-answer): poll until it finishes.
            if isStreaming { startPolling() }
        } catch {
            self.error = error.localizedDescription
        }
    }

    func send() async {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let rpc, !text.isEmpty, !isStreaming else { return }
        input = ""
        var params: [String: Any] = ["content": text, "use_rag": useRAG, "reasoning_effort": effort]
        if let conversationID { params["conversation_id"] = conversationID }
        do {
            let result = try await rpc.call("chat.send", params, as: SendResult.self)
            if conversationID == nil { title = String(text.prefix(40)) }
            conversationID = result.conversationId
            messages.append(ChatMessage(id: result.userMessageId, role: "user", content: text, status: "done"))
            messages.append(ChatMessage(id: result.messageId, role: "assistant", content: "", status: "streaming"))
            error = nil
            // Notifications can overtake the send() continuation on the main actor; replay them.
            for (method, params) in early.removeValue(forKey: result.messageId) ?? [] { handle(method, params) }
            early.removeAll()
        } catch {
            input = text
            self.error = error.localizedDescription
        }
    }

    func cancel() async {
        guard let rpc, let streaming = messages.last(where: { $0.status == "streaming" }) else { return }
        _ = try? await rpc.call("chat.cancel", ["message_id": streaming.id], as: CancelResult.self)
    }

    private func startPolling() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1.5))
                guard let self, !Task.isCancelled else { return }
                guard self.isStreaming else { return }
                await self.load()
            }
        }
    }

    private struct MessageRef: Decodable { let messageId: String }

    private func handle(_ method: String, _ params: Data) {
        guard let decoder = rpc?.decoder, method.hasPrefix("chat.") else { return }
        if let ref = try? decoder.decode(MessageRef.self, from: params),
           !messages.contains(where: { $0.id == ref.messageId }) {
            early[ref.messageId, default: []].append((method, params))
            return
        }
        switch method {
        case "chat.delta":
            guard let d = try? decoder.decode(ChatDelta.self, from: params),
                  let i = messages.firstIndex(where: { $0.id == d.messageId }) else { return }
            if let c = d.content { messages[i].content += c }
            if let r = d.reasoning { messages[i].reasoning += r }
        case "chat.sources":
            guard let s = try? decoder.decode(ChatSources.self, from: params),
                  let i = messages.firstIndex(where: { $0.id == s.messageId }) else { return }
            messages[i].sources = s.sources
        case "chat.done":
            guard let d = try? decoder.decode(ChatDone.self, from: params),
                  let i = messages.firstIndex(where: { $0.id == d.messageId }) else { return }
            messages[i].status = d.status
            messages[i].error = d.error
        default:
            break
        }
    }
}
