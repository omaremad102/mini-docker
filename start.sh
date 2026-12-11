#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

for tool in c++ cmake python3; do
    command -v "$tool" >/dev/null || fail "Missing $tool. See the setup in README.md."
done

if ! command -v node >/dev/null || ! node -e '
    const [major, minor] = process.versions.node.split(".").map(Number);
    const supported = (major === 20 && minor >= 19) ||
        (major === 22 && minor >= 12) || major > 22;
    process.exit(process.platform === "linux" && supported ? 0 : 1);
'; then
    fail "Linux Node.js 20.19+ (20.x) or 22.12+ is required. See README.md."
fi
npm --version >/dev/null || fail "A working npm is required. See README.md."

if [[ ! -f build/CMakeCache.txt ]]; then
    cmake -S . -B build
fi
cmake --build build

vite=dashboard/node_modules/vite/bin/vite.js
installed_lock=dashboard/node_modules/.package-lock.json
if [[ ! -f "$vite" || ! -f "$installed_lock" ||
      dashboard/package-lock.json -nt "$installed_lock" ]]; then
    npm --prefix dashboard ci --no-audit --no-fund
fi

runtime_tmp=$(cd -- "${TMPDIR:-${TMP:-${TEMP:-${TEMPDIR:-/tmp}}}}" && pwd -P)
export TMPDIR="$runtime_tmp"
manager=./build/minidocker
mode=$("$manager" manager-status)
if [[ "$mode" == absent ]]; then
    command -v systemd-run >/dev/null || fail "systemd-run is required for resource limits."
    key=$(printf '%s' "$TMPDIR" | sha256sum)
    unit="minidocker-manager-${key:0:12}.service"
    systemd-run --user --collect --unit="$unit" --property=Type=exec \
        --property='Delegate=cpu memory' --property=DelegateSubgroup=manager \
        --setenv="TMPDIR=$TMPDIR" "$PWD/build/minidocker" serve-delegated "$unit"
    for ((attempt = 0; attempt < 50; ++attempt)); do
        mode=$("$manager" manager-status)
        [[ "$mode" == absent ]] || break
        sleep 0.1
    done
    [[ "$mode" != absent ]] || fail "Manager startup failed. See journalctl --user -u $unit."
fi
if [[ "$mode" == legacy ]]; then
    printf '%s\n' "Existing manager kept running. Limits require migration. See README.md." >&2
fi

cleanup() {
    local pid
    trap '' INT TERM
    # The API and Vite are the only background jobs started by this script.
    for pid in $(jobs -p); do
        kill -TERM "$pid" 2>/dev/null || true
    done
    wait || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

python3 dashboard/api.py &
api_pid=$!
node "$vite" dashboard &
frontend_pid=$!
printf 'Dashboard URL: http://127.0.0.1:5173 (Ctrl+C stops the API and frontend)\n'

wait -n "$api_pid" "$frontend_pid"
fail "A dashboard service exited."
