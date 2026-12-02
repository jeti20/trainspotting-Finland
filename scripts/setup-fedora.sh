#!/usr/bin/env bash
# Trainspotting on a fresh Fedora server: Docker, the stack, Caddy on port 80.
#
#   sudo bash setup-fedora.sh [PUBLIC_IP_OR_URL]    # default: the server's own IP
#
# Safe to run again: an existing clone is updated with git pull and an existing
# .env is kept, so the admin password does not change.

set -euo pipefail

REPO_URL="https://github.com/jeti20/trainspotting-Finland.git"
APP_DIR="/root/trainspotting-Finland"
# Default: the server's first IP address (on a typical VPS that is the public one).
PUBLIC="${1:-$(hostname -I | awk '{print $1}')}"
[ -n "$PUBLIC" ] || { echo "Could not detect the server IP - pass it: bash $0 <ip>"; exit 1; }
case "$PUBLIC" in http://*|https://*) ROOT_URL="$PUBLIC" ;; *) ROOT_URL="http://$PUBLIC" ;; esac

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m    OK: %s\033[0m\n' "$*"; }
fail() { printf '\033[1;31m    ERROR: %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "run as root (sudo bash $0)"

step "1/6 System packages"
dnf upgrade -y
dnf install -y git openssl curl policycoreutils-python-utils
ok "packages installed"

step "2/6 Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker
docker compose version >/dev/null || fail "docker compose is missing"
ok "$(docker compose version)"

step "3/6 Project"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO_URL" "$APP_DIR" || fail "git clone failed - is the GitHub repo public?"
fi
cd "$APP_DIR"
# SELinux: let containers read the config files mounted from this directory.
if command -v chcon >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null || echo Disabled)" != "Disabled" ]; then
  chcon -Rt container_file_t "$APP_DIR"
fi
ok "code in $APP_DIR"

step "4/6 Configuration (.env)"
if [ ! -f .env ]; then
  cp .env.example .env
  sed -i "s/^GF_SECURITY_ADMIN_PASSWORD=.*/GF_SECURITY_ADMIN_PASSWORD=$(openssl rand -hex 12)/" .env
  sed -i "s/^GF_RENDERER_TOKEN=.*/GF_RENDERER_TOKEN=$(openssl rand -hex 24)/" .env
  sed -i "s/^GF_ANONYMOUS_ROLE=.*/GF_ANONYMOUS_ROLE=Viewer/" .env
  ok "new .env created"
else
  ok ".env already exists - keeping it"
fi
sed -i "s|^GF_ROOT_URL=.*|GF_ROOT_URL=$ROOT_URL|" .env
chmod 600 .env
ADMIN_PASS="$(grep '^GF_SECURITY_ADMIN_PASSWORD=' .env | cut -d= -f2-)"
[ -n "$ADMIN_PASS" ] || fail "empty GF_SECURITY_ADMIN_PASSWORD in .env"

step "5/6 Start the stack (first run downloads images, a few minutes)"
docker compose up -d --build
printf '    waiting for Grafana'
for _ in $(seq 1 60); do
  if curl -fs http://127.0.0.1:3000/api/health >/dev/null 2>&1; then echo; break; fi
  printf '.'; sleep 3
done
curl -fs http://127.0.0.1:3000/api/health >/dev/null 2>&1 \
  || { echo; docker compose ps; fail "Grafana does not respond - check: docker compose logs grafana"; }
docker compose ps
ok "stack running"

step "6/6 Caddy on port 80 + firewall"
dnf install -y caddy
cat > /etc/caddy/Caddyfile <<'EOF'
:80 {
    reverse_proxy 127.0.0.1:3000
}
EOF
command -v setsebool >/dev/null 2>&1 && setsebool -P httpd_can_network_connect 1 || true
systemctl enable caddy
systemctl restart caddy
if systemctl is-active --quiet firewalld; then
  firewall-cmd --permanent --add-service=http
  firewall-cmd --reload
fi
sleep 2
code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/)"
case "$code" in 200|301|302) ok "Caddy answers ($code)";; *) fail "Caddy returned $code - check: journalctl -u caddy";; esac

cat <<EOF

=====================================================================
  Done. Open:        $ROOT_URL
  Grafana login:     admin / $ADMIN_PASS
  (stored in $APP_DIR/.env)

  If the page does not open from your computer, open port 80/TCP
  in your hosting provider's firewall as well.

  Update later:      sudo bash $APP_DIR/scripts/setup-fedora.sh
=====================================================================
EOF
