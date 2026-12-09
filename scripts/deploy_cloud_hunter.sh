#!/usr/bin/env bash
# Deploy colab-gpu-hunter onto a 24/7 Cloud Linux VM (e.g. GCP Always-Free e2-micro or any VPS)
# with systemd auto-restart + nightly credit-guard & monthly credit-remind timers.
#
# Usage:
#   ./scripts/deploy_cloud_hunter.sh user@your-cloud-vm [remote_dir]
#   ./scripts/deploy_cloud_hunter.sh --create-gce <project_id> [zone]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [[ "${1:-}" == "--create-gce" ]]; then
  PROJECT_ID="${2:-}"
  ZONE="${3:-us-central1-a}"
  VM_NAME="${4:-colab-hunter-vm}"
  if [[ -z "$PROJECT_ID" ]]; then
    echo "Usage: $0 --create-gce <gcp_project_id> [zone=us-central1-a] [vm_name=colab-hunter-vm]"
    exit 1
  fi
  echo "Creating GCP Always-Free e2-micro VM (${VM_NAME} in ${ZONE})..."
  gcloud compute instances create "$VM_NAME" \
    --project="$PROJECT_ID" \
    --zone="$ZONE" \
    --machine-type=e2-micro \
    --boot-disk-size=20GB \
    --boot-disk-type=pd-standard \
    --image-family=ubuntu-2404-lts-amd64 \
    --image-project=ubuntu-os-cloud
  EXT_IP="$(gcloud compute instances describe "$VM_NAME" --project="$PROJECT_ID" --zone="$ZONE" --format='get(networkInterfaces[0].accessConfigs[0].natIP)')"
  echo "VM ready: ${EXT_IP}"
  echo "Deploy hunter to it with: $0 $(whoami)@${EXT_IP}"
  exit 0
fi

TARGET="${1:-}"
REMOTE_DIR="${2:-/opt/colab-gpu-hunter}"
if [[ -z "$TARGET" ]]; then
  echo "Usage:"
  echo "  Deploy to cloud VM : $0 user@your-cloud-vm [/opt/colab-gpu-hunter]"
  echo "  Create GCP e2-micro: $0 --create-gce <gcp_project_id> [us-central1-a]"
  exit 1
fi

if [[ ! -f "${REPO_DIR}/config.json" ]]; then
  echo "Error: ${REPO_DIR}/config.json not found. Copy config.example.json and fill your accounts first."
  exit 1
fi

echo "=== 1. Syncing colab-gpu-hunter to ${TARGET}:${REMOTE_DIR} ==="
ssh "$TARGET" "sudo mkdir -p '${REMOTE_DIR}' && sudo chown -R \$(id -un):\$(id -gn) '${REMOTE_DIR}'"
rsync -az --delete \
  --exclude '.git' --exclude '__pycache__' --exclude '*.pyc' --exclude '.DS_Store' \
  "${REPO_DIR}/" "${TARGET}:${REMOTE_DIR}/"
ssh "$TARGET" "chmod 600 '${REMOTE_DIR}/config.json'"

echo "=== 2. Syncing isolated Google ADC credentials (if present locally) ==="
for d in "${HOME}"/.config/gcloud-*; do
  [[ -f "${d}/application_default_credentials.json" ]] || continue
  base="$(basename "$d")"
  ssh "$TARGET" "mkdir -p ~/.config/${base} ~/.config/colab-cli && chmod 700 ~/.config/${base}"
  scp -q "${d}/application_default_credentials.json" "${TARGET}:~/.config/${base}/application_default_credentials.json"
  ssh "$TARGET" "chmod 600 ~/.config/${base}/application_default_credentials.json"
  echo "  Synced ${base}/application_default_credentials.json"
done

echo "=== 3. Installing uv + google-colab-cli and enabling systemd units on ${TARGET} ==="
ssh "$TARGET" bash -s -- "$REMOTE_DIR" <<'REMOTE'
set -euo pipefail
REMOTE_DIR="$1"
if ! command -v uv >/dev/null 2>&1 && [[ ! -x "$HOME/.local/bin/uv" ]]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
if ! command -v colab >/dev/null 2>&1; then
  uv tool install git+https://github.com/googlecolab/google-colab-cli.git
fi

mkdir -p "$HOME/.config/systemd/user" "$HOME/.config/colab-gpu-hunter"
chmod 700 "$HOME/.config/colab-gpu-hunter"
for unit in colab-gpu-hunter.service colab-credit-guard.service colab-credit-guard.timer colab-credit-remind.service colab-credit-remind.timer; do
  sed "s|/opt/colab-gpu-hunter|${REMOTE_DIR}|g" "${REMOTE_DIR}/deploy/${unit}" > "$HOME/.config/systemd/user/${unit}"
done

systemctl --user daemon-reload
systemctl --user enable --now colab-gpu-hunter.service colab-credit-guard.timer colab-credit-remind.timer
loginctl enable-linger "$(id -un)" >/dev/null 2>&1 || true
systemctl --user status colab-gpu-hunter.service --no-pager | head -n 12
REMOTE

echo "Done! Cloud hunter is running 24/7 on ${TARGET}."
