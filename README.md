# LocalBridge

從任何網路以 iPhone 存取家中主機上的本地 LLM 與私有文件庫，家中路由器不需要開任何 port。

- **控制面**：FRP 反向隧道承載配對與 WebRTC 信令，經 Cloudflare 與 Caddy 以 TLS 保護。
- **資料面**：WebRTC DataChannel（ICE/STUN/TURN + DTLS）。優先端對端直連，直連失敗時自動改走 TURN 中繼。資料全程以 DTLS 端對端加密，不論直連或中繼，VPS 都無法解讀。
- **身分**：一次性 QR Code 配對。裝置金鑰存放在 iPhone 的 Secure Enclave，伺服器公鑰在配對時釘選，信令中的 SDP 全部簽章，防止中間人替換 DTLS 指紋。
- **功能**：串流對話、歷史紀錄、文件上傳、RAG 檢索（BGE-M3 + FAISS）與來源引用、已授權裝置管理與撤銷，App 上即時顯示連線模式與 RTT。

```
                    ┌──────────── VPS ────────────┐
iPhone ─ WSS 信令 ─> Cloudflare ─> Caddy :8443 ─> frps ═══ 隧道 ═══ frpc ─> 後端
   │                │                 coturn :3478 │                         │
   │                └─────────────────────┬────────┘                         │
   └══════ WebRTC DataChannel（DTLS）：直連優先，失敗時經 coturn 中繼 ══════════┘
                                                         後端 ─> 推理 API / SQLite / FAISS
```

## 文件

| 文件 | 內容 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 系統組成、信任模型、連線時序圖、應用層協定、資料模型 |
| [docs/design-decisions.md](docs/design-decisions.md) | 技術選型的比較與取捨 |
| [docs/deployment.md](docs/deployment.md) | VPS、主機、iOS App 的部署與驗證 |

## 專案結構

| 路徑 | 內容 |
|---|---|
| `server/backend/` | Python 後端：FastAPI（配對、信令）、aiortc（WebRTC）、JSON-RPC、對話、RAG |
| `server/backend/tools/lbclient.py` | 參考客戶端，以 Python 實作與 App 相同的協定 |
| `server/` | 主機端 Docker Compose（後端 + frpc） |
| `vps/` | VPS 端 Docker Compose（frps + Caddy + coturn）與防火牆範本 |
| `ios/` | SwiftUI App（XcodeGen 專案描述） |
| `.github/workflows/build.yml` | 後端單元測試、iOS 未簽章 IPA 建置 |

## 技術棧

| 層 | 選擇 |
|---|---|
| 隧道 / TLS / NAT 穿透 | FRP、Caddy、coturn、WebRTC（ICE、STUN、TURN、DTLS、SCTP） |
| 後端 | Python 3.12、FastAPI、aiortc、SQLite、sentence-transformers（BGE-M3）、FAISS |
| 客戶端 | Swift、SwiftUI、Google WebRTC（stasel/WebRTC）、CryptoKit（Secure Enclave） |
| 應用層協定 | JSON-RPC 2.0 over DataChannel |

## 建置

- 後端：`server/backend/Dockerfile`；單元測試 `cd server/backend && python -m pytest`。
- iOS：推送到 `main` 後由 GitHub Actions 建置，artifact 為 `LocalBridge-unsigned-ipa`。

## 設定與機密

版控中只有範本與佔位符（`.env.example`、`*.conf.example`、`*.example`）。實際的網域、IP、token 與 TURN 密鑰只存在部署主機上不進版控的檔案中。
