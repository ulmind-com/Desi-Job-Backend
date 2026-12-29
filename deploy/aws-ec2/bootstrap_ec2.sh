#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

# Add 2 GB swap so pip installs and peak spikes remain safe on small EC2 instances (t3.micro / t3.small)
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

APP_USER="${1:-ubuntu}"
if ! id "$APP_USER" >/dev/null 2>&1; then
  APP_USER="ec2-user"
fi

if command -v apt-get >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    lsb-release \
    build-essential \
    libpq-dev \
    python3 \
    python3-venv \
    python3-pip \
    debian-keyring \
    debian-archive-keyring \
    apt-transport-https

  if ! command -v caddy >/dev/null 2>&1; then
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -y
    apt-get install -y caddy
  fi
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y gcc python3 python3-pip python3-devel postgresql-devel curl tar gzip
  if ! command -v caddy >/dev/null 2>&1; then
    CADDY_ARCH="$(uname -m)"
    if [ "$CADDY_ARCH" = "aarch64" ]; then
      CADDY_URL="https://caddyserver.com/api/download?os=linux&arch=arm64"
    else
      CADDY_URL="https://caddyserver.com/api/download?os=linux&arch=amd64"
    fi
    curl -fsSL "$CADDY_URL" -o /usr/local/bin/caddy
    chmod +x /usr/local/bin/caddy
    id caddy >/dev/null 2>&1 || useradd --system --home /var/lib/caddy --create-home --shell /sbin/nologin caddy
    mkdir -p /etc/caddy /etc/ssl/caddy
    cat >/etc/systemd/system/caddy.service <<'EOF'
[Unit]
Description=Caddy Reverse Proxy
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
User=root
ExecStart=/usr/local/bin/caddy run --environ --config /etc/caddy/Caddyfile
ExecReload=/usr/local/bin/caddy reload --config /etc/caddy/Caddyfile --force
TimeoutStopSec=5s
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
  fi
fi

mkdir -p /opt/desi-jobs-backend/uploads/photos /opt/desi-jobs-backend/uploads/resumes
chown -R "${APP_USER}:${APP_USER}" /opt/desi-jobs-backend
