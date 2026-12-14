import CryptoKit
import SwiftUI
import UniformTypeIdentifiers

struct DocumentsView: View {
    @Environment(AppModel.self) private var app
    @State private var documents: [DocumentDTO] = []
    @State private var indexedChunks = 0
    @State private var importing = false
    @State private var upload: UploadProgress?
    @State private var error: String?
    @State private var subscription: UUID?

    struct UploadProgress { var filename: String; var fraction: Double; var stage: String }

    private static let types: [UTType] = [.pdf, .plainText, UTType(filenameExtension: "md") ?? .plainText]

    var body: some View {
        NavigationStack {
            Group {
                if !app.connection.isConnected && documents.isEmpty {
                    NotConnectedView()
                } else {
                    List {
                        if let upload {
                            Section("上傳中") {
                                VStack(alignment: .leading) {
                                    Text(upload.filename)
                                    ProgressView(value: upload.fraction)
                                    Text(upload.stage).font(.caption).foregroundStyle(.secondary)
                                }
                            }
                        }
                        if let error {
                            Section { Text(error).foregroundStyle(.red) }
                        }
                        Section {
                            ForEach(documents) { doc in DocumentRow(doc: doc) }
                                .onDelete(perform: delete)
                        } header: {
                            Text("文件庫")
                        } footer: {
                            Text("共 \(indexedChunks) 個已索引段落。支援 PDF（需有文字層）、TXT、Markdown。")
                        }
                    }
                    .refreshable { await load() }
                }
            }
            .navigationTitle("文件")
            .toolbar {
                ToolbarItem(placement: .topBarLeading) { StatusPill() }
                ToolbarItem(placement: .topBarTrailing) {
                    Button { importing = true } label: { Image(systemName: "plus") }
                        .disabled(!app.connection.isConnected || upload != nil)
                }
            }
            .fileImporter(isPresented: $importing, allowedContentTypes: Self.types) { result in
                if case .success(let url) = result { Task { await uploadFile(url) } }
            }
            .task(id: app.connection.isConnected) {
                guard app.connection.isConnected else { return }
                app.rpc.unsubscribe(subscription)
                subscription = app.rpc.subscribe { method, _ in
                    if method == "documents.status" { Task { await load() } }
                }
                await load()
            }
        }
    }

    private func load() async {
        guard app.connection.isConnected else { return }
        do {
            let list = try await app.rpc.call("documents.list", as: DocumentList.self)
            documents = list.documents
            indexedChunks = list.indexedChunks
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Chunked upload over the DataChannel: begin -> chunk(seq 0..n) -> finish, SHA-256 checked by the server.
    private func uploadFile(_ url: URL) async {
        error = nil
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        guard let data = try? Data(contentsOf: url) else {
            error = "無法讀取檔案"
            return
        }
        let name = url.lastPathComponent
        upload = UploadProgress(filename: name, fraction: 0, stage: "準備中")
        defer { upload = nil }
        do {
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            let begin = try await app.rpc.call("documents.upload_begin",
                                               ["filename": name, "size": data.count, "sha256": digest],
                                               as: UploadBegin.self)
            var offset = 0
            var seq = 0
            let started = Date()
            while offset < data.count {
                let end = min(offset + begin.chunkSize, data.count)
                let chunk = data.subdata(in: offset..<end).base64EncodedString()
                _ = try await app.rpc.call("documents.upload_chunk",
                                           ["upload_id": begin.uploadId, "seq": seq, "data": chunk],
                                           as: UploadChunkResult.self)
                offset = end
                seq += 1
                let rate = Double(offset) / max(Date().timeIntervalSince(started), 0.001) / 1024
                upload?.fraction = Double(offset) / Double(data.count)
                upload?.stage = String(format: "傳送中 %.0f KiB/s", rate)
            }
            let done = try await app.rpc.call("documents.upload_finish", ["upload_id": begin.uploadId],
                                              as: UploadFinish.self)
            if done.duplicate { error = "相同內容的文件已存在" }
            await load()
        } catch {
            self.error = "上傳失敗：\(error.localizedDescription)"
        }
    }

    private func delete(at offsets: IndexSet) {
        let ids = offsets.map { documents[$0].id }
        Task {
            for id in ids {
                do { _ = try await app.rpc.call("documents.delete", ["id": id], as: OKResult.self) }
                catch { self.error = error.localizedDescription }
            }
            await load()
        }
    }
}

private struct DocumentRow: View {
    let doc: DocumentDTO

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(doc.filename).lineLimit(1)
            HStack {
                switch doc.status {
                case "ready": Label("\(doc.chunkCount) 段", systemImage: "checkmark.circle").foregroundStyle(.green)
                case "indexing": Label("索引中", systemImage: "hourglass").foregroundStyle(.orange)
                default: Label(doc.error ?? "失敗", systemImage: "xmark.circle").foregroundStyle(.red)
                }
                Spacer()
                Text(ByteCountFormatter.string(fromByteCount: Int64(doc.size), countStyle: .file))
                    .foregroundStyle(.secondary)
            }
            .font(.caption)
        }
    }
}
