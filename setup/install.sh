#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_USER="${MILI_DOOR_USER:-mili-door}"
DOOR_INTERFACE="${MILI_DOOR_INTERFACE:-}"
DRY_RUN=false
SKIP_DEPS=false

usage() {
  printf 'Usage: sudo ./setup/install.sh [--dry-run] [--skip-deps] [--user USER] [--door-interface IFACE]\n'
}

while (($#)); do
  case "$1" in
    --dry-run) DRY_RUN=true ;;
    --skip-deps) SKIP_DEPS=true ;;
    --user)
      shift
      SERVICE_USER="${1:-}"
      [[ -n "$SERVICE_USER" ]] || { usage >&2; exit 2; }
      ;;
    --door-interface)
      shift
      DOOR_INTERFACE="${1:-}"
      [[ "$DOOR_INTERFACE" =~ ^[A-Za-z0-9_.:-]{1,32}$ ]] || { printf 'Invalid interface name.\n' >&2; exit 2; }
      ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

if [[ -z "$DOOR_INTERFACE" ]]; then
  printf 'Door interface is required. Use --door-interface IFACE after checking ip -br link.\n' >&2
  exit 2
fi
[[ "$DOOR_INTERFACE" =~ ^[A-Za-z0-9_.:-]{1,32}$ ]] || {
  printf 'Invalid interface name.\n' >&2
  exit 2
}

run() {
  if $DRY_RUN; then
    printf '+ '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

if ! $DRY_RUN && [[ $EUID -ne 0 ]]; then
  printf 'Run this installer with sudo.\n' >&2
  exit 1
fi
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  run useradd --system --user-group --no-create-home --home-dir /var/lib/mili-door-setup --shell /usr/sbin/nologin "$SERVICE_USER"
fi

if ! $SKIP_DEPS; then
  run apt-get update
  run apt-get install -y \
    arping iproute2 network-manager python3 python3-gi python3-paho-mqtt sudo \
    gir1.2-gst-rtsp-server-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good gstreamer1.0-plugins-bad
fi

if ! command -v ip >/dev/null 2>&1; then
  printf 'The ip command is required to validate the selected interface.\n' >&2
  exit 1
fi
if ! ip link show dev "$DOOR_INTERFACE" >/dev/null 2>&1; then
  printf 'Door interface does not exist: %s\n' "$DOOR_INTERFACE" >&2
  exit 1
fi

while IFS= read -r route_interface; do
  if [[ "$route_interface" == "$DOOR_INTERFACE" ]]; then
    printf 'Refusing to use %s: it carries a default route. Select the dedicated door interface.\n' "$DOOR_INTERFACE" >&2
    exit 1
  fi
done < <(ip -o route show default | awk '{for (i = 1; i <= NF; i++) if ($i == "dev") {print $(i + 1); break}}')

if [[ -n "${SSH_CONNECTION:-}" ]]; then
  read -r ssh_client _ <<< "$SSH_CONNECTION"
  ssh_interface="$(ip -o route get "$ssh_client" 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "dev") {print $(i + 1); exit}}' || true)"
  if [[ "$ssh_interface" == "$DOOR_INTERFACE" ]]; then
    printf 'Refusing to use %s: it carries the current SSH management connection.\n' "$DOOR_INTERFACE" >&2
    exit 1
  fi
fi

run install -d -o root -g "$SERVICE_USER" -m 0750 /opt/mili-door
run install -d -o root -g root -m 0755 /opt/mili-door/setup /opt/mili-door/setup/web
for file in gateway.py local_io.py protocol.py rtsp_inproc.py; do
  run install -o root -g root -m 0644 "$SOURCE_DIR/$file" "/opt/mili-door/$file"
done
run install -o root -g root -m 0644 "$SOURCE_DIR/setup/__init__.py" /opt/mili-door/setup/__init__.py
run install -o root -g root -m 0644 "$SOURCE_DIR/setup/app.py" /opt/mili-door/setup/app.py
run install -o root -g root -m 0644 "$SOURCE_DIR/setup/web/index.html" /opt/mili-door/setup/web/index.html

run install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 /var/lib/mili-door-setup
run install -d -o root -g root -m 0700 /var/lib/mili-door-setup/admin
run install -d -o root -g root -m 0755 /usr/local/libexec
run install -o root -g root -m 0755 "$SOURCE_DIR/setup/admin_helper.py" /usr/local/libexec/mili-door-admin

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT
sed "s/@SERVICE_USER@/$SERVICE_USER/g" "$SOURCE_DIR/setup/sudoers/mili-door-setup" > "$tmp_dir/mili-door-setup"
sed -e "s/@SERVICE_USER@/$SERVICE_USER/g" -e "s/@DOOR_INTERFACE@/$DOOR_INTERFACE/g" "$SOURCE_DIR/setup/systemd/mili-door-setup.service" > "$tmp_dir/mili-door-setup.service"
sed "s/@SERVICE_USER@/$SERVICE_USER/g" "$SOURCE_DIR/setup/systemd/mili-door-gateway.service" > "$tmp_dir/mili-door-gateway.service"
printf '{"door_interface":"%s"}\n' "$DOOR_INTERFACE" > "$tmp_dir/setup.json"

if $DRY_RUN; then
  printf '+ visudo -cf %q\n' "$tmp_dir/mili-door-setup"
else
  visudo -cf "$tmp_dir/mili-door-setup"
fi
run install -o root -g root -m 0440 "$tmp_dir/mili-door-setup" /etc/sudoers.d/mili-door-setup
run install -d -o root -g root -m 0755 /etc/mili-door
run install -o root -g root -m 0644 "$tmp_dir/setup.json" /etc/mili-door/setup.json
run install -o root -g root -m 0644 "$tmp_dir/mili-door-setup.service" /etc/systemd/system/mili-door-setup.service
run install -o root -g root -m 0644 "$tmp_dir/mili-door-gateway.service" /etc/systemd/system/mili-door-gateway.service

run systemctl daemon-reload
run systemctl enable --now mili-door-setup.service

if $DRY_RUN; then
  printf '\nDry run complete. No files, packages, network settings, or services were changed.\n'
else
  management_ip="$(ip -4 -j addr show | python3 -c 'import json,sys; excluded=sys.argv[1]; rows=json.load(sys.stdin); print(next((a["local"] for r in rows if r.get("ifname") != excluded for a in r.get("addr_info",[]) if a.get("family")=="inet" and a.get("scope")=="global"), "DEVICE_IP"))' "$DOOR_INTERFACE")"
  printf '\nMili Door Setup installed.\n'
  printf 'Open: http://%s:8090/\n' "$management_ip"
  printf 'The gateway service will start only after the web wizard activates a valid configuration.\n'
fi
