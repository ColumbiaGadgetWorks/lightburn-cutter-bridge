#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Install cutbridge as a service. Run from this folder: sudo ./install.sh
set -eu
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
    echo "run me with sudo: sudo ./install.sh" >&2
    exit 1
fi
command -v python3 >/dev/null || { echo "python3 is missing: sudo apt install python3" >&2; exit 1; }

install -m 0755 cutbridge.py /usr/local/bin/cutbridge.py
if [ -e /etc/cutbridge.conf ]; then
    echo "keeping your /etc/cutbridge.conf"
else
    install -m 0644 cutbridge.conf /etc/cutbridge.conf
fi
install -m 0644 cutbridge.service /etc/systemd/system/cutbridge.service

# The Silhouette is a USB printer to Linux: make sure the printer driver loads at boot.
modprobe usblp 2>/dev/null || true
echo usblp > /etc/modules-load.d/cutbridge.conf

systemctl daemon-reload
systemctl enable cutbridge.service
systemctl restart cutbridge.service
sleep 1
systemctl --no-pager --lines=5 status cutbridge.service || true

echo
echo "Installed. In LightBurn: Devices > Create Manually > GRBL > Ethernet/TCP,"
echo "address $(hostname -I 2>/dev/null | cut -d' ' -f1) port 23. See README.md."
echo "Logs: journalctl -u cutbridge -f"
