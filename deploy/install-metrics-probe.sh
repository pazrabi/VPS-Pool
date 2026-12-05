#!/bin/sh
# Run as root with the probe and metrics-key.pub in the current directory.
set -eu
account=molokohub-metrics
directory=/var/lib/molokohub-metrics
probe=/usr/local/lib/molokohub/server_metrics_probe.py

ssh-keygen -l -f metrics-key.pub >/dev/null
install -d -m 0755 /usr/local/lib/molokohub
install -m 0644 server_metrics_probe.py "$probe"
if ! id "$account" >/dev/null 2>&1; then
    useradd --system --home-dir "$directory" --create-home --shell /bin/sh "$account"
fi
install -d -m 0700 -o "$account" "$directory/.ssh"
keys="$directory/.ssh/authorized_keys"
entry="restrict,command=\"/usr/bin/python3 $probe\" $(cat metrics-key.pub)"
if ! test -f "$keys"; then
    install -m 0600 -o "$account" /dev/null "$keys"
fi
if ! grep -Fxq "$entry" "$keys"; then
    printf '%s\n' "$entry" >> "$keys"
fi
