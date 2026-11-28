# Deploy — chia sẻ TRÌNH ĐỌC online

Mục tiêu: cho người khác vào đọc bản dịch qua web. Không cần crawl/sửa-AI trên host
(những thứ đó cần Ollama/GPU + chạy ở máy local là đủ).

## Điểm mấu chốt cần nhớ
- App là **FastAPI + SQLite**. Trình đọc ở `/read`, trang công cụ ở `/`.
- Nội dung đọc nằm trong **`data/`** (file `data/novel_editor.sqlite3` + các `data/books/<id>/edited|raw_cn/*.txt`),
  **~400MB và KHÔNG có trong Git**. Bất kỳ host nào cũng phải có thư mục `data/` này thì mới đọc được.
- App **chưa có đăng nhập**: khi public, mọi endpoint (kể cả `/api/.../edit`, `/api/scan`) đều mở.
  → Nên đặt sau **Basic Auth** (Caddy/Nginx/Cloudflare Access) để kiểm soát, nhất là vì bản dịch là
  nội dung có bản quyền (dịch tiểu thuyết Trung) — không nên để index công khai thoải mái.

---

## Cách 1 — Cloudflare Tunnel (nhanh nhất, 0đ, giữ data ở máy local) ✅ khuyến nghị
App vốn đã chạy local với đủ dữ liệu, chỉ cần "chọc" ra ngoài:

```powershell
# 1. Chạy app như thường
python run_dev.py            # phục vụ ở http://localhost:8765

# 2. Cài cloudflared rồi tạo tunnel nhanh (URL https cấp tức thì)
winget install Cloudflare.cloudflared
cloudflared tunnel --url http://localhost:8765
# -> in ra 1 URL dạng https://<random>.trycloudflare.com  => gửi link .../read
```
- Ưu: không phải chuyển 400MB đi đâu, luôn mới, miễn phí.
- Nhược: máy phải bật; URL quick-tunnel đổi mỗi lần chạy.
- Muốn URL cố định + chặn truy cập: tạo **Named Tunnel** + bật **Cloudflare Access** (yêu cầu tài khoản
  Cloudflare + 1 domain). Access cho phép giới hạn theo email/PIN — rất hợp để chia sẻ riêng.

## Cách 2 — VPS luôn-bật (độc lập máy nhà)
Oracle Cloud Free Tier (always-free, RAM lớn) / Hetzner CX22 (~€4) / DigitalOcean $4–6.

```bash
# Trên VPS (Ubuntu)
sudo apt update && sudo apt install -y python3.12 python3.12-venv git caddy
git clone https://github.com/KhoaNHM/dichtienghoa-chapter-tool.git app && cd app
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt        # KHÔNG cần `playwright install` nếu chỉ đọc

# Đưa dữ liệu lên (chạy ở MÁY LOCAL, bản Windows dùng scp của Git Bash):
#   scp -r data user@<vps-ip>:~/app/data

# Chạy nền
NOVEL_HOST=127.0.0.1 NOVEL_PORT=8765 \
  nohup .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765 &
```
Caddy làm HTTPS + Basic Auth (`/etc/caddy/Caddyfile`):
```
doc.tenmien.com {
    basic_auth { ban $2a$... }   # tạo hash: caddy hash-password
    reverse_proxy 127.0.0.1:8765
}
```
Nâng cấp: viết `systemd` service để tự khởi động lại (mình làm giúp nếu cần).

## Cách 3 — Docker (bất kỳ host container nào: Fly.io / Railway / VPS)
Đã có sẵn `Dockerfile` + `.dockerignore` (ảnh KHÔNG bake data — mount volume):

```bash
docker build -t vanmach .
docker run -d -p 8765:8765 -v /duong/dan/data:/app/data vanmach
```
- Fly.io: `fly launch` → thêm `fly volume create data` → mount vào `/app/data`, rồi `scp`/`fly ssh` đẩy data lên.
- Railway/Render: thêm **persistent disk** mount `/app/data` (đĩa thường tính phí); hoặc xóa dòng `data/`
  trong `.dockerignore` để **bake data vào image** (ảnh ~400MB, nên để registry riêng tư).

---

## Biến môi trường hữu ích
| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `NOVEL_HOST` / `NOVEL_PORT` | `0.0.0.0` / `8765` | địa chỉ bind |
| `OPENAI_API_KEY`, `CLOUD_AI_BASE_URL`, `OPENAI_MODEL` | – | dùng nếu muốn sửa-AI bằng API cloud (DeepSeek/OpenAI) thay Ollama |
| `LOCAL_AI_BASE_URL` | `http://127.0.0.1:11434/v1` | Ollama local |

> Lưu ý bản quyền: bản dịch là tác phẩm phái sinh từ tiểu thuyết Trung có bản quyền.
> Khi chia sẻ công khai nên giới hạn truy cập (Basic Auth / Cloudflare Access) thay vì mở hoàn toàn.
