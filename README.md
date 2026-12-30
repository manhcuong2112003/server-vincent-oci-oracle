# Bot Săn VPS Oracle Cloud Always Free (24/7 trên Cloud — 0đ)

Hệ thống tự động săn VPS miễn phí trọn đời (**Always Free**) trên Oracle Cloud mà **không cần bật máy tính**, điều khiển realtime qua **Menu Telegram**:

* **GitHub Actions** (`github_runner.py`): Gọi thẳng `LaunchInstance` (~1 giây/lần), xoay vòng Fault Domain, tự lùi cấp số nhân khi dính `429`.
* **Cloudflare Worker + KV** (`cloudflare_worker/worker.js`): Menu Telegram phản hồi tức thì (< 0.5 giây), xem **`📊 Thống kê`** realtime và **Cron Trigger mỗi 15 phút** nối đuôi GitHub Actions liên tục 24/7 (không bị delay lịch của GitHub).
* **Tự động bảo mật sau khi trúng (`cloud-init`):** Tắt mật khẩu SSH (chỉ vào bằng SSH key, cấm `root`), bật tường lửa **UFW** (chỉ mở cổng `22`), cài **Fail2ban** và **unattended-upgrades** tự vá bảo mật hàng ngày.

## Kiến trúc & Thành phần hệ thống

```mermaid
flowchart LR
    User["Người dùng (Telegram)"] --> CF["Cloudflare Worker + KV (Menu & Cron 15 phút)"]
    CF --> GHA["GitHub Actions (github_runner.py)"]
    GHA --> OCI["Oracle Cloud API (LaunchInstance)"]
    OCI --> VPS["Ubuntu 24.04 VPS (cloud-init, SSH Key, UFW, Fail2ban)"]
```

## Cấu hình VPS săn được (Always Free — 0 USD/tháng)

Chọn trực tiếp trên Menu Telegram:
* **`🦾 ARM 2C/12G`:** `VM.Standard.A1.Flex` — 2 OCPU · 12 GB RAM · 100 GB SSD · Ubuntu 24.04 LTS (ARM64)
* **`⚡ AMD 1C/1G`:** `VM.Standard.E2.1.Micro` — 1/8 OCPU · 1 GB RAM · 50 GB SSD · Ubuntu 24.04 LTS (x86_64)
* **`🎯 Cả 2`:** Luân phiên săn cả ARM và AMD (tổng 150 GB ≤ 200 GB Always Free).

---

## Hướng dẫn cài đặt cho người mới (4 bước, ~10 phút)

### Bước 1: Chuẩn bị Oracle Cloud & Fork Repo
1. **Fork** repo này về tài khoản GitHub của bạn (nên giữ **Public** để được miễn phí không giới hạn phút GitHub Actions).
2. Đảm bảo tài khoản Oracle Cloud đã có sẵn **1 VCN + 1 Public Subnet** (nếu chưa có: vào *Networking → Virtual Cloud Networks → Start VCN Wizard → Create VCN with Internet Connectivity*).
3. Lấy **Oracle API Key**:
   * Mở Avatar góc phải trên OCI Console → **My Profile** → **API keys** → **Add API key** → **Generate API key pair**.
   * Tải file `.pem` (Private API Key) về máy, bấm **Add** và copy các giá trị `user`, `tenancy`, `fingerprint`, `region`.
4. Tạo 1 cặp **SSH Key** (để đăng nhập VPS sau khi săn trúng):
   ```bash
   ssh-keygen -t ed25519 -f oci_vps_key
   ```
   *(Giữ kỹ file `oci_vps_key`, dùng nội dung file `oci_vps_key.pub` cho bước 3).*

### Bước 2: Tạo Bot Telegram & lấy Chat ID
1. Mở Telegram, tìm **`@BotFather`** → gõ `/newbot` → đặt tên → copy **Bot Token** (`TELEGRAM_BOT_TOKEN`).
2. Nhắn `/start` vào con bot vừa tạo.
3. Lấy **Chat ID** (`TELEGRAM_CHAT_ID`) bằng cách tìm **`@userinfobot`** trên Telegram (là một dãy số, ví dụ `5374252044`).

### Bước 3: Thêm GitHub Secrets
Vào repo đã fork của bạn → **Settings → Secrets and variables → Actions → New repository secret**, thêm các secret sau:

| Secret | Giá trị |
| :--- | :--- |
| `OCI_USER_OCID` | Giá trị `user=` từ Oracle API Key |
| `OCI_TENANCY_OCID` | Giá trị `tenancy=` từ Oracle API Key |
| `OCI_FINGERPRINT` | Giá trị `fingerprint=` từ Oracle API Key |
| `OCI_PRIVATE_KEY` | Toàn bộ nội dung file `.pem` (gồm dòng `BEGIN` và `END`) |
| `OCI_REGION` | Home Region của bạn (VD: `ap-singapore-1`, `ap-tokyo-1`, `ap-osaka-1`, `us-ashburn-1`) |
| `SSH_PUBLIC_KEY` | Toàn bộ nội dung file `oci_vps_key.pub` của bạn *(bắt buộc thay để không dùng nhầm key của người khác!)* |
| `TELEGRAM_BOT_TOKEN` | Token lấy từ `@BotFather` |
| `TELEGRAM_CHAT_ID` | Số Chat ID Telegram của bạn |
| `WORKER_SETTINGS_URL` | Link Cloudflare Worker của bạn ở Bước 4 (VD: `https://oracle-tele.<ten>.workers.dev`) |

### Bước 4: Deploy Cloudflare Worker (Menu Telegram tức thì + Cron 24/7)
1. Tạo **Fine-grained GitHub Token** tại [github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new):
   * **Repository access:** `Only select repositories` → chọn đúng repo vừa fork.
   * **Repository permissions:** `Actions` → **`Read and write`** (tất cả quyền khác giữ *No access*).
   * Bấm **Generate token** và copy chuỗi `github_pat_...`.
2. Đăng nhập [dash.cloudflare.com](https://dash.cloudflare.com/) (miễn phí, không cần thẻ):
   * **Storage & Databases → KV → Create a namespace** → đặt tên `oracle-a1-settings`.
   * **Compute (Workers) → Create Worker** → đặt tên tùy ý → bấm **Deploy** → **Edit code** → dán toàn bộ nội dung file `cloudflare_worker/worker.js` → **Deploy**.
3. Trong trang Worker vừa tạo → tab **Settings**:
   * **Bindings → Add → KV Namespace:** Variable name = `SETTINGS_KV`, chọn `oracle-a1-settings`.
   * **Variables and Secrets → Add:**
     * `TELEGRAM_BOT_TOKEN` *(Secret)*: Token bot của bạn
     * `GH_PAT` *(Secret)*: Token `github_pat_...` vừa tạo
     * `TELEGRAM_CHAT_ID`: Số Chat ID của bạn
     * `GH_OWNER`: Username GitHub của bạn
     * `GH_REPO`: Tên repo của bạn (mặc định `server-vincent-oci-oracle`)
   * **Trigger Events → Cron Triggers → Add:** nhập `*/15 * * * *` (mỗi 15 phút kiểm tra và nối đuôi phiên săn 45 phút).
4. **Kích hoạt Webhook (mở 1 lần duy nhất trên trình duyệt):**
   ```text
   https://<LINK_WORKER_CỦA_BẠN>/setup-webhook?token=<TELEGRAM_BOT_TOKEN>
   ```
   Telegram sẽ lập tức gửi bảng **Menu Điều Khiển** — từ giờ bạn chỉ cần bấm nút ngay trên Telegram!

---

## Các nút trên Menu Telegram

* **Mục tiêu:** `🦾 ARM 2C/12G` | `⚡ AMD 1C/1G` | `🎯 Cả 2`
* **Khung giờ (GMT+7):** `🌃 22h–6h` | `☀️ 6h–16h` | `🌆 16h–22h` | `🔥 Chạy 24h` | `⏸️ Tạm dừng`
* **Nhịp săn:** `⚡ 2p` | `🐢 5p` *(khuyên dùng)* | `🕒 10p` | `🕧 30p`
* **Chống 429:** `🛡️ 429 nghỉ 3p` | `5p` | `10p` (tự lùi cấp số nhân `1x → 2x → 4x`, dừng phiên nếu dính 3 lần 429 liên tiếp)
* **Tiện ích:** `📊 Thống kê` *(tính từ mốc đổi cấu hình gần nhất)* | `🚀 Săn ngay` | `🔔 Báo phiên: BẬT/TẮT`

> **Lưu ý bảo mật:** Tuyệt đối không commit file `.pem`, `TELEGRAM_BOT_TOKEN` hay `GH_PAT` vào code — chỉ lưu trong **GitHub Secrets** và **Cloudflare Worker Secrets**.
