# 技術選型與取捨

每一節依序說明：需求、候選方案比較、選擇與理由、代價以及何時會改選別的方案。系統架構見 [architecture.md](architecture.md)。

---

## 1. 反向隧道（讓外部連得到 NAT 後的主機）

**需求**：家用主機在家用 NAT 後方，沒有公網 IP，也不想在路由器上開 port forwarding。只需要一條低流量的通道承載配對與信令。

| 方案 | 原理 | 優點 | 缺點 |
|---|---|---|---|
| **FRP（選用）** | frpc 由內往外連 frps，frps 把公網請求沿這條連線倒送回來 | 自架、單一執行檔、TOML 設定、內建 TLS 與 token、有儀表板 | 要自己維護 VPS |
| SSH `-R` 反向轉發 | 同樣是由內往外，靠 SSH 連線承載 | 零額外軟體 | 斷線重連要靠 autossh；權限控管粗糙；一個 port 一條 |
| Cloudflare Tunnel | cloudflared 由內往外連 Cloudflare | 免 VPS、免開 port | 綁定 Cloudflare 帳號與服務條款；隧道端點不在自己的主機上，無法與 TURN 共用同一個公網節點 |
| ngrok | 同上，商業服務 | 最簡單 | 免費版網址會變、有流量限制 |
| Tailscale Funnel | 經 Tailscale 的中繼對外 | 與 Tailscale 整合 | 依賴第三方控制平面與帳號；只提供 HTTPS 入口，不處理 App 端的點對點連線 |

**選 FRP 的理由**：本專案需要「一台自己能完全控制的公網節點」來同時跑隧道、TLS 與 TURN。FRP 是這個角色最輕量、最成熟的開源實作，而且狀態透明（儀表板可檢視各 proxy 與連線），便於維運。

**為什麼隧道只承載信令、不承載資料**：FRP 是 TCP 層的轉發，所有流量都會繞經 VPS（延遲增加、頻寬受 VPS 限制），而且 VPS 上的 Caddy 會解開 TLS。只讓它做「介紹」，資料改走 WebRTC，是本專案的核心設計。

---

## 2. NAT 穿透與端對端加密

**需求**：手機與主機之間盡量直連；直連失敗要自動退回中繼；全程端對端加密；手機端要有成熟的實作。

| 方案 | NAT 穿透 | 加密 | iOS 支援 | 評估 |
|---|---|---|---|---|
| **WebRTC（ICE + STUN + TURN + DTLS + SCTP）（選用）** | ICE（RFC 8445）標準化的候選收集、連通性檢查、提名；TURN 是規格內的 fallback | DTLS 1.2（ECDHE，前向保密） | Google WebRTC，與 Safari 同源 | 協定堆疊厚，但每一層都是 IETF 標準，兩端都有成熟實作 |
| WireGuard + 自製打洞 | WireGuard 本身不打洞，需自行實作端點發現與打洞 | Noise IK，極精簡 | 需 NetworkExtension（VPN 權限、付費開發者帳號） | 端點發現與打洞需自行設計協定；iOS 側成本高 |
| Tailscale / Headscale | DISCO + DERP，成熟 | WireGuard | 官方 App | 需要整機 VPN 與第三方帳號（或自架 Headscale）；作用於整台手機的網路，而非 App 內的連線 |
| libp2p | 有 hole punching（DCUtR）與 relay | Noise / TLS | 沒有成熟的 Swift 實作 | 生態以 Go/Rust 為主 |
| QUIC 直連 | 本身沒有標準的打洞流程 | TLS 1.3 | Network.framework 支援 | 還是要自己設計打洞與中繼 |

**選 WebRTC 的理由**：它是唯一一個「NAT 穿透、中繼 fallback、加密、可靠訊息通道」全部標準化、而且 iOS 與 Python 兩端都有現成實作的方案。整個連線過程不需要自訂通訊協定或加密演算法。

**代價**：
- 建立連線需要多次往返（信令、STUN、TURN allocation、ICE 檢查、DTLS 握手、SCTP 建立），比 WireGuard 慢。
- 除錯門檻高，所以本專案在 App 中直接顯示選中的 candidate pair 與 stats。

### 2.1 協定堆疊

```
 JSON-RPC 2.0 訊息            ← 應用層（本專案）
 SCTP（可靠、有序、訊息邊界）  ← DataChannel，RFC 8831/8832
 DTLS 1.2（加密、認證）        ← 憑證指紋寫在 SDP 中，RFC 8842
 ICE 選出的 UDP 路徑           ← host / srflx / prflx / relay
 UDP / IP
```

為什麼 DataChannel 用 SCTP over DTLS over UDP，而不是 TCP？UDP 才能打洞（TCP 打洞在多數 NAT 上不可靠）；在 UDP 之上需要可靠傳輸，所以疊 SCTP；SCTP 支援多個獨立的 stream，一個 stream 遺失封包不會卡住其他 stream（減少 head-of-line blocking）。

### 2.2 和 Tailscale 的對照

| 角色 | Tailscale | 本專案 |
|---|---|---|
| 控制平面 | coordination server | 後端的 `/ws/signal`，經 FRP 暴露 |
| 端點發現 | STUN + DISCO | ICE + STUN |
| 中繼 | DERP（HTTPS/TCP 443） | TURN（UDP/TCP 3478） |
| 加密 | WireGuard | DTLS |
| 金鑰信任 | 由控制伺服器分發（Tailnet Lock 可加強） | QR Code 帶外釘選伺服器公鑰，信令內容全部簽章 |
| 起始策略 | 先走 DERP，打洞成功後升級成直連 | 等 ICE 檢查完成才開始傳（WebRTC 規格行為） |

**差異帶來的取捨**：DERP 跑在 443/TCP 上，幾乎穿得過所有防火牆；TURN 用 3478，在「只放行 443」的網路會失敗。改善方式是 TURN over TLS on 443；若 VPS 的 443 已被其他服務占用，可用 SNI 分流共用（未來工作）。

---

## 3. WebRTC 實作

### 3.1 伺服器端

| 方案 | 語言 | 評估 |
|---|---|---|
| **aiortc（選用）** | 純 Python（asyncio） | 和 FastAPI、httpx 共用同一個事件迴圈；可直接 import 後端程式碼；有完整的 ICE/DTLS/SCTP |
| libdatachannel | C++（有 Python binding） | 效能好、輕量；binding 成熟度較低 |
| Pion | Go | 最成熟的非瀏覽器實作之一；但後端得拆成兩種語言 |
| Google libwebrtc | C++ | 最完整；編譯極重，伺服器端不實際 |

**代價（都在設計中處理了）**：
- aiortc **不支援 ICE restart**，所以重連一律重建 PeerConnection（多一次信令往返，約 1–2 秒）。
- aiortc **不支援 trickle ICE**（`setLocalDescription` 會等收集完成），所以採用 vanilla ICE。伺服器端收集約 0.1 秒。手機端不等收集完成：iOS 在行動網路上常有介面或 IPv6 路徑遲遲不回 STUN，收集要等數秒逾時才結束；因此取得第一個 TURN relay candidate 後再等 0.2 秒就送出 offer（relay 在任何 NAT 後都可用），TURN 不通時最多等 4 秒。
- 吞吐量約數 MB/s（純 Python 的 SCTP）。文字對話與文件上傳綽綽有餘，不適合傳影片。
- aiortc 只使用第一組 STUN 和第一組 TURN 設定。

### 3.2 iOS 端

選 **Google WebRTC（stasel/WebRTC 預編譯 SPM 套件）**：這是 Chrome 與 Safari 背後的實作，iOS 上沒有更成熟的選擇。代價是 App 多了約 12 MB 的 framework。

---

## 4. TURN 伺服器

| 方案 | 評估 |
|---|---|
| **coturn（選用）** | 事實上的標準實作，功能完整（TURN REST API、配額、peer IP 黑名單），各大平台都在用 |
| eturnal | Erlang，設定較簡潔；社群較小 |
| Pion TURN | Go 函式庫，要自己寫伺服器 |
| 託管 TURN（Cloudflare、Twilio） | 免維護；但資料面依賴第三方，且要付費 |

**TURN 帳密為什麼用 HMAC 短期憑證（TURN REST API）**：
- 長期帳密要寫死在 App 裡，App 被逆向就外洩；短期憑證每次連線由後端簽發，10 分鐘後失效。
- coturn 不需要使用者資料庫，只需要和後端共用一個密鑰：`credential = Base64(HMAC-SHA1(secret, "到期時間:使用者"))`。
- 只有通過裝置簽章驗證的裝置才拿得到帳密，所以 TURN 不會變成公開的免費中繼。

---

## 5. TLS 終結與憑證

| 方案 | 評估 |
|---|---|
| **Caddy（選用）** | 設定極短、預設安全、WebSocket 不需額外設定；本專案只需要 15 行 |
| nginx | 最普及；WebSocket 需手動設定 Upgrade 標頭；憑證要另外處理 |
| Traefik | 適合大量動態容器，對單一路由過重 |

| 憑證取得方式 | VPS 的 80/443 已被其他服務占用時 |
|---|---|
| Let's Encrypt HTTP-01 | ✗ 需要 80 port |
| Let's Encrypt TLS-ALPN-01 | ✗ 需要 443 port |
| Let's Encrypt DNS-01 | △ 可行，但要自建含 DNS 外掛的 Caddy，並在 VPS 存放 Cloudflare API token |
| **Cloudflare Origin CA（選用）** | ✓ 只用於 Cloudflare ↔ 來源伺服器，效期 15 年，不需要任何自動化 |

**TLS 終結在 Cloudflare 與 VPS 的影響**：TLS 只保護傳輸途中，Cloudflare 與 VPS 都能看到信令明文。本專案的信任模型本來就不信任 VPS（以及 Cloudflare）。真正的保護有兩層：(1) 業務資料完全不走這條路，而是走 DTLS 端對端加密的 DataChannel；(2) 會經過這條路的信令，內容（含 DTLS 指紋）都用 QR Code 釘選的金鑰簽章，中間人可以看到但改不了。

---

## 6. 身分、配對與信令安全

### 6.1 裝置身分

| 方案 | 評估 |
|---|---|
| **Secure Enclave P-256 金鑰 + ECDSA 簽章（選用）** | 私鑰在硬體內產生、無法匯出；手機被拷貝備份也帶不走身分 |
| Bearer token（存 Keychain） | 簡單；但 token 本身就是祕密，一旦外洩就能冒用 |
| mTLS 用戶端憑證 | 標準；但 TLS 在 VPS 就被終結了，憑證驗證到不了後端 |
| Ed25519 軟體金鑰 | 演算法更現代；但 Secure Enclave 不支援 Ed25519 |
| Passkey（WebAuthn） | 更好的使用者體驗；需要 Associated Domains 與網頁伺服器設定，對本專案過重 |

### 6.2 配對方式

| 方案 | 評估 |
|---|---|
| **QR Code（帶外通道）+ 指紋確認（選用）** | 一次傳遞 URL、一次性 token、伺服器公鑰；螢幕到相機的通道難以遠端竄改 |
| 輸入 PIN | 熵太低，無法傳遞公鑰，需要額外的 PAKE 協定（例如 SPAKE2） |
| 帳號密碼 | 引入密碼管理問題，而且還是需要另外解決伺服器身分驗證 |

### 6.3 信令簽章（防止中間人換掉 DTLS 指紋）

- 威脅：信令經過 Cloudflare、Caddy、frps，任何一個被入侵，都可以把 SDP 中的 `a=fingerprint` 換成自己的，對兩端各做一次 DTLS，形成 MITM。
- 對策：伺服器每次給新的 nonce。裝置簽 `nonce‖"offer"‖SDP`，伺服器簽 `nonce‖"answer"‖SHA-256(offer)‖SDP`，雙方用釘選的公鑰驗章。
- 概念對應：RFC 8827（WebRTC Security Architecture）的 identity assertion，把 DTLS 指紋綁定到一個身分上。本專案用預先釘選的金鑰取代 identity provider，只使用 ECDSA 這個標準原語，沒有自訂密碼學。
- 每種簽章都有不同的 context 字串（`LB-AUTH-v1`、`LB-SDP-v1`…），避免一種用途的簽章被拿去另一種用途重放。

---

## 7. 信令與應用層協定

| 層 | 選擇 | 替代方案與放棄原因 |
|---|---|---|
| 信令傳輸 | **WebSocket** | HTTP 輪詢：多次往返、延遲高；SSE：單向，客戶端送 offer 還要另一個請求 |
| ICE 候選交換 | **Vanilla ICE**（取得 relay 後 0.2 秒即送） | Trickle ICE：aiortc 無法 trickle 自己的候選，只有手機端能 trickle，會多出候選訊息與簽章；取得 relay 即送出已拿到大部分好處 |
| 應用層 | **JSON-RPC 2.0** | gRPC：需要 HTTP/2，無法直接跑在 DataChannel 上；REST over DataChannel：要自己實作 HTTP 語意；自訂二進位格式：需另行定義並文件化，且不利於除錯 |
| 串流 | JSON-RPC 通知（沒有 id 的訊息） | 規格內建，不需另外設計 |
| 檔案上傳 | 48 KB 分塊 + base64 + 整檔 SHA-256 | 二進位訊息可以省下 33% 的體積，但要在同一通道上另外定義格式；文件通常只有數 MB，簡單優先 |

**為什麼信令完成後就關閉 WebSocket**：讓「直連後 VPS 上沒有任何屬於這條連線的流量」可以被驗證（直連時在 VPS 上以 tcpdump 觀察，不會看到這條連線的封包）。代價是每次重連都要重新開 WebSocket，大約多 100–300 ms。

---

## 8. 後端技術

| 需求 | 選擇 | 替代方案 |
|---|---|---|
| Web 框架 | **FastAPI**：原生 asyncio，WebSocket 內建；與 aiortc、httpx 串流共用事件迴圈 | Flask（同步，WebSocket 要外掛）、aiohttp（可行，但 FastAPI 的請求驗證更省事） |
| 資料庫 | **SQLite（WAL 模式）**：單人單程序，零維運，一個檔案就能備份；WAL 讓 CLI 和伺服器同時存取 | PostgreSQL：多使用者、高並發寫入時才需要，這裡是過度設計 |
| LLM 串接 | **httpx 直接呼叫 OpenAI 相容 API** | OpenAI SDK、LangChain：多一層抽象，卻只用到兩個 endpoint |
| 部署 | **Docker Compose，`network_mode: host`** | bridge 網路：ICE 只看得到容器內的 172.x 位址，區網直連會失效 |

---

## 9. RAG

### 9.1 Embedding 模型

| 模型 | 維度 | 語言 | CPU 實測（16 執行緒） |
|---|---|---|---|
| **BAAI/bge-m3（選用）** | 1024 | 多語言（中英混合佳），最長 8192 tokens | 約 4 段/秒（每段 800 字），查詢約 95 ms |
| BAAI/bge-small-zh-v1.5 | 512 | 中文為主 | 快數倍；英文與混合文本較弱 |
| multilingual-e5-large | 1024 | 多語言 | 和 bge-m3 同等級 |
| OpenAI text-embedding-3 | 1536+ | 多語言 | 需將私有文件送往外部 API，不符合本地部署的目標 |

**為什麼跑在 CPU**：部署主機的 GPU 由推理服務使用（實測 22 GB 顯存已用掉 21.4 GB）。BGE-M3 在 GPU 上約需 1.2 GB，可能擠壞推理服務。CPU 對個人規模的文件庫已經夠快。若要換模型，改 `.env` 的 `LB_EMBED_MODEL`，再以 `python -m app.cli reindex` 用資料庫中的段落重建索引，不必重新上傳文件。索引旁的 `faiss.index.json` 記錄建立索引時的模型；與目前設定不符時，後端啟動會警告，`server.info` 也會回報 `index_stale`。

### 9.2 相似度門檻的實測依據

用 BGE-M3 對一份設備借用與網路設定規範（測試文件，單一段落）計算 cosine 相似度：

| 問題（摘要） | 相似度 |
|---|---|
| 某設備的借用時段（相關） | 0.714 |
| 某設備的借用期限（相關） | 0.664 |
| 文件中無線網路的 SSID 與認證方式（相關） | 0.625 |
| 你好（無關） | 0.416 |
| Python 的 GIL 是什麼（無關） | 0.381 |
| 今天天氣如何？（無關） | 0.363 |
| 幫我寫一首關於貓的詩（無關） | 0.286 |

相關問題都在 0.6 以上，無關問題都在 0.42 以下，所以門檻設為 **0.5**。原本的 0.35 會把無關的段落塞進 prompt（實測讓 prompt 從 67 tokens 膨脹到 282 tokens）。

### 9.3 向量索引

| 方案 | 評估 |
|---|---|
| **FAISS `IndexFlatIP` + `IndexIDMap2`（選用）** | 精確搜尋；向量正規化後內積等於 cosine；IDMap 讓每個向量帶 SQLite 的 `chunks.id`，可以依文件刪除 |
| FAISS IVF / HNSW | 近似搜尋；百萬級以上才有優勢，還要訓練或調參 |
| Chroma | 包裝較多（自帶持久化與 metadata），但多了一層抽象與依賴 |
| Qdrant / Milvus | 獨立服務，對單人系統是過度設計 |
| pgvector | 需要 PostgreSQL |
| sqlite-vec | 和 SQLite 整合最自然；但比 FAISS 新，生態較小 |

**Flat 為什麼夠用**：暴力搜尋的成本約為 N × d 次乘加。10 萬段 × 1024 維 ≈ 1 億次運算，CPU 上是毫秒級。

### 9.4 切段策略

800 字元、重疊 150 字元，盡量在段落、句號處斷開。用字元而非 token 計算，不需要依賴 tokenizer。重疊是為了避免答案剛好被切在兩段的邊界。PDF 逐頁處理，保留頁碼供引用。

---

## 10. iOS 工程

| 決策 | 理由 |
|---|---|
| SwiftUI + Observation（`@Observable`，iOS 17） | 宣告式 UI；連線狀態一變，畫面自動更新 |
| VisionKit `DataScannerViewController` | 系統內建的 QR 掃描，不需第三方套件 |
| Keychain `AfterFirstUnlockThisDeviceOnly` | 不同步到 iCloud、不隨備份轉移；Secure Enclave 的 handle 在別台裝置上本來就無效 |
| `NWPathMonitor` 偵測網路切換 | 換網路時，舊的 candidate pair 已經失效；等 ICE consent 逾時要 30 秒，主動重連只需要幾秒 |
| 指數退避 + 抖動（1, 2, 4 … 30 秒，±20%） | 避免伺服器重啟時所有客戶端同時湧入（thundering herd） |
| XcodeGen + GitHub Actions | 沒有 Mac 也能編譯；專案設定以 YAML 審閱 |
