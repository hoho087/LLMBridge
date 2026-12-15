# 架構

本文件說明系統組成、信任模型、連線流程與應用層協定。技術選型的比較與取捨見 [design-decisions.md](design-decisions.md)，部署步驟見 [deployment.md](deployment.md)。

---

## 1. 目標與範圍

讓 iPhone 能在任何網路（家裡 Wi-Fi、學校、4G/5G）安全地使用家用主機上的本地 LLM 與私有文件庫，且：

- 家中路由器**不開任何 port forwarding**，家用主機不需要公網 IP。
- 公網 VPS 只負責「介紹」雙方（信令）和在不得已時「轉送加密封包」（TURN），**看不到也改不了業務資料**。
- 能直連就直連（低延遲、不耗 VPS 頻寬）；不能直連就自動改走中繼；網路切換（Wi-Fi ↔ 行動網路）後自動重連。

不在範圍內：在 App 內做 Agent、多使用者帳號系統、重新部署推理服務（直接串家用主機上既有的 OpenAI 相容推理 API）。

---

## 2. 部署假設

設計針對以下環境條件；每一項都直接影響某個設計決定。

| 條件 | 對設計的影響 |
|---|---|
| 家用主機在 NAT 後方，沒有公網 IP，也不設定 port forwarding | 用 FRP 由內往外建立隧道承載信令；資料面靠 ICE 打洞或 TURN |
| VPS 上可能已有其他服務占用 80/443 | 本專案的 Caddy 改用 8443（Cloudflare 支援代理的 HTTPS port），不修改既有服務 |
| VPS 防火牆可能是 `policy drop`，且由其他服務管理（每次載入都重建規則表） | nftables 中任何 base chain 的 drop 都是最終結果，無法另開一張表放行；改以 `PartOf=` 的 systemd unit，在既有規則載入後附加放行規則 |
| 既有防火牆會丟棄經 DNAT 轉發到其他 port 的流量 | VPS 上三個服務一律 `network_mode: host`，不用 Docker port publish（coturn 的 relay port 範圍本來也不適合 publish） |
| 雲端 VPS 多為 1:1 NAT（網卡上只有內網 IP） | coturn 必須設定 `external-ip=<公網>/<內網>`，否則 relay candidate 會是內網位址 |
| VPS 規格小（約 2 vCPU / 2 GB RAM） | 三個服務都選輕量實作（frps、Caddy、coturn 各數十 MB） |
| 家用主機的 GPU 已由推理服務占用 | BGE embedding 在 CPU 上執行 |

## 3. 系統總覽

```mermaid
flowchart LR
  subgraph Phone["iPhone（SwiftUI App）"]
    UI[UI：對話 / 文件 / 裝置 / 連線狀態]
    CM[ConnectionManager<br/>狀態機・重連・RTT]
    SE[(Secure Enclave<br/>裝置私鑰)]
  end

  subgraph VPS["公網 VPS <VPS_EIP>"]
    CADDY[Caddy :8443<br/>TLS 終結]
    FRPS[frps :7000<br/>反向隧道伺服端]
    TURN[coturn :3478<br/>STUN / TURN<br/>relay 49160-49200/udp]
  end

  subgraph Home["家用主機（家中，NAT 後方）"]
    FRPC[frpc]
    API[後端<br/>FastAPI + aiortc<br/>127.0.0.1:8000]
    DB[(SQLite)]
    VEC[(FAISS + BGE)]
    LLM[既有推理 API<br/>:8080]
  end

  UI --> CM
  CM -- "① HTTPS/WSS 信令（經 VPS）" --> CADDY --> FRPS
  FRPC -- "主動外連 TLS 隧道" --> FRPS
  FRPC --> API
  CM == "② WebRTC DataChannel（DTLS 加密）<br/>首選：P2P 直連" ==> API
  CM -. "③ 直連失敗：經 TURN 中繼<br/>（仍是端對端 DTLS）" .-> TURN -.-> API
  API --> DB
  API --> VEC
  API --> LLM
```

系統分成兩個平面，這是整個設計的核心（和 Tailscale 相同）：

| 平面 | 走哪裡 | 傳什麼 | VPS 的角色 |
|---|---|---|---|
| **控制面**（control plane） | iPhone → Cloudflare → Caddy → frps → frpc → 後端 | 配對、身分驗證、SDP/ICE 交換（信令） | 看得到內容，但改不了（有簽章保護，見 §6） |
| **資料面**（data plane） | WebRTC DataChannel：直連，或經 coturn 中繼 | 對話、歷史、文件、RAG、裝置管理 | 直連時完全不經過；中繼時只轉送加密的 UDP 封包 |

對照 Tailscale：

| Tailscale | 本專案 | 說明 |
|---|---|---|
| Coordination server（控制伺服器） | 後端的信令 endpoint（經 FRP 暴露） | 交換雙方的公鑰與候選位址 |
| DISCO + STUN 打洞 | ICE（RFC 8445）+ STUN（RFC 8489） | 收集候選位址、做連通性檢查 |
| DERP 中繼 | TURN（RFC 8656，coturn） | 打洞失敗時轉送加密封包 |
| WireGuard（Noise IK） | DTLS 1.2（WebRTC 內建） | 端對端加密 |
| 節點金鑰由控制伺服器分發 | **伺服器公鑰透過 QR Code 帶外取得並釘選** | 不依賴控制伺服器分發金鑰，信令路徑上的節點無法替換身分 |

兩點差異：

- **Tailscale 先走 DERP、之後才「升級」成直連**，使用者不必等待；WebRTC 的 ICE 是先做完連通性檢查、選定一組 candidate pair 才開始傳資料，所以建連慢一點，但規格標準、函式庫成熟。
- **Tailscale 的 DERP 跑在 HTTPS（TCP 443）上**，幾乎穿得過任何防火牆；本專案的 TURN 跑在 3478（UDP，退而求其次 TCP），在「只放行 443」的嚴格網路會失敗（取捨見 [design-decisions.md](design-decisions.md) §2.2）。

---

## 4. 元件與職責

### 4.1 VPS（`vps/`，Docker Compose，三個服務都用 host network）

| 元件 | 職責 | 不做什麼 |
|---|---|---|
| **frps** | 接受家用主機的 frpc 主動外連（TLS + token），把 `127.0.0.1:18000` 的連線轉回家用主機 | 不對外暴露業務 port；只綁 localhost |
| **Caddy** | 在 `:8443` 終結 TLS，反向代理到 `127.0.0.1:18000`（含 WebSocket） | 不使用 VPS 上其他服務的 80/443 |
| **coturn** | STUN（讓客戶端知道自己的公網位址）、TURN 中繼（直連失敗時轉送 UDP） | 不允許轉送到內網位址（`denied-peer-ip`），只接受短期憑證 |

### 4.2 家用主機（`server/`，Docker Compose）

| 元件 | 職責 |
|---|---|
| **frpc** | 主動連到 VPS:7000，建立反向隧道，把 VPS 的 18000 對應到本機 127.0.0.1:8000 |
| **backend**（Python） | 單一程序，內含下列模組 |

後端模組切分（`server/backend/app/`）：

| 模組 | 職責 |
|---|---|
| `config.py` | 讀環境變數（不引入設定框架） |
| `db.py` | SQLite 連線、schema 建立 |
| `identity.py` | 伺服器身分金鑰（P-256）的產生與讀取、ECDSA 簽章與驗章 |
| `pairing.py` | 一次性配對 token 的產生、兌換、裝置註冊 |
| `turn_creds.py` | 依 TURN REST API 規範簽發短期 TURN 帳密 |
| `http_api.py` | FastAPI：`POST /api/pair`、`GET /healthz`、`WS /ws/signal` |
| `signaling.py` | WebSocket 信令狀態機：挑戰-回應驗證 → 收 offer → 回 answer |
| `peer.py` | aiortc `RTCPeerConnection` 的生命週期、每台裝置一條連線、撤銷時強制關閉 |
| `rpc.py` | JSON-RPC 2.0 分派器（跑在 DataChannel 上），含串流通知 |
| `services/chat.py` | 對話與歷史、呼叫 LLM、組 RAG prompt |
| `services/documents.py` | 分塊上傳、解析、分段、觸發索引 |
| `services/devices.py` | 裝置列表、撤銷 |
| `llm.py` | 以 httpx 呼叫 OpenAI 相容 `/v1/chat/completions`（回答用串流，檢索規劃用非串流） |
| `rag/embedder.py` | BGE embedding（sentence-transformers，CPU） |
| `rag/index.py` | FAISS 索引的增刪查與持久化 |
| `rag/retriever.py` | 單次向量檢索、讀取相鄰段落 |
| `rag/loop.py` | 多輪檢索：查詢改寫、追加檢索、讀取前後文 |
| `cli.py` | 主機端管理指令：產生配對 QR、列出/撤銷裝置 |
| `tools/lbclient.py` | 參考客戶端：以 Python 實作與 App 相同的協定，用於測試與網路診斷 |

**HTTP 與 DataChannel 的分工**：HTTP 只處理「還沒有 WebRTC 連線之前必須做的事」（配對、信令）。所有業務 API 都只存在於 DataChannel 上的 JSON-RPC，所以業務資料不可能意外走 VPS。

### 4.3 iPhone App（`ios/`，SwiftUI，iOS 17+）

| 模組 | 職責 |
|---|---|
| `Identity/` | Secure Enclave P-256 金鑰、Keychain 儲存（裝置 ID、伺服器 URL、伺服器公鑰） |
| `Pairing/` | QR 掃描（VisionKit `DataScannerViewController`）、配對流程 |
| `Transport/SignalingClient` | `URLSessionWebSocketTask` 信令 |
| `Transport/PeerLink` | 包裝 Google WebRTC（`RTCPeerConnection`、DataChannel、stats） |
| `Transport/ConnectionManager` | 連線狀態機、指數退避重連、`NWPathMonitor` 網路切換偵測、模式與 RTT 判定 |
| `Transport/RPCClient` | JSON-RPC 2.0 請求/回應配對、串流通知分派 |
| `Features/*` | 對話、歷史、文件、裝置管理、連線狀態畫面 |

建置：XcodeGen 由 `project.yml` 產生 Xcode 專案（不把 `.pbxproj` 放進版控），GitHub Actions 的 macOS runner 編譯出未簽章 IPA。

---

## 5. 埠號與網路規劃

| 主機 | Port | 協定 | 誰會連 | 防火牆 |
|---|---|---|---|---|
| VPS | 8443 | TCP（HTTPS/WSS） | iPhone（經 Cloudflare） | 需新增放行 |
| VPS | 7000 | TCP（frp，TLS） | 家用主機的 frpc | 需新增放行 |
| VPS | 3478 | UDP + TCP（STUN/TURN） | iPhone、家用主機 | 需新增放行 |
| VPS | 49160–49200 | UDP（TURN relay） | 對端的 ICE 封包 | 需新增放行 |
| VPS | 127.0.0.1:18000 | TCP | Caddy → frps | 只綁 localhost |
| VPS | 127.0.0.1:7500 | TCP（frps 儀表板） | 你，經 `ssh -L` | 只綁 localhost |
| 家用主機 | 127.0.0.1:8000 | TCP（後端 HTTP） | frpc | 只綁 localhost |
| 家用主機 | 隨機高位 UDP | ICE | iPhone / coturn | 家用路由器**不需設定** |

relay 範圍刻意只開 41 個 port：每條 TURN allocation 佔一個 port，個人使用綽綽有餘，攻擊面也比預設的 49152–65535 小得多。

後端容器用 `network_mode: host` 的原因：ICE 需要收集**真實網卡位址**當作 host candidate。若用 Docker 預設 bridge，aiortc 只看得到 `172.17.x.x`，LAN 直連就失效，而且 NAT 打洞多了一層 Docker NAT。

---

## 6. 信任模型與安全設計

### 6.1 三把鑰匙

| 金鑰 | 演算法 | 存放 | 用途 |
|---|---|---|---|
| 伺服器身分金鑰 | ECDSA P-256 | 家用主機 `data/server_key.pem`（0600） | 簽署 answer SDP、配對回應 |
| 裝置身分金鑰 | ECDSA P-256 | iPhone **Secure Enclave**（私鑰不可匯出） | 簽署驗證挑戰、offer SDP |
| TURN 共享密鑰 | HMAC-SHA1（TURN REST API） | VPS coturn 與家用主機後端各一份 | 後端簽發 10 分鐘有效的 TURN 帳密 |

選 P-256 而非 Ed25519 的唯一理由：iPhone 的 Secure Enclave 只支援 P-256。

### 6.2 為什麼經過 VPS 的信令不會被竄改

信令會依序經過 Cloudflare、Caddy、frps，三者都能讀到明文。WebRTC 的端對端加密靠 DTLS，而 DTLS 憑證的指紋（`a=fingerprint`）就寫在 SDP 裡。**如果中間人能換掉 SDP 裡的指紋，就能做 MITM**。

對策（概念同 RFC 8827 的 identity assertion，但簡化為釘選金鑰）：

1. 配對時，QR Code 直接帶著**伺服器公鑰**。QR 是從家用主機的終端機螢幕「帶外」傳到手機的，不經過網路，中間人無法竄改。
2. 裝置產生 Secure Enclave 金鑰，把公鑰註冊給伺服器。
3. 每次建連，雙方對 `nonce || 角色 || SDP` 簽章；收方用釘選的對方公鑰驗章，驗不過就中止。
4. WebRTC 堆疊在 DTLS 握手時會比對對方憑證與 SDP 中的指紋，不符就斷線。

結果：**能被 VPS 竄改的東西，都會被簽章驗證擋下；能被 VPS 看到的東西（SDP 中的 IP 位址、指紋），不足以解密資料。** DTLS 使用 ECDHE，具前向保密。

### 6.3 威脅與防護對照

| 威脅 | 防護 | 殘餘風險 |
|---|---|---|
| 網路竊聽（咖啡廳 Wi-Fi） | 信令 TLS；資料面 DTLS | — |
| VPS / Cloudflare 被入侵，試圖 MITM | SDP 簽章 + 釘選公鑰 | 可以讓服務中斷（DoS），但無法解密 |
| VPS 被入侵，搶先兌換配對 token | token 一次性、10 分鐘過期、只存雜湊 | 合法配對會失敗（看得出異常）；多出的裝置可撤銷 |
| 手機遺失 | 從其他裝置或主機 CLI 撤銷；撤銷立即中斷現有連線 | 撤銷前的這段時間 |
| 私鑰被複製 | Secure Enclave 私鑰不可匯出 | 模擬器沒有 SE，改用 Keychain 軟體金鑰（僅開發用） |
| 重放舊的驗證訊息 | 伺服器每次給新的隨機 nonce，簽章涵蓋 nonce | — |
| 濫用 TURN 當免費 proxy | 短期 HMAC 帳密；`denied-peer-ip` 禁止中繼到內網；relay port 範圍小 | 合法裝置的帳密在 10 分鐘內可被濫用 |
| frp 隧道被冒用 | frp `auth.token` + TLS；`allowPorts` 只允許 18000 | — |

---

## 7. 連線時序圖

### 7.1 一次性配對

```mermaid
sequenceDiagram
  autonumber
  actor U as 你（在家用主機前）
  participant CLI as 後端 CLI
  participant DB as SQLite
  participant P as iPhone App
  participant SE as Secure Enclave
  participant V as VPS（Cloudflare→Caddy→frps）
  participant B as 後端 HTTP

  U->>CLI: docker compose exec backend python -m app.cli pair
  CLI->>DB: 存 SHA-256(token)，10 分鐘過期
  CLI-->>U: 終端機顯示 QR<br/>localbridge://pair?url=…&t=token&sk=伺服器公鑰
  P->>P: 掃 QR（帶外通道，中間人碰不到）
  P->>SE: 產生 P-256 金鑰對
  SE-->>P: 公鑰（私鑰留在 SE）
  P->>SE: 簽章("LB-PAIR-v1" ‖ token ‖ 裝置公鑰)
  P->>V: POST /api/pair {token, name, pubkey, sig}
  V->>B: 原樣轉送
  B->>DB: 驗 token（存在、未過期、未使用）→ 標記已用
  B->>B: 驗裝置簽章（證明持有私鑰）
  B->>DB: 新增 device
  B->>B: 伺服器簽章("LB-PAIRED-v1" ‖ device_id ‖ 裝置公鑰)
  B-->>P: {device_id, sig}
  P->>P: 用 QR 中的伺服器公鑰驗章
  P->>P: Keychain 存 device_id、URL、伺服器公鑰
```

### 7.2 建立連線：信令 → ICE → DTLS → DataChannel

```mermaid
sequenceDiagram
  autonumber
  participant P as iPhone
  participant T as coturn（STUN/TURN）
  participant V as VPS 信令路徑
  participant B as 後端（aiortc）

  P->>V: WSS /ws/signal
  V->>B: 轉送
  B-->>P: {type: challenge, nonce}
  P->>P: SE 簽章("LB-AUTH-v1" ‖ nonce)
  P->>B: {type: auth, device_id, sig}
  B->>B: 驗章、檢查未撤銷
  B-->>P: {type: auth_ok, ice_servers: [stun, turn 短期帳密]}

  Note over P,T: ICE candidate 收集（vanilla ICE：收集完成，或取得 relay 後再等 0.2 秒）
  P->>P: host candidate（本機網卡位址）
  P->>T: STUN Binding Request
  T-->>P: srflx candidate（NAT 對外位址）
  P->>T: TURN Allocate（帶 HMAC 帳密）
  T-->>P: relay candidate（<VPS_EIP>:491xx）

  P->>P: createOffer（含 DTLS 指紋與已收集的 candidates）
  P->>B: {type: offer, sdp, sig(nonce ‖ "offer" ‖ sdp)}
  B->>B: 驗 offer 簽章
  B->>T: 後端也收集 host / srflx / relay
  B->>B: createAnswer
  B-->>P: {type: answer, sdp, sig(nonce ‖ "answer" ‖ sdp)}
  P->>P: 用釘選的伺服器公鑰驗 answer

  Note over P,B: ICE 連通性檢查：所有 candidate pair 互送 STUN Binding<br/>依優先序 host > srflx/prflx > relay 選出可用的一組
  P-)B: STUN checks（打洞）
  B-)P: STUN checks（打洞）
  Note over P,B: DTLS 握手（雙方比對憑證與 SDP 中的指紋）→ SCTP → DataChannel "rpc" open
  P->>V: {type: bye}，關閉 WebSocket（之後 VPS 上不再有這條連線的任何流量）
  P->>B: JSON-RPC over DataChannel（業務資料）
  P->>P: 讀 stats：selected candidate pair 的類型與位址 → 顯示連線模式與 RTT
```

### 7.3 直連失敗、自動改走 TURN 中繼

ICE 本身就包含 fallback：relay candidate 和其他 candidate 一起參與檢查，只是優先序最低。當雙方 NAT 都是對稱型（symmetric NAT，常見於行動網路的 CGNAT），host 和 srflx 的檢查都會失敗，最後成功的只剩 relay pair。

```mermaid
sequenceDiagram
  autonumber
  participant P as iPhone（行動網路，對稱 NAT）
  participant T as coturn relay <VPS_EIP>:49170
  participant B as 家用主機（家用 NAT）

  Note over P,B: 信令同 7.2，雙方已交換所有 candidates
  P--xB: host ↔ host：不同網段，失敗
  P--xB: srflx ↔ srflx：對稱 NAT 對每個目的地配不同 port，失敗
  B->>T: 對 iPhone 的 relay candidate 送 STUN check
  T->>P: 轉送（UDP over TURN）
  P-->>T: 回應
  T-->>B: 轉送
  Note over P,B: relay pair 成功 → 被提名（nominated）
  Note over P,B: DTLS 仍在 iPhone 與家用主機兩端之間握手<br/>coturn 只看得到加密後的 UDP 封包
  P->>P: 顯示「中繼（TURN）」與 RTT
```

App 設定中提供「強制中繼」開關（`iceTransportPolicy = .relay`），用於診斷，並比較直連與中繼兩種路徑的 RTT。

### 7.4 斷線偵測與重連

aiortc 不支援 ICE restart，所以採用「整條 PeerConnection 重建」：簡單、可預期，代價是多一次信令往返（約 1–2 秒）。

```mermaid
sequenceDiagram
  autonumber
  participant N as NWPathMonitor
  participant C as ConnectionManager
  participant B as 後端

  Note over C: 狀態 connected(direct)
  N-->>C: 網路路徑改變（Wi-Fi → 5G）
  C->>C: 狀態 → reconnecting，關閉舊 PeerConnection
  C->>B: 重新走 7.2（新 WSS、新 offer）
  alt 成功
    B-->>C: answer → ICE → DTLS → DataChannel open
    C->>C: 狀態 → connected(relay 或 direct)，退避計數歸零
  else 失敗
    C->>C: 等待 1s, 2s, 4s … 上限 30s（加隨機抖動）後重試
  end
  Note over C: 其他觸發條件：ICE state failed / disconnected 超過 5 秒、<br/>DataChannel 關閉、App 回到前景
```

串流對話進行中斷線：後端**繼續**把回答生成完並寫入歷史；App 重連後重新讀取該對話，顯示完整內容。

### 7.5 撤銷裝置

```mermaid
sequenceDiagram
  autonumber
  participant A as 裝置 A（操作者）
  participant B as 後端
  participant X as 裝置 X（被撤銷）

  A->>B: JSON-RPC devices.revoke {device_id: X}
  B->>B: devices.revoked_at = now
  B->>X: 關閉 X 的 DataChannel 與 PeerConnection
  B-->>A: ok
  X->>B: 自動重連：WSS auth
  B-->>X: {type: error, code: "revoked"}
  X->>X: 清除 Keychain 中的配對資料 → 回到配對畫面
```

也可以在主機上執行 `python -m app.cli revoke <id>`，效果相同。

### 7.6 對話 + RAG（在 DataChannel 內）

```mermaid
sequenceDiagram
  autonumber
  participant P as iPhone
  participant B as 後端
  participant F as FAISS + BGE
  participant L as LLM 推理服務

  P->>B: chat.send {conversation_id, content, use_rag: true}
  B-->>P: result {message_id}
  B->>L: 改寫查詢（非串流，思考關閉）
  L-->>B: {"queries": [...]}
  loop 每一輪（最多 LB_RAG_ROUNDS 輪）
    B->>F: 各查詢 → BGE 向量 → top-k 相似段落
    F-->>B: 段落（文件名、頁碼、內文）
    B-->>P: 通知 chat.retrieval {message_id, round, queries, expanded, added}
    B->>L: 目前的段落是否足夠？（非串流）
    L-->>B: {"enough", "queries", "expand"}
  end
  B-->>P: 通知 chat.sources {message_id, status: ok|empty|error, sources[]}
  B->>L: POST /v1/chat/completions（stream）<br/>system：附上編號段落，要求以 [n] 引用
  loop SSE 串流
    L-->>B: delta
    B-->>P: 通知 chat.delta {message_id, content | reasoning}
  end
  B->>B: 完整回答寫入 SQLite
  B-->>P: 通知 chat.done {message_id, usage}
```

---

## 8. 應用層協定：JSON-RPC 2.0 over DataChannel

DataChannel 提供的是「可靠、有序的訊息通道」，上面還需要一層請求/回應語意。不自訂格式，直接採用 **JSON-RPC 2.0**（成熟、規格只有幾頁、兩端都好實作）：

- 請求/回應：`{"jsonrpc":"2.0","id":7,"method":"conversations.list","params":{}}`
- 串流用**通知**（沒有 `id` 的訊息）：`{"jsonrpc":"2.0","method":"chat.delta","params":{"message_id":"…","content":"…"}}`
- 錯誤用規格內的 `error` 物件。

方法清單：

| 方法 | 說明 |
|---|---|
| `ping` | 應用層 RTT 量測（與 WebRTC stats 交叉比對） |
| `server.info` | 版本、目前可用模型 |
| `chat.send` / `chat.cancel` | 送出訊息（回應以通知串流）/ 中止生成 |
| `conversations.list` / `get` / `rename` / `delete` | 歷史紀錄；`get` 由新到舊分頁（`before` 游標），每頁同時受筆數與編碼後大小限制 |
| `documents.upload_begin` / `upload_chunk` / `upload_finish` | 分塊上傳（每塊 48 KB、base64、整檔 SHA-256 校驗） |
| `documents.list` / `delete` | 文件管理（刪除時同步移除 FAISS 向量） |
| `devices.list` / `revoke` | 已授權裝置管理 |

分塊的原因：SCTP 單一訊息大小有實作上限（常見 64 KB–256 KB），且大訊息會阻塞同一通道上的串流通知。

**訊息大小上限**：一個 JSON-RPC 訊息必須放進一個 DataChannel 訊息，雙方在 SDP 中協商 `a=max-message-size`，libwebrtc 常見為 256 KiB。因此：

- 會隨資料量增長的回應（對話歷史）一律分頁，每頁以編碼後約 160 KiB 為上限；單一訊息本身過大時截斷 reasoning 與內容並標示 `truncated`。
- 分派器在送出前檢查每個回應的大小，超過上限時改回傳錯誤 `-32011`（response too large），而不是讓傳送失敗、請求永遠沒有回應。

---

## 9. 資料模型（SQLite）

```text
devices        (id, name, public_key, created_at, last_seen_at, revoked_at)
pairing_tokens (token_hash, name_hint, created_at, expires_at, used_at)
conversations  (id, title, created_at, updated_at)
messages       (id, conversation_id, role, content, reasoning, sources_json, status, created_at)
documents      (id, filename, mime, size, sha256, status, error, chunk_count, created_at)
chunks         (id INTEGER PRIMARY KEY  ← 同時是 FAISS 向量 ID, document_id, ord, page, text)
```

FAISS 只存向量和整數 ID，原文放在 SQLite，兩者以 `chunks.id` 對應。

---

## 10. RAG 管線

1. **解析**：`.txt` / `.md` 直接讀；`.pdf` 用 `pypdf` 逐頁抽文字（保留頁碼供引用）。不支援掃描圖檔 PDF（需要 OCR，超出範圍）。
2. **分段**：約 800 字元一段、重疊 150 字元，盡量在段落或句號處切。
3. **向量化**：`BAAI/bge-m3`（多語言、中英混合效果好、輸出 1024 維），在 CPU 上執行，輸出做 L2 正規化。
4. **索引**：`faiss.IndexIDMap2(IndexFlatIP(1024))`。向量已正規化，所以內積等於 cosine 相似度。資料量在數十萬段以內，暴力搜尋（Flat）是精確解且夠快，不需要 IVF/HNSW 的近似索引。
5. **多輪檢索**（`rag/loop.py`）：
   - **第 1 輪：查詢改寫**。模型參考最近幾則對話，把問題改寫成 1–4 條獨立的檢索查詢：代名詞換成具體名稱、刪去與主題無關的字詞、子問題分開、中文問題附上英文術語。原問題本身也一併檢索。
   - **第 2 輪起：檢查與追加**。模型看過目前的段落後回覆 JSON：已足夠就停止；不足時列出新的查詢（已搜尋過的不會重複），或指定要讀取前後文的段落編號。讀取前後文會把相鄰段落接起來（去掉分段時的重疊），讓被截斷的條文或表格說明完整。
   - 每條查詢取 top-6，相似度低於門檻（`LB_RAG_MIN_SCORE`）的丟棄。同一文件相鄰的段落合併成一段，每份文件最多 4 段，總數最多 `LB_RAG_MAX_SOURCES`（預設 10）段。
   - 輪數上限為 `LB_RAG_ROUNDS`（預設 3）；設為 0 則不呼叫模型，只用原問題檢索一次。改寫或檢查的呼叫失敗時，保留已取得的段落並停止追加，不會讓整個檢索失敗。
   - 每一輪都以 `chat.retrieval` 通知送給 App，並存入 `messages.rag_trace_json`；App 在回答下方的「檢索過程」列出每輪的查詢與讀取前後文的段落。
6. **檢索結果明確分為三種**：找到段落（`ok`）、沒有超過門檻的段落（`empty`）、檢索發生錯誤（`error`）。後兩者會在 system prompt 中要求模型開頭明確說明未參考文件庫，App 也在回答下方標示狀態，並存入資料庫。
7. **生成**：段落以 `[1]…[n]` 編號放進 system prompt，要求模型引用編號；來源清單另外以 `chat.sources` 通知送給 App，App 把回答中的 `[n]` 渲染成可點開的來源卡片；卡片顯示完整段落，與模型看到的內容一致。

---

## 11. 技術選型摘要

每一項的完整比較見 [design-decisions.md](design-decisions.md)，這裡只列結論與一句話理由。

| 需求 | 選擇 | 主要理由 | 主要代價 |
|---|---|---|---|
| 反向隧道 | **FRP** | 自架、設定簡單、單一執行檔、支援 TLS 與 token；不依賴第三方帳號 | 需要自己維護 VPS |
| TLS 終結 | **Caddy** | 設定極短、預設安全、WebSocket 不需額外設定 | 比 nginx 多用一點記憶體 |
| NAT 穿透 + 加密 | **WebRTC（ICE/STUN/TURN + DTLS + SCTP DataChannel）** | IETF 標準組合，iOS 與 Python 都有成熟實作，內建 fallback | 協定堆疊厚、除錯門檻高、建連比 WireGuard 慢 |
| 後端 WebRTC | **aiortc** | 純 Python、與 FastAPI 同在 asyncio 事件迴圈 | 吞吐量有限（數 MB/s），不支援 ICE restart |
| iOS WebRTC | **Google WebRTC（stasel/WebRTC 預編譯 SPM 套件）** | Safari/Chrome 同一份實作，最成熟 | 二進位檔約 20 MB |
| TURN | **coturn** | 事實上的標準實作，支援 TURN REST API 短期憑證 | 設定項目多 |
| 後端框架 | **FastAPI** | 原生 asyncio + WebSocket，和 aiortc、httpx 串流同一個事件迴圈 | — |
| 資料庫 | **SQLite** | 單使用者、單程序，免維運，一個檔案即可備份 | 不適合多程序高並發寫入 |
| Embedding | **BGE-M3** | 開源、中文表現好、可離線 | CPU 上每段約數十毫秒 |
| 向量索引 | **FAISS（Flat）** | 業界標準函式庫，精確搜尋，無須另起服務 | 刪除需搭配 IDMap，無內建持久化（自行存檔） |
| 應用層協定 | **JSON-RPC 2.0** | 現成規格，支援通知（串流） | JSON 的 base64 上傳多 33% 體積 |
| 裝置身分 | **Secure Enclave P-256 + ECDSA** | 私鑰不可匯出，硬體綁定 | 模擬器無 SE |
| iOS 建置 | **XcodeGen + GitHub Actions** | 公開 repo 的 macOS runner 免費；project.yml 可讀可 diff | 未簽章 IPA 需側載 |
