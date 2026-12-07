#!/bin/sh
# Run the existing browser acceptance test against a disposable, fixed fixture.
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo"
umask 077

state="$repo/.devpilot-isolated-demo"
mkdir -p "$state"
run_dir=$(mktemp -d "$state/verify.XXXXXXXX")
export DEVPILOT_DEMO_EVIDENCE="${DEVPILOT_DEMO_EVIDENCE:-$run_dir/evidence}"
log="${DEVPILOT_DEMO_LOG:-$run_dir/demo.log}"
# Do not inherit an alternate host/mode from a previous local demo.
export DEVPILOT_DEMO_PORT=5174
export DEVPILOT_PRIVATE_LOOP=0
unset DEVPILOT_DEMO_AI_CONFIG_FILE

demo_pid=
cleanup() {
  if [ -n "$demo_pid" ]; then
    kill -TERM "$demo_pid" 2>/dev/null || :
    wait "$demo_pid" 2>/dev/null || :
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

printf 'Isolated demo log: %s\nEvidence: %s\n' "$log" "$DEVPILOT_DEMO_EVIDENCE"
# Open the log here so a path error cannot be mistaken for a slow demo.
: > "$log"
./scripts/mvp.sh demo > "$log" 2>&1 &
demo_pid=$!
export DEVPILOT_DEMO_PID="$demo_pid"

# mvp.sh execs the launcher; the verifier must not consume another run's credentials.
credentials="$state/credentials-$demo_pid.json"
elapsed=0
while [ ! -s "$credentials" ]; do
  if ! kill -0 "$demo_pid" 2>/dev/null; then
    printf 'Isolated demo exited before it was ready; see %s\n' "$log" >&2
    exit 1
  fi
  if [ "$elapsed" -ge 360 ]; then
    printf 'Isolated demo did not become ready within 360s; see %s\n' "$log" >&2
    exit 1
  fi
  sleep 1
  elapsed=$((elapsed + 1))
done

npm run --prefix web test:demo
