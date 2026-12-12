#!/usr/bin/env bash
# Pod bootstrap for both profiles.
#
#   POD_ROLE=chat  (default) -> Ollama, model pulled, kept resident
#   POD_ROLE=video           -> ComfyUI with native SeedVR2, loopback only
#
# Shared preamble installs the SSH server and curl, so the local bridge can
# open a tunnel no matter which role is selected.
set -Eeuo pipefail

POD_ROLE="${POD_ROLE:-chat}"

if [[ "$(id -u)" -ne 0 ]]; then
  printf 'Run this script as root.\n' >&2
  exit 1
fi

if [[ -n "${RUNPOD_SSH_PUBLIC_KEY:-}" ]]; then
  case "$RUNPOD_SSH_PUBLIC_KEY" in
    ssh-*\ *|ecdsa-*\ *) ;;
    *)
      printf 'RUNPOD_SSH_PUBLIC_KEY must contain one OpenSSH public key.\n' >&2
      exit 1
      ;;
  esac

  install -d -m 0700 /root/.ssh
  touch /root/.ssh/authorized_keys
  chmod 0600 /root/.ssh/authorized_keys
  if ! grep -Fqx -- "$RUNPOD_SSH_PUBLIC_KEY" /root/.ssh/authorized_keys; then
    printf '%s\n' "$RUNPOD_SSH_PUBLIC_KEY" >> /root/.ssh/authorized_keys
  fi
fi

if ! command -v sshd >/dev/null 2>&1; then
  if ! command -v apt-get >/dev/null 2>&1; then
    printf 'sshd is required, and this image has no apt-get package manager.\n' >&2
    exit 1
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends openssh-server
fi

install -d -m 0755 /run/sshd
ssh-keygen -A
if ! pgrep -x sshd >/dev/null 2>&1; then
  /usr/sbin/sshd
fi

if ! command -v curl >/dev/null 2>&1; then
  if ! command -v apt-get >/dev/null 2>&1; then
    printf 'curl is required, and this image has no apt-get package manager.\n' >&2
    exit 1
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates curl
fi

# ---------------------------------------------------------------- chat role
run_chat() {
  OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3:8b}"
  OLLAMA_HOST="${OLLAMA_HOST:-127.0.0.1:11434}"
  OLLAMA_MODELS="${OLLAMA_MODELS:-/workspace/ollama}"
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:--1}"
  OLLAMA_LOG="${OLLAMA_LOG:-/workspace/ollama.log}"

  if ! command -v ollama >/dev/null 2>&1; then
    curl -fsSL https://ollama.com/install.sh | sh
  fi

  export OLLAMA_HOST OLLAMA_MODELS OLLAMA_KEEP_ALIVE
  mkdir -p "$OLLAMA_MODELS" "$(dirname "$OLLAMA_LOG")"

  ollama serve >"$OLLAMA_LOG" 2>&1 &
  ollama_pid=$!

  cleanup() {
    if kill -0 "$ollama_pid" 2>/dev/null; then
      kill "$ollama_pid" 2>/dev/null || true
      wait "$ollama_pid" 2>/dev/null || true
    fi
  }
  trap cleanup EXIT
  trap 'exit 0' INT TERM

  ready=false
  for attempt in {1..120}; do
    if curl -fsS "http://127.0.0.1:11434/api/tags" >/dev/null; then
      ready=true
      break
    fi
    if ! kill -0 "$ollama_pid" 2>/dev/null; then
      printf 'Ollama exited before becoming ready; see %s.\n' "$OLLAMA_LOG" >&2
      exit 1
    fi
    sleep 5
  done

  if [[ "$ready" != true ]]; then
    printf 'Ollama did not become ready within 10 minutes; see %s.\n' "$OLLAMA_LOG" >&2
    exit 1
  fi

  ollama pull "$OLLAMA_MODEL"
  curl -fsS http://127.0.0.1:11434/api/generate \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"$OLLAMA_MODEL\",\"prompt\":\"\",\"stream\":false,\"think\":false,\"keep_alive\":-1,\"options\":{\"num_predict\":1}}" \
    >/dev/null
  printf 'Ollama is ready with model %s.\n' "$OLLAMA_MODEL"
  wait "$ollama_pid"
}

# --------------------------------------------------------------- video role
# ComfyUI has shipped native SeedVR2 nodes since v0.28.0, so no custom node is
# needed. The upstream custom node is unmaintained; do not reintroduce it.
run_video() {
  COMFY_DIR="${COMFY_DIR:-/workspace/ComfyUI}"
  COMFY_REF="${COMFY_REF:-master}"
  COMFY_PORT="${COMFY_PORT:-8188}"
  # ComfyUI refuses uploads over this size (MB). A 5-minute 720p segment at
  # CRF 16 is ~250 MB, so the 100 MB default is far too small.
  COMFY_MAX_UPLOAD="${COMFY_MAX_UPLOAD:-4096}"
  COMFY_LOG="${COMFY_LOG:-/workspace/comfyui.log}"
  SEEDVR_REPO="${SEEDVR_REPO:-Comfy-Org/SeedVR2}"
  SEEDVR_DIT="${SEEDVR_DIT:-seedvr2_3b_fp8_e4m3fn.safetensors}"
  SEEDVR_VAE="${SEEDVR_VAE:-seedvr2_ema_vae_fp16.safetensors}"
  # Extra diffusion models to download alongside SEEDVR_DIT, space separated,
  # so one Pod can serve both the 7B and 3B checkpoints for an A/B.
  SEEDVR_EXTRA="${SEEDVR_EXTRA:-}"
  STATUS_FILE="${STATUS_FILE:-/workspace/pod-status.json}"

  write_status() {
    printf '{"role":"video","stage":"%s","message":"%s","updated_at":"%s"}\n' \
      "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$STATUS_FILE"
  }

  # Fail fast when CUDA cannot initialise. A broken /dev/nvidia-uvm still lets
  # nvidia-smi answer while every CUDA call returns 999; without this check the
  # Pod spends ~15 minutes cloning and downloading before ComfyUI dies on
  # import, which looks like a hang rather than a bad host.
  gpu_check="$(python3 - <<'PY' 2>&1 || true
try:
    import torch

    if torch.cuda.is_available():
        print("ok", torch.cuda.get_device_name(0))
    else:
        print("unavailable cuda_runtime=", torch.version.cuda)
except Exception as exc:  # noqa: BLE001
    print("error", repr(exc))
PY
)"

  case "$gpu_check" in
    ok*) ;;
    *)
      write_status gpu-unavailable "CUDA cannot initialise: $gpu_check"
      printf 'FATAL: CUDA is not usable in this container (%s).\n' "$gpu_check" >&2
      if command -v nvidia-smi >/dev/null 2>&1; then
        printf 'nvidia-smi still answers, so the GPU is attached but the\n' >&2
        printf 'driver device nodes are wrong:\n' >&2
        nvidia-smi --query-gpu=name,driver_version --format=csv,noheader >&2 || true
      fi
      printf 'This is a host fault. Recreate the Pod to land on another machine.\n' >&2
      exit 1
      ;;
  esac
  printf 'GPU ready: %s\n' "$gpu_check"

  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y --no-install-recommends ffmpeg git
  fi

  write_status bootstrap "Preparing ComfyUI"

  if [[ ! -d "$COMFY_DIR/.git" ]]; then
    git clone --depth 1 --branch "$COMFY_REF" https://github.com/comfyanonymous/ComfyUI.git \
      "$COMFY_DIR"
  fi

  write_status dependencies "Installing ComfyUI requirements"
  python3 -m pip install --no-cache-dir --upgrade pip
  python3 -m pip install --no-cache-dir -r "$COMFY_DIR/requirements.txt"
  python3 -m pip install --no-cache-dir huggingface_hub

  mkdir -p "$COMFY_DIR/models/diffusion_models" "$COMFY_DIR/models/vae"

  if [[ ! -f "$COMFY_DIR/models/diffusion_models/$SEEDVR_DIT" ]] \
    || [[ ! -f "$COMFY_DIR/models/vae/$SEEDVR_VAE" ]]; then
    write_status weights "Downloading SeedVR2 weights (first boot only)"
    python3 - "$SEEDVR_REPO" "$COMFY_DIR/models" "$SEEDVR_VAE" "$SEEDVR_DIT" $SEEDVR_EXTRA <<'PY'
import sys
from huggingface_hub import snapshot_download

repo_id, local_dir, vae, *dits = sys.argv[1:]
patterns = [f"vae/{vae}"] + [f"diffusion_models/{d}" for d in dits]
snapshot_download(repo_id=repo_id, local_dir=local_dir, allow_patterns=patterns)
PY
  fi

  write_status starting "Starting ComfyUI on 127.0.0.1:${COMFY_PORT}"
  cd "$COMFY_DIR"
  # Append, never truncate: a crash traceback must survive the container restart
  # that follows it, otherwise the only evidence is a missing log.
  printf '\n=== ComfyUI start %s ===\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >>"$COMFY_LOG"
  python3 main.py --listen 127.0.0.1 --port "$COMFY_PORT" --disable-auto-launch \
    --max-upload-size "$COMFY_MAX_UPLOAD" \
    >>"$COMFY_LOG" 2>&1 &
  comfy_pid=$!

  cleanup() {
    if kill -0 "$comfy_pid" 2>/dev/null; then
      kill "$comfy_pid" 2>/dev/null || true
      wait "$comfy_pid" 2>/dev/null || true
    fi
  }
  trap cleanup EXIT
  trap 'exit 0' INT TERM

  ready=false
  for attempt in {1..180}; do
    if curl -fsS "http://127.0.0.1:${COMFY_PORT}/system_stats" >/dev/null; then
      ready=true
      break
    fi
    if ! kill -0 "$comfy_pid" 2>/dev/null; then
      printf 'ComfyUI exited before becoming ready. Last lines of %s:\n' "$COMFY_LOG" >&2
      tail -n 40 "$COMFY_LOG" >&2 || true
      write_status failed "ComfyUI exited during start-up; see $COMFY_LOG"
      exit 1
    fi
    sleep 5
  done

  if [[ "$ready" != true ]]; then
    printf 'ComfyUI did not become ready within 15 minutes. Last lines of %s:\n' "$COMFY_LOG" >&2
    tail -n 40 "$COMFY_LOG" >&2 || true
    write_status failed "ComfyUI did not become ready; see $COMFY_LOG"
    exit 1
  fi

  write_status ready "ComfyUI is serving SeedVR2 on port ${COMFY_PORT}"
  printf 'ComfyUI is ready on 127.0.0.1:%s.\n' "$COMFY_PORT"
  wait "$comfy_pid"
}

case "$POD_ROLE" in
  chat) run_chat ;;
  video) run_video ;;
  *)
    printf 'Unsupported POD_ROLE %s; expected chat or video.\n' "$POD_ROLE" >&2
    exit 1
    ;;
esac
