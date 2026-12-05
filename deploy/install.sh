#!/bin/bash
# Выкладка VPS Pool с Mac.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${VPS_POOL_SSH_HOST:?Укажите пользователя и адрес хоста в VPS_POOL_SSH_HOST}"
ssh_options=(-o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)
if [[ -n ${VPS_POOL_SSH_KEY:-} ]]; then ssh_options+=(-i "$VPS_POOL_SSH_KEY"); fi

remote_script=$(cat <<'REMOTE'
set -eu
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
tar -x -C "$stage"

umask 077
python3 - "$stage/telegram.json" <<'PYTHON'
import json
import re
import shlex
import sys
from pathlib import Path

keys = {"HUB_TELEGRAM_TOKEN": "token", "HUB_TELEGRAM_CHAT_ID": "chatId"}
settings = {}
for line in Path("/opt/droidhub/.env").read_text().splitlines():
    name, separator, raw = line.strip().removeprefix("export ").partition("=")
    if separator and name.strip() in keys:
        parts = shlex.split(raw, comments=True)
        settings[keys[name.strip()]] = parts[0] if len(parts) == 1 else ""
if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", settings.get("token", "")) or not re.fullmatch(
    r"-?\d+|@[A-Za-z0-9_]+", settings.get("chatId", "")
):
    sys.exit("В настройках DroidHub не найдены действующие параметры Telegram")
Path(sys.argv[1]).write_text(json.dumps(settings))
PYTHON

for credential in inventory.json access.cred metrics-key known_hosts; do
    test -s "/etc/molokohub-servers/$credential" || { printf 'Missing credential: %s\n' "$credential" >&2; exit 1; }
done
root=/opt/vps-pool
mount=/opt/molokohub/public/vps-pool
unit=/etc/systemd/system/molokohub-servers.service
if test -L "$mount" || test -e "$mount"; then
    test -L "$mount" && test "$(readlink "$mount")" = "$root/public" || {
        printf 'Unexpected mount path: %s\n' "$mount" >&2
        exit 1
    }
fi
install -d -m 0755 "$root" "$root/public" /opt/molokohub/public
install -m 0600 "$stage/telegram.json" /etc/molokohub-servers/telegram.json

mkdir "$stage/previous"
for path in "$unit" "$root/server_pool.py" "$root/server_usage.py"; do
    if test -f "$path"; then cp -p "$path" "$stage/previous/"; fi
done
install -m 0644 "$stage/server_pool.py" "$stage/server_usage.py" "$root/"
install -m 0644 "$stage/deploy/molokohub-servers.service" "$unit"
systemctl daemon-reload
if ! systemctl restart molokohub-servers.service || ! curl --silent --show-error --fail \
    --retry 5 --retry-connrefused --max-time 3 --output /dev/null http://127.0.0.1:8075/inventory; then
    for path in "$unit" "$root/server_pool.py" "$root/server_usage.py"; do
        previous="$stage/previous/${path##*/}"
        if test -f "$previous"; then cp -p "$previous" "$path"; fi
    done
    if test -f "$stage/previous/molokohub-servers.service"; then
        systemctl daemon-reload
        systemctl restart molokohub-servers.service
    fi
    exit 1
fi
systemctl enable molokohub-servers.service

for file in style.css servers.js index.html; do
    target="$root/public/$file"
    pending=$(mktemp "$target.XXXXXX")
    install -m 0644 "$stage/public/$file" "$pending"
    mv -f "$pending" "$target"
done
if ! test -L "$mount"; then ln -s "$root/public" "$mount"; fi
REMOTE
)

COPYFILE_DISABLE=1 tar --no-xattrs -cf - public deploy server_pool.py server_usage.py | ssh "${ssh_options[@]}" "$VPS_POOL_SSH_HOST" "$remote_script"
