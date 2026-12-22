#!/usr/bin/env bash
# Cài Văn Mạch lên VPS Ubuntu (ARM hoặc x86). Chạy bằng user thường, có sudo:
#   bash setup_vps.sh <app_dir> <tunnel_hostname>
# Ví dụ: bash setup_vps.sh /home/ubuntu/app read.example.com
# Chưa mở port công khai: app chỉ nghe 127.0.0.1, truy cập qua Cloudflare Tunnel.
set -euo pipefail

APP_DIR="${1:-$HOME/app}"
HOSTNAME_PUBLIC="${2:-}"
RUN_USER="$(id -un)"

echo "==> Cài gói hệ thống"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git curl

echo "==> Tạo venv và cài thư viện"
cd "$APP_DIR"
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

echo "==> Tạo thư mục dữ liệu nếu chưa có"
mkdir -p "$APP_DIR/data"

echo "==> Tạo service systemd"
sudo tee /etc/systemd/system/vanmach.service >/dev/null <<EOF
[Unit]
Description=Van Mach doc truyen
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
Environment=NOVEL_HOST=127.0.0.1
Environment=NOVEL_PORT=8765
ExecStart=$APP_DIR/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now vanmach
sleep 2
systemctl --no-pager status vanmach | head -5

if [ -n "$HOSTNAME_PUBLIC" ]; then
  echo "==> Cài cloudflared"
  ARCH="$(dpkg --print-architecture)"
  curl -fsSL -o /tmp/cloudflared.deb \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}.deb"
  sudo dpkg -i /tmp/cloudflared.deb
  echo
  echo "Bước tiếp theo (làm một lần, cần đăng nhập Cloudflare trong trình duyệt):"
  echo "  cloudflared tunnel login"
  echo "  cloudflared tunnel create vanmach"
  echo "  cloudflared tunnel route dns vanmach $HOSTNAME_PUBLIC"
  echo "  Tạo /etc/cloudflared/config.yml với nội dung:"
  echo "    tunnel: vanmach"
  echo "    credentials-file: /home/$RUN_USER/.cloudflared/<ID>.json"
  echo "    ingress:"
  echo "      - hostname: $HOSTNAME_PUBLIC"
  echo "        service: http://127.0.0.1:8765"
  echo "      - service: http_status:404"
  echo "  sudo cloudflared service install && sudo systemctl enable --now cloudflared"
  echo
  echo "Sau đó vào Cloudflare Zero Trust → Access → Applications, tạo app chặn theo email để chỉ bạn vào được."
fi

echo "==> Xong. Kiểm tra local: curl -I http://127.0.0.1:8765/read"
