import Foundation

// Decodable mirrors of the server's JSON-RPC results and notifications.
// The decoder converts snake_case keys, so `chunk_count` arrives as `chunkCount`.

struct Pong: Decodable { let serverTime: Int64 }
struct OKResult: Decodable { let ok: Bool }

struct ServerInfo: Decodable {
    let version: String
    let models: [String]
    let defaultModel: String?
    let llmError: String?
    let embedModel: String
    let indexedChunks: Int
    let serverFingerprint: String
}

// MARK: conversations

struct ConversationSummary: Decodable, Identifiable, Hashable {
    let id: String
    let title: String
    let createdAt: Int64
    let updatedAt: Int64
    let preview: String
}

struct ConversationList: Decodable { let conversations: [ConversationSummary] }

struct Source: Decodable, Identifiable, Hashable {
    let n: Int
    let documentId: String
    let filename: String
    let page: Int?
    let score: Double
    let text: String
    var id: Int { n }

    var label: String { "[\(n)] \(filename)" + (page.map { " p.\($0)" } ?? "") }
}

struct MessageDTO: Decodable {
    let id: String
    let role: String
    let content: String
    let reasoning: String
    let sources: [Source]
    let status: String
    let error: String?
    let ragStatus: String?      // nil (RAG off) | ok | empty | error
    let ragError: String?
    let ragTrace: [RetrievalStep]?  // rounds of the retrieval loop (empty when RAG was off)
    let truncated: Bool?        // set by the server when one message alone exceeded the page budget
    let createdAt: Int64
}

struct ConversationMeta: Decodable { let id: String; let title: String }
struct ConversationDetail: Decodable {
    let conversation: ConversationMeta
    let messages: [MessageDTO]          // one page, oldest first
    let hasMore: Bool?
    let nextBefore: Int64?              // pass as `before` to fetch the previous page
}

struct SendResult: Decodable { let conversationId: String; let userMessageId: String; let messageId: String }
struct CancelResult: Decodable { let cancelled: Bool }

/// One round of the server's retrieval loop: the searches it ran and the passages it read further.
struct RetrievalStep: Decodable, Hashable {
    let round: Int
    let queries: [String]
    let expanded: [String]
    let added: Int
    let note: String
}

struct ChatDelta: Decodable { let messageId: String; let content: String?; let reasoning: String? }
struct ChatSources: Decodable {
    let messageId: String
    let status: String?                 // ok | empty | error
    let error: String?
    let sources: [Source]
}
struct ChatDone: Decodable {
    let messageId: String
    let conversationId: String
    let status: String
    let error: String?
    let model: String?
}

// MARK: documents

struct DocumentDTO: Decodable, Identifiable, Hashable {
    let id: String
    let filename: String
    let mime: String?
    let size: Int
    let status: String
    let error: String?
    let chunkCount: Int
    let createdAt: Int64
}

struct DocumentList: Decodable { let documents: [DocumentDTO]; let indexedChunks: Int }
struct UploadBegin: Decodable { let uploadId: String; let chunkSize: Int }
struct UploadChunkResult: Decodable { let received: Int }
struct UploadFinish: Decodable { let documentId: String; let status: String; let duplicate: Bool }
struct DocumentStatus: Decodable {
    let documentId: String
    let status: String
    let error: String?
    let chunks: Int?
    let stage: String?
}

// MARK: devices

struct DeviceDTO: Decodable, Identifiable, Hashable {
    let id: String
    let name: String
    let fingerprint: String
    let createdAt: Int64
    let lastSeenAt: Int64?
    let revokedAt: Int64?
    let isCurrent: Bool
    let online: Bool
}

struct DeviceList: Decodable { let devices: [DeviceDTO] }

struct RevokeResult: Decodable {
    let ok: Bool
    let isSelf: Bool
    enum CodingKeys: String, CodingKey { case ok, isSelf = "self" }
}

extension Int64 {
    /// Server timestamps are Unix epoch milliseconds.
    var date: Date { Date(timeIntervalSince1970: TimeInterval(self) / 1000) }
}
