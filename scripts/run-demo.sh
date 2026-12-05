#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
assets="$root/.local/meko-1.20261126.1"
model="${QWEN_GGUF:?Set QWEN_GGUF to the absolute path to the local model GGUF.}"
server="${LLAMA_SERVER:-llama-server}"
[[ "$model" = /* && -f "$model" ]] || { printf 'QWEN_GGUF must name a local GGUF file.\n' >&2; exit 1; }
[[ -x "$assets/bin/meko-handoff" ]] || { printf 'Run scripts/bootstrap-meko.sh first.\n' >&2; exit 1; }
for program in docker psql curl python3 "$server"; do
  command -v "$program" >/dev/null || { printf 'Install %s first.\n' "$program" >&2; exit 1; }
done

mkdir -p "$root/runs"
run_dir="$(mktemp -d "$root/runs/shift.XXXXXXXX")"
meko_pid=
llama_pid=
container_id=
container_name="access-handoff-${run_dir##*.}"
cleanup() {
  if [[ -n "$llama_pid" ]]; then kill "$llama_pid" 2>/dev/null || true; fi
  if [[ -n "$meko_pid" ]]; then kill "$meko_pid" 2>/dev/null || true; fi
  if [[ -n "$llama_pid" ]]; then wait "$llama_pid" 2>/dev/null || true; fi
  if [[ -n "$meko_pid" ]]; then wait "$meko_pid" 2>/dev/null || true; fi
  if [[ -n "$container_id" ]]; then docker rm -f "$container_id" >/dev/null || true; fi
  # Meko generates a client credential inside the per-run service directory.
  rm -rf -- "$run_dir/meko"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Keep the expected endpoints private to this runner and avoid an inherited DB config.
export MEKO_MCP_URL=http://127.0.0.1:17777/mcp
export HANDOFF_LLM_URL=http://127.0.0.1:11438 HANDOFF_MODEL=qwen2.5:7b
export PGHOST=127.0.0.1 PGPORT=15434 PGUSER=yugabyte PGDATABASE=yugabyte PGSSLMODE=disable
export PGCONNECT_TIMEOUT=3
unset PGPASSWORD PGSERVICE PGSERVICEFILE PGHOSTADDR

python3 - <<'PY'
import socket
for port in (15434, 17777, 11438):
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", port))
        except OSError:
            raise SystemExit(f"Port {port} is unavailable. Stop the existing local service.")
PY

printf 'Shift directory: %s\n' "$run_dir"
container_id="$(docker run --rm -d --name "$container_name" -p 127.0.0.1:15434:5433 \
  yugabytedb/yugabyte:2026.1.3.2-b1 bin/yugabyted start --background=false --callhome=false \
  --master_flags=max_clock_skew_usec=5000000 --tserver_flags=max_clock_skew_usec=5000000)"
mkdir -m 700 "$run_dir/meko"
printf '[call_home]\nenabled = false\n[secrets]\nstore = "file"\n' > "$run_dir/meko/config.toml"
MEKO_WEB_UI_DIR="$assets/web-ui" "$assets/bin/meko-handoff" serve \
  --data-dir "$run_dir/meko" --port 17777 > "$run_dir/meko.log" 2>&1 &
meko_pid=$!
"$server" --host 127.0.0.1 --port 11438 --alias qwen2.5:7b --model "$model" \
  --device none --fit off --gpu-layers 0 --no-op-offload --no-webui --offline --ctx-size 4096 \
  > "$run_dir/model.log" 2>&1 &
llama_pid=$!

wait_for() {
  local label="$1"
  shift
  local attempt
  for ((attempt=0; attempt<180; attempt++)); do
    if "$@"; then return 0; fi
    sleep 1
  done
  printf '%s failed to become ready. Inspect service logs in the shift directory.\n' "$label" >&2
  return 1
}
ysql_ready() { psql -XqAtw -c 'SELECT 1' >/dev/null 2>&1; }
meko_ready() {
  [[ -s "$run_dir/meko/client.token" ]] &&
    curl --noproxy '*' -sS --max-time 2 -o /dev/null "$MEKO_MCP_URL" 2>/dev/null
}
model_ready() { curl --noproxy '*' -fsS --max-time 2 "$HANDOFF_LLM_URL/health" >/dev/null 2>&1; }

wait_for YugabyteDB ysql_ready
wait_for Meko meko_ready
wait_for llama.cpp model_ready
MEKO_API_KEY="$(< "$run_dir/meko/client.token")" python3 -B "$root/app/build_v5.py" --out "$run_dir/evidence"
python3 -B "$root/scripts/check-run.py" "$run_dir/evidence"
printf 'Audit: %s/evidence/audit.html\n' "$run_dir"
