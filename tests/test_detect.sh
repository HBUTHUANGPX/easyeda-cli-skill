#!/usr/bin/env bash
# Offline mock-binary test suite for detect-easyeda-cli.sh and eda-run.sh
# Runs on macOS (Bash 3.2+) and Linux with zero EasyEDA Pro client required.

set -eu

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
SKILL_ROOT=$(cd "$SCRIPT_DIR/.." && pwd -P)
DETECTOR="$SKILL_ROOT/scripts/detect-easyeda-cli.sh"
RUNNER="$SKILL_ROOT/scripts/eda-run.sh"

TMPD=$(mktemp -d 2>/dev/null || mktemp -d -t easyeda-test)
trap 'rm -rf "$TMPD"' EXIT INT TERM

PASS=0
FAIL=0

assert_eq() {
  local label="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    echo "  [PASS] $label"
    PASS=$((PASS + 1))
  else
    echo "  [FAIL] $label (expected='$expected', actual='$actual')" >&2
    FAIL=$((FAIL + 1))
  fi
}

make_mock_cli() { # path, version_header, behavior
  local p="$1" hdr="$2" mode="${3:-ok}"
  mkdir -p "$(dirname "$p")"
  cat > "$p" <<EOF
#!/usr/bin/env bash
MODE="$mode"
HDR="$hdr"
if [ "\$MODE" = "fail" ]; then
  printf 'fatal\tbroken\033[31merr\033[0m\n' >&2
  exit 1
fi
case "\${1:-}" in
  --help)
    printf '%s\n\nUsage:\n  cli <cmd>\nCommands:\n  doctor\n' "\$HDR"
    exit 0
    ;;
  doctor)
    printf '{"ok":true,"value":{"endpoint":"MockEp1","connected":true,"bridgeVersion":"4.1.100","versionMatch":false,"resultChannel":true},"logs":[],"durationMs":1}\n'
    exit 0
    ;;
  mode)
    printf '{"ok":true,"value":{"mode":"HALF_OFFLINE"},"logs":[],"durationMs":0}\n'
    exit 0
    ;;
  session)
    if [ "\${2:-}" = "list" ]; then
      printf '{"ok":true,"value":[{"sessionId":"u1","origin":"user","status":"alive"},{"sessionId":"c_old","origin":"cli","status":"closed"},{"sessionId":"c_live","origin":"cli","status":"alive"}],"logs":[],"durationMs":1}\n'
      exit 0
    elif [ "\${2:-}" = "close" ]; then
      printf '%s\n' "\$*" >> "$TMPD/closed.log"
      printf '{"ok":true,"value":{"closed":true},"logs":[],"durationMs":1}\n'
      exit 0
    fi
    ;;
  format)
    if [ "\${2:-}" = "validate" ]; then
      f="\$4"
      case "\$f" in
        *bad.esch2)
          printf '{"ok":true,"value":{"ok":false,"summary":{"errors":1},"problems":[{"line":1,"message":"bad"}]},"logs":[],"durationMs":1}\n'
          exit 0
          ;;
        *)
          printf '{"ok":true,"value":{"ok":true,"summary":{"errors":0},"problems":[]},"logs":[],"durationMs":1}\n'
          exit 0
          ;;
      esac
    fi
    ;;
  invoke)
    printf '{"ok":true,"value":{"ran":true,"args":%s},"logs":[],"durationMs":1}\n' '"\$*"'
    exit 0
    ;;
  failjson)
    printf '{"ok":false,"error":{"code":"BOOM","message":"failed"}}\n'
    exit 0
    ;;
esac
echo "mock ok"
EOF
  chmod +x "$p"
}

echo "=== 1. Version hash pollution regression (4.1.123.a999 vs 4.1.124.f001) ==="
BIN1="$TMPD/t1/a"
BIN2="$TMPD/t1/b"
make_mock_cli "$BIN1/lceda-pro" "JLCEDA Pro 4.1.123.a999" ok
make_mock_cli "$BIN2/lceda-pro" "JLCEDA Pro 4.1.124.f001" ok
out=$(PATH="$BIN1:$BIN2:/usr/bin:/bin" HOME="$TMPD/emptyhome" bash "$DETECTOR" --edition mainland)
ver=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["semver"], d["minVersionGates"]["commandGroup"], d["minVersionGates"]["canvasConsistent"])')
assert_eq "selects 4.1.124 over 4.1.123.a999" "4.1.124 True True" "$ver"

echo "=== 2. All probes failed => ok:false, exit 1, valid RFC-8259 JSON with control chars ==="
BIN_FAIL="$TMPD/t2"
make_mock_cli "$BIN_FAIL/lceda-pro" "ignored" fail
set +e
out=$(EASYEDA_CLI_PATH="$BIN_FAIL/lceda-pro" bash "$DETECTOR")
rc=$?
set -e
assert_eq "all-probes-failed exit code" "1" "$rc"
res=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ok"], d["selected"], d["doctor"], d["minVersionGates"]["cli"], len(d["installations"]))')
assert_eq "all-probes-failed JSON contract" "False None None None 1" "$res"

echo "=== 3. --no-probe preserves ambiguous:true & honest selectedReason ==="
BIN_BOTH="$TMPD/t3"
make_mock_cli "$BIN_BOTH/lceda-pro" "JLCEDA Pro 4.1.128" ok
make_mock_cli "$BIN_BOTH/easyeda-pro" "EasyEDA Pro 4.1.128" ok
out=$(PATH="$BIN_BOTH:/usr/bin:/bin" HOME="$TMPD/emptyhome" bash "$DETECTOR" --no-probe)
res=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ok"], d["ambiguous"], "(not probed)" in d["selectedReason"])')
assert_eq "--no-probe ambiguous & reason" "True True True" "$res"

echo "=== 4. --doctor & --text --doctor include versionMatch, runMode, sessions ==="
out_j=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$DETECTOR" --doctor)
res=$(printf '%s' "$out_j" | python3 -c 'import json,sys; doc=json.load(sys.stdin)["doctor"]; print(doc["versionMatch"], doc["runMode"], doc["activeSessions"], doc["activeCliSessions"], doc["activeUserSessions"])')
assert_eq "--doctor fields" "False HALF_OFFLINE 2 1 1" "$res"

out_t=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$DETECTOR" --text --doctor)
has_doc=$(printf '%s' "$out_t" | grep -c 'versionMatch   : false' || true)
assert_eq "--text --doctor renders Doctor section" "1" "$has_doc"

echo "=== 5. --timeout 0 and --edition mismatch fail fast ==="
set +e
bash "$DETECTOR" --timeout 0 >/dev/null 2>&1
rc_t0=$?
out_ed=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$DETECTOR" --edition international)
rc_ed=$?
set -e
assert_eq "--timeout 0 rejected" "2" "$rc_t0"
assert_eq "--edition mismatch exits 1" "1" "$rc_ed"
ed_ok=$(printf '%s' "$out_ed" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ok"], d["selected"])')
assert_eq "--edition mismatch ok:false" "False None" "$ed_ok"

echo "=== 6. eda-run.sh exec / invoke / validate / cleanup-cli-sessions ==="
out_h=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" exec --help)
assert_eq "exec plain-text --help succeeds" "1" "$(printf '%s' "$out_h" | grep -c '^Usage:')"

set +e
EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" exec failjson >/dev/null 2>&1
rc_fj=$?
set -e
assert_eq "exec ok:false returns non-zero" "1" "$rc_fj"

mkdir -p "$TMPD/proj/sch"
printf '{"name":"demo"}\n' > "$TMPD/proj/demo.eprj3"
printf 'ok\n' > "$TMPD/proj/sch/good.esch2"
printf 'bad\n' > "$TMPD/proj/sch/bad.esch2"

set +e
EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" validate "$TMPD/proj/demo.eprj3" >/dev/null 2>&1
rc_eprj3=$?
out_val=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" validate "$TMPD/proj")
rc_val=$?
set -e
assert_eq "validate rejects .eprj3 manifest with exit 2" "2" "$rc_eprj3"
assert_eq "validate fails on nested value.ok:false" "1" "$rc_val"
val_sum=$(printf '%s' "$out_val" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ok"], d["checked"], d["failed"])')
assert_eq "validate summary counts" "False 2 1" "$val_sum"

rm -f "$TMPD/closed.log"
out_clean=$(EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" cleanup-cli-sessions)
clean_sum=$(printf '%s' "$out_clean" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ok"], d["skippedUser"], d["skippedClosed"], d["closed"])')
assert_eq "cleanup closes only active cli session" "True 1 1 ['c_live']" "$clean_sum"
closed_log=$(cat "$TMPD/closed.log")
assert_eq "cleanup passed --destroy" "session close --session c_live --destroy" "$closed_log"

printf 'return 1;\n' > "$TMPD/op.js"
printf '{"a":1}\n' > "$TMPD/args.json"
printf '[1,2]\n' > "$TMPD/bad_args.json"
EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" invoke --session c_live --file "$TMPD/op.js" --args-file "$TMPD/args.json" >/dev/null
assert_eq "invoke with object args-file succeeds" "0" "$?"
set +e
EASYEDA_CLI_PATH="$BIN2/lceda-pro" bash "$RUNNER" invoke --session c_live --file "$TMPD/op.js" --args-file "$TMPD/bad_args.json" >/dev/null 2>&1
rc_arr=$?
set -e
assert_eq "invoke rejects array --args-file" "2" "$rc_arr"

echo ""
echo "Summary: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
