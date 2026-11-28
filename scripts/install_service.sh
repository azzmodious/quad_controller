#!/usr/bin/env bash
# One-time setup on the Pi: create the venv, install the package and the systemd services
# (quad-controller: link + dashboard on :8000; quad-camera: camera stream on :8001).
#
#   cd ~/quad_controller && sudo ./scripts/install_service.sh
#
# Safe to run again; it updates the venv and unit file in place.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "run with sudo: sudo $0" >&2
  exit 1
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_AS="${SUDO_USER:-$(stat -c %U "$REPO")}"
UNIT_DIR=/etc/systemd/system

echo "Repo: $REPO   user: $RUN_AS"

apt-get install -y --no-install-recommends python3-venv python3-dev >/dev/null
usermod -aG dialout "$RUN_AS"

sudo -u "$RUN_AS" bash -c "
  cd '$REPO'
  [[ -d .venv ]] || python3 -m venv .venv
  .venv/bin/pip install --quiet --upgrade pip
  .venv/bin/pip install --quiet -e .
"

for unit in quad-controller quad-camera; do
  sed -e "s|@USER@|$RUN_AS|g" -e "s|@REPO@|$REPO|g" \
    "$REPO/deploy/systemd/$unit.service" > "$UNIT_DIR/$unit.service"
done

# Let the deploy script restart the service without a password prompt.
cat > /etc/sudoers.d/quad-controller <<SUDO
$RUN_AS ALL=(root) NOPASSWD: /usr/bin/systemctl restart quad-controller, /usr/bin/systemctl status quad-controller, /usr/bin/systemctl restart quad-camera, /usr/bin/systemctl status quad-camera
SUDO
chmod 0440 /etc/sudoers.d/quad-controller

systemctl daemon-reload
# A camera page started by hand would hold the ports; stop it first.
pkill -u "$RUN_AS" -f "quad_controller.camera" || true
systemctl enable quad-controller quad-camera
systemctl restart quad-controller quad-camera
sleep 2
systemctl --no-pager --lines=5 status quad-controller quad-camera || true
echo
echo "Installed. Dashboard: http://127.0.0.1:8000/ (drone01.<domain> through the tunnel)"
echo "Watch it with:  journalctl -u quad-controller -u quad-camera -f"
echo "                     or:  $REPO/.venv/bin/quadctl logs -f"
