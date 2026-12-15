# 部署

本專案由兩個部署單元組成：

| 單元 | 位置 | 內容 |
|---|---|---|
| `vps/` | 有公網 IP 的 VPS | frps（隧道伺服端）、Caddy（信令 TLS）、coturn（STUN/TURN） |
| `server/` | NAT 後方的主機 | 後端、frpc（隧道客戶端） |

iOS App 由 GitHub Actions 編譯成未簽章 IPA，簽章與安裝由使用者自行處理。

以下以 `lb.example.com` 代表信令網域，`<VPS_EIP>` 代表 VPS 公網 IP，`<VPS_PRIVATE_IP>` 代表 VPS 網卡上的內網 IP。

## 需求

- VPS：Linux + Docker Engine 與 Compose plugin。對外開放 TCP 7000、TCP 8443、UDP/TCP 3478、UDP 49160–49200。
- 主機：Linux + Docker Engine 與 Compose plugin，可連到一個 OpenAI 相容的推理 API（預設 `http://127.0.0.1:8080/v1`）。約 3 GB 磁碟空間放 image，另約 2.3 GB 放 BGE-M3 模型。
- DNS 由 Cloudflare 管理，信令網域設為 Proxied。

## 1. 共用密鑰

先產生兩把密鑰，VPS 與主機兩邊都會用到：

```bash
openssl rand -base64 32   # FRP_AUTH_TOKEN：frpc 與 frps 的共用 token
openssl rand -hex 32      # TURN_SECRET：coturn 與後端的共用密鑰（TURN REST API）
```

## 2. VPS

### 2.1 DNS 與憑證

1. Cloudflare 新增 `A lb → <VPS_EIP>`，Proxy status 設為 **Proxied**。
2. SSL/TLS 模式設為 **Full (strict)**。
3. SSL/TLS → Origin Server 建立 Origin CA 憑證，hostname 填 `lb.example.com`。

### 2.2 設定檔

```bash
git clone https://github.com/hoho087/ciallo.git /opt/ciallo
cd /opt/ciallo/vps

cp .env.example .env && chmod 600 .env
# 填入 LB_DOMAIN、FRP_AUTH_TOKEN、FRP_DASHBOARD_PASSWORD

mkdir -p caddy/certs
# 將 Origin CA 憑證與私鑰存為 caddy/certs/origin.pem、caddy/certs/origin.key
chmod 600 caddy/certs/origin.key

cp coturn/turnserver.conf.example coturn/turnserver.conf
# 替換 <VPS_PRIVATE_IP>、<VPS_EIP>、<TURN_SECRET>、<LB_DOMAIN>
chmod 600 coturn/turnserver.conf
chown 65534:65534 coturn/turnserver.conf   # coturn 容器以 nobody 執行
```

### 2.3 防火牆

雲端供應商的安全組（或同等功能）需放行：

| 協定 | Port | 用途 |
|---|---|---|
| TCP | 7000 | frps |
| TCP | 8443 | Caddy（信令） |
| UDP、TCP | 3478 | STUN/TURN |
| UDP | 49160–49200 | TURN relay |

若主機上的 nftables 由其他服務管理、input chain 是 `policy drop`，就使用 `vps/firewall/` 的範本，把放行規則附加到該 chain，並在該服務重新載入防火牆時自動重新套用：

```bash
cd /opt/ciallo/vps/firewall
FW_TABLE=<既有的 inet 表名>
FW_UNIT=<載入該表的 systemd unit，不含 .service>
sed "s/FW_TABLE_PLACEHOLDER/$FW_TABLE/g" localbridge.nft.example > localbridge.nft
sed -e "s/FW_TABLE_PLACEHOLDER/$FW_TABLE/g" -e "s/FW_UNIT_PLACEHOLDER/$FW_UNIT/g" \
    localbridge-firewall.service.example > localbridge-firewall.service
nft -c -f localbridge.nft
cp localbridge-firewall.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now localbridge-firewall.service
```

### 2.4 啟動與驗證

```bash
cd /opt/ciallo/vps
docker compose config --quiet && docker compose up -d
docker compose logs coturn | grep -i 'config file'    # 應無輸出
```

| 檢查 | 預期 |
|---|---|
| `curl https://lb.example.com:8443/healthz` | 主機尚未連上時回 502，連上後回 `{"ok":true,...}` |
| `curl https://lb.example.com:8443/other` | 404（只放行 `/healthz`、`/api/pair`、`/ws/signal`） |
| 以 TURN REST 帳密向 `<VPS_EIP>:3478` 申請 allocation | relay candidate 為 `<VPS_EIP>:49160–49200`；錯誤或過期的帳密會被拒絕 |

frps 儀表板只綁定 `127.0.0.1:7500`，需透過 `ssh -L 7500:127.0.0.1:7500` 存取。

## 3. 主機

```bash
git clone https://github.com/hoho087/ciallo.git ~/ciallo
cd ~/ciallo/server
mkdir -p data
cp .env.example .env && chmod 600 .env
```

`.env` 的主要欄位：

| 變數 | 值 |
|---|---|
| `FRP_SERVER_ADDR` | `<VPS_EIP>` |
| `FRP_AUTH_TOKEN` | 與 VPS 相同 |
| `LB_PUBLIC_URL` | `https://lb.example.com:8443` |
| `LB_LLM_BASE_URL`、`LB_LLM_API_KEY` | 推理 API 的位址與金鑰 |
| `LB_TURN_HOST` | `<VPS_EIP>` |
| `LB_TURN_SECRET` | 與 coturn 的 `static-auth-secret` 相同 |

其餘欄位的說明見 `server/.env.example`。若主機到 pypi.org 的連線很慢，可設定 `PIP_INDEX_URL` 為 PyPI 鏡像站（只影響 image 建置）。

```bash
docker compose build
docker compose run --rm backend python -c "from sentence_transformers import SentenceTransformer as S; S('BAAI/bge-m3')"
docker compose up -d
docker compose ps          # backend 應為 healthy；frpc 會等 backend healthy 後才啟動
```

### 冒煙測試

`tools/lbclient.py` 是以 Python 實作、與 App 相同協定的參考客戶端：

```bash
docker compose exec backend python -m app.cli pair --name smoke --show-uri
export LBC="docker compose exec -e LBCLIENT_STATE=/data/smoke.json backend python tools/lbclient.py"
$LBC pair 'localbridge://pair?...'
$LBC info              # 直連
$LBC --relay info      # 強制 TURN，驗證 coturn 端到端
docker compose exec backend python -m app.cli revoke <device-id>
```

## 4. iOS App

推送到 `main` 後，GitHub Actions 會產出 artifact `LocalBridge-unsigned-ipa`：

```bash
gh run download -R hoho087/ciallo -n LocalBridge-unsigned-ipa
```

簽章安裝後，在主機上執行 `docker compose exec backend python -m app.cli pair`，再用 App 掃描終端機上的 QR Code。配對時 App 顯示的伺服器指紋，應與 CLI 印出的指紋一致。

App 需要相機權限（掃描 QR）與區域網路權限（區網直連）。

## 5. 維運

| 工作 | 指令（`server/`） |
|---|---|
| 檢視裝置 | `docker compose exec backend python -m app.cli devices` |
| 撤銷裝置 | `docker compose exec backend python -m app.cli revoke <id>` |
| 重建向量索引（更換 `LB_EMBED_MODEL` 後） | `docker compose stop backend && docker compose run --rm backend python -m app.cli reindex && docker compose up -d backend` |
| 更新 | `git pull && docker compose up -d --build` |
| 備份 | 複製 `server/data/` |

`server/data/server_key.pem` 是伺服器身分私鑰。遺失後，所有裝置都必須重新配對。
