#!/bin/bash
set -euo pipefail
test "$(id -u)" = 0 || { echo "Run inside photohost as root" >&2; exit 1; }
test "${WSL_DISTRO_NAME:-}" = photohost || { echo "Refusing to provision any distro except photohost" >&2; exit 1; }
grep -q -i microsoft /proc/sys/kernel/osrelease || { echo "WSL2 is required" >&2; exit 1; }
test -f /etc/os-release
. /etc/os-release
test "$ID" = ubuntu || { echo "Use an Ubuntu 24.04 rootfs" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends docker.io docker-compose-v2 curl ca-certificates gnupg
install -d -m 0755 /srv/photohost/{db,originals,derived,models,run,logs,backups}
install -d -m 0700 /srv/photohost/secrets
chown -R 1000:1000 /srv/photohost/{db,originals,derived,models,secrets,backups}
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey |
    gpg --batch --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list |
    sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
    > /etc/apt/sources.list.d/nvidia-container-toolkit.list
apt-get update -qq
apt-get install -y --no-install-recommends nvidia-container-toolkit
nvidia-ctk runtime configure --runtime=docker
echo "Provisioned photohost only. No boot startup configured. Run deploy/Start-PhotoHost.ps1 on Windows."
