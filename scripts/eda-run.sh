#!/usr/bin/env bash
# eda-run.sh
#
# Zero-dependency thin execution wrapper for EasyEDA Pro / JLCEDA Pro CLI.
# Features:
#   - EPIPE-safe full stdout/stderr buffering (safe even if caller pipes to head)
#   - Always uses --code-file for `invoke` (avoids ENAMETOOLONG & shell quoting bugs)
#   - Recursive `.eprj3` project `format validate` checking nested `value.ok`
#   - Fail-safe `cleanup-cli-sessions` (hard-refuses origin:"user", checks status!="closed")
#
# Compatible with macOS Bash 3.2+, Linux, WSL, and Windows Git Bash.

set -u

SCRIPT_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd -P)
DETECTOR="$SCRIPT_DIR/detect-easyeda-cli.sh"
EDITION_OPT=""
CLI_EXE=""

usage() {
  cat <<'EOF'
Usage: bash eda-run.sh [--edition mainland|international] <subcommand> [args...]

Subcommands:
  exec <cli-args...>
      Run any EasyEDA CLI command with EPIPE-safe buffering and top-level JSON ok check.

  invoke --session <id> --file <script.js> [--args-file <args.json>]
         [--fn <name>] [--ext-uuid <id>] [--timeout <ms>]
      Execute a JS file inside a session via --code-file (never inlines large code).

  validate <file-or-project-dir> [--lenient] [--no-schema] [--max-problems N]
      Validate a V3 source file or recursively validate a .eprj3 project directory
      (.esch2/.epcb2/.epan2/.ecfg/.evar), enforcing nested value.ok == true.

  cleanup-cli-sessions [--dry-run]
      Close all active CLI-opened sessions (origin=="cli" && status!="closed") with
      --destroy. Never touches origin=="user" sessions.

Environment:
  EASYEDA_CLI_PATH       Explicit executable override.
  EASYEDA_ALLOWED_ROOTS  Colon-separated allowed root directories for `open` path guard (#35).
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --edition)
      shift
      [ $# -gt 0 ] || { echo "Missing value for --edition" >&2; exit 2; }
      EDITION_OPT="$1"
      shift
      ;;
    --edition=*)
      EDITION_OPT="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      break
      ;;
  esac
done

[ $# -gt 0 ] || { usage >&2; exit 2; }
SUBCMD="$1"
shift

TMPD=$(mktemp -d 2>/dev/null || mktemp -d -t eda-run)
trap 'rm -rf "$TMPD"' EXIT INT TERM

json_escape() {
  printf '%s' "$1" | awk '
    BEGIN {
      RS = "\0"; ORS = ""
      for (i = 0; i < 32; i++) {
        c = sprintf("%c", i)
        if (i == 8) esc[c] = "\\b"
        else if (i == 9) esc[c] = "\\t"
        else if (i == 10) esc[c] = "\\n"
        else if (i == 12) esc[c] = "\\f"
        else if (i == 13) esc[c] = "\\r"
        else esc[c] = sprintf("\\u%04x", i)
      }
      esc["\\"] = "\\\\"
      esc["\""] = "\\\""
    }
    {
      n = length($0); out = ""
      for (i = 1; i <= n; i++) {
        ch = substr($0, i, 1)
        out = out (ch in esc ? esc[ch] : ch)
      }
      printf "%s", out
    }
  '
}

json_string() { printf '"%s"' "$(json_escape "$1")"; }

resolve_cli() {
  if [ -n "${EASYEDA_CLI_PATH:-}" ]; then
    if [ -e "$EASYEDA_CLI_PATH" ] && [ ! -d "$EASYEDA_CLI_PATH" ]; then
      CLI_EXE="$EASYEDA_CLI_PATH"
      return 0
    fi
    echo "EASYEDA_CLI_PATH does not point to an existing file: $EASYEDA_CLI_PATH" >&2
    return 1
  fi

  local det_json="$TMPD/detect.json"
  if [ -n "$EDITION_OPT" ]; then
    bash "$DETECTOR" --edition "$EDITION_OPT" >"$det_json" 2>/dev/null || {
      echo "Failed to detect EasyEDA Pro CLI for edition '$EDITION_OPT'." >&2
      return 1
    }
  else
    bash "$DETECTOR" >"$det_json" 2>/dev/null || {
      echo "Failed to detect a usable EasyEDA Pro CLI installation." >&2
      return 1
    }
  fi

  if command -v python3 >/dev/null 2>&1; then
    CLI_EXE=$(python3 - "$det_json" <<'PY' 2>/dev/null || true
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
if d.get("ok") is True and d.get("executable"):
    print(d["executable"])
PY
)
  else
    CLI_EXE=$(awk '{
      if (match($0, /"executable"[[:space:]]*:[[:space:]]*"[^"]+"/)) {
        s = substr($0, RSTART, RLENGTH)
        sub(/^"executable"[[:space:]]*:[[:space:]]*"/, "", s)
        sub(/"$/, "", s)
        print s
        exit
      }
    }' "$det_json")
  fi

  if [ -z "$CLI_EXE" ]; then
    echo "Detector returned no usable executable." >&2
    return 1
  fi
  return 0
}

# Check JSON file top-level ok (and optional nested value.ok).
# Returns 0 if ok==true (and nested value.ok!=false when check_nested=1), 1 otherwise.
check_json_ok() { # file, check_nested (0|1)
  local f="$1" check_nested="${2:-0}"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$f" "$check_nested" <<'PY' 2>/dev/null
import json, sys
try:
    raw = open(sys.argv[1], encoding="utf-8", errors="replace").read().strip()
    if not raw.startswith("{"):
        sys.exit(0 if sys.argv[2] == "0" else 1)
    d = json.loads(raw)
except Exception:
    sys.exit(1)
if d.get("ok") is not True:
    sys.exit(1)
if sys.argv[2] == "1":
    v = d.get("value")
    if not isinstance(v, dict) or v.get("ok") is not True:
        sys.exit(1)
sys.exit(0)
PY
    return $?
  fi

  local first_char
  first_char=$(awk '/[^[:space:]]/ { gsub(/^[[:space:]]+/, ""); print substr($0, 1, 1); exit }' "$f")
  if [ "$first_char" != "{" ]; then
    [ "$check_nested" -eq 0 ] && return 0
    return 1
  fi
  if grep -qE '"ok"[[:space:]]*:[[:space:]]*false' "$f"; then
    return 1
  fi
  if ! grep -qE '"ok"[[:space:]]*:[[:space:]]*true' "$f"; then
    return 1
  fi
  return 0
}

resolve_physical_path() { # raw_path -> prints physical realpath (resolving existing ancestors + file/dangling symlinks)
  local p="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$p" <<'PY'
import os, sys
print(os.path.realpath(sys.argv[1]))
PY
    return 0
  fi
  local cur="$p" tail="" base="" link_target="" d="" b="" hops=0
  case "$cur" in
    /*) ;;
    *) cur="$(pwd -P)/$cur" ;;
  esac
  while [ "$hops" -lt 40 ]; do
    while [ "$cur" != "/" ] && [ "${cur%/}" != "$cur" ]; do
      cur="${cur%/}"
    done
    while [ ! -e "$cur" ] && [ ! -L "$cur" ] && [ "$cur" != "/" ] && [ "$cur" != "." ]; do
      base=$(basename "$cur")
      if [ -n "$tail" ]; then tail="$base/$tail"; else tail="$base"; fi
      cur=$(dirname "$cur")
    done
    if [ -L "$cur" ]; then
      hops=$((hops + 1))
      link_target=$(readlink "$cur" 2>/dev/null || true)
      if [ -z "$link_target" ]; then
        break
      fi
      case "$link_target" in
        /*) cur="$link_target" ;;
        *)
          d=$(dirname "$cur")
          if [ -d "$d" ]; then
            d=$(cd -P "$d" 2>/dev/null && pwd -P || printf '%s' "$d")
          fi
          cur="${d%/}/$link_target"
          ;;
      esac
      if [ -n "$tail" ]; then
        cur="${cur%/}/$tail"
        tail=""
      fi
      continue
    fi
    if [ -d "$cur" ]; then
      cur=$(cd -P "$cur" 2>/dev/null && pwd -P || printf '%s' "$cur")
    elif [ -e "$cur" ]; then
      d=$(cd -P "$(dirname "$cur")" 2>/dev/null && pwd -P || dirname "$cur")
      b=$(basename "$cur")
      cur="${d%/}/$b"
    fi
    break
  done
  if [ -n "$tail" ]; then
    cur="${cur%/}/$tail"
  fi
  printf '%s' "$cur" | awk '
    {
      n = split($0, a, "/")
      m = 0
      for (i = 1; i <= n; i++) {
        if (a[i] == "" || a[i] == ".") continue
        if (a[i] == "..") {
          if (m > 0) m--
          continue
        }
        m++
        out[m] = a[i]
      }
      if (m == 0) { print "/"; exit }
      res = ""
      for (i = 1; i <= m; i++) res = res "/" out[i]
      print res
    }
  '
}

has_repeated_root_segment() { # path_str -> returns 0 if repeated root segment detected
  printf '%s' "$1" | awk '
    {
      gsub(/\\/, "/", $0)
      n = split($0, a, "/")
      m = 0
      for (i = 1; i <= n; i++) {
        if (a[i] != "") { m++; b[m] = tolower(a[i]) }
      }
      for (i = 2; i <= m; i++) {
        if (b[i] ~ /^[a-z]:$/) exit 0
      }
      for (seg = 2; seg <= 3; seg++) {
        for (i = 1; i <= m - seg; i++) {
          if (b[i] == "users" || b[i] == "home" || b[i] == "var" || b[i] == "tmp" || b[i] == "private" || b[i] == "opt" || b[i] == "projects" || b[i] == "work" || b[i] == "documents") {
            for (j = i + seg; j <= m - seg + 1; j++) {
              ok = 1
              for (k = 0; k < seg; k++) {
                if (b[i + k] != b[j + k]) { ok = 0; break }
              }
              if (ok) exit 0
            }
          }
        }
      }
      exit 1
    }
  '
}

guard_open_project_path() { # raw_path -> exit 0 if safe, print JSON error & return 2 if blocked
  local raw="$1"
  if [ -z "$raw" ]; then
    printf '{"ok":false,"code":"EMPTY_PROJECT_PATH","rawPath":"","resolvedPath":null,"reason":"Project open path must not be empty (#35)"}\n' >&2
    return 2
  fi
  local norm_slash
  norm_slash=$(printf '%s' "$raw" | tr '\\' '/')
  local resolved
  resolved=$(resolve_physical_path "$raw")

  case "/$norm_slash/" in
    */../*)
      printf '{"ok":false,"code":"RELATIVE_PARENT_SEGMENT_BLOCKED","rawPath":%s,"resolvedPath":%s,"reason":"Project open path contains .. traversal segment; use canonical absolute path to avoid nested-directory PCB save corruption (#35)"}\n' \
        "$(json_string "$raw")" "$(json_string "$resolved")" >&2
      return 2
      ;;
  esac

  if has_repeated_root_segment "$raw" || has_repeated_root_segment "$resolved"; then
    printf '{"ok":false,"code":"REPEATED_ROOT_PATH_DETECTED","rawPath":%s,"resolvedPath":%s,"reason":"Project open path contains repeated root path segments (#35)"}\n' \
      "$(json_string "$raw")" "$(json_string "$resolved")" >&2
    return 2
  fi

  if [ -n "${EASYEDA_ALLOWED_ROOTS:-}" ]; then
    local matched=0 old_ifs="$IFS" root_item root_res had_noglob=0
    case "$-" in *f*) had_noglob=1 ;; esac
    set -f
    IFS=':'
    for root_item in $EASYEDA_ALLOWED_ROOTS; do
      [ -n "$root_item" ] || continue
      root_res=$(resolve_physical_path "$root_item")
      if [ "$root_res" = "/" ]; then
        matched=1
        break
      fi
      root_res="${root_res%/}"
      if [ "$resolved" = "$root_res" ] || [ "${resolved#"$root_res"/}" != "$resolved" ]; then
        matched=1
        break
      fi
    done
    IFS="$old_ifs"
    [ "$had_noglob" -eq 0 ] && set +f
    if [ "$matched" -ne 1 ]; then
      printf '{"ok":false,"code":"OUTSIDE_ALLOWED_ROOTS","rawPath":%s,"resolvedPath":%s,"allowedRoots":%s,"reason":"Resolved project path (after symlink resolution) escapes EASYEDA_ALLOWED_ROOTS (#35)"}\n' \
        "$(json_string "$raw")" "$(json_string "$resolved")" "$(json_string "$EASYEDA_ALLOWED_ROOTS")" >&2
      return 2
    fi
  fi
  return 0
}

guard_exec_open_args() { # cli_args...
  local is_open=0 cmd_pos=0 first_cmd="" arg="" expect_val=0 skip_val=0 after_dd=0
  for arg in "$@"; do
    if [ "$is_open" -eq 0 ]; then
      if [ "$skip_val" -eq 1 ]; then
        skip_val=0
        continue
      fi
      case "$arg" in
        --timeout|--session|--edition|--mode|--format|--output|--cwd|--log-level|--search|--class-name|--method-name)
          skip_val=1
          continue
          ;;
        -*)
          continue
          ;;
      esac
      cmd_pos=$((cmd_pos + 1))
      if [ "$cmd_pos" -eq 1 ]; then
        first_cmd="$arg"
        if [ "$arg" = "open" ]; then
          is_open=1
        fi
      elif [ "$cmd_pos" -eq 2 ] && [ "$first_cmd" = "project" ] && [ "$arg" = "open" ]; then
        is_open=1
      else
        return 0
      fi
      continue
    fi

    if [ "$expect_val" -eq 1 ]; then
      guard_open_project_path "$arg" || return $?
      expect_val=0
      continue
    fi
    if [ "$skip_val" -eq 1 ]; then
      skip_val=0
      continue
    fi
    if [ "$after_dd" -eq 1 ]; then
      guard_open_project_path "$arg" || return $?
      continue
    fi
    case "$arg" in
      --)
        after_dd=1
        ;;
      -f|--file|--project|--path)
        expect_val=1
        ;;
      -f=*|--file=*|--project=*|--path=*)
        guard_open_project_path "${arg#*=}" || return $?
        ;;
      --timeout|--session|--edition|--mode|--format|--output|--cwd|--log-level|--search|--class-name|--method-name)
        skip_val=1
        ;;
      -*)
        ;;
      *)
        guard_open_project_path "$arg" || return $?
        ;;
    esac
  done
  if [ "$expect_val" -eq 1 ]; then
    guard_open_project_path "" || return $?
  fi
  return 0
}

run_buffered() { # out_file, err_file, cli_args...
  local out_f="$1" err_f="$2"
  shift 2
  "$CLI_EXE" "$@" >"$out_f" 2>"$err_f"
  return $?
}

resolve_cli || exit 1

case "$SUBCMD" in
  exec)
    [ $# -gt 0 ] || { echo "exec requires CLI arguments" >&2; exit 2; }
    guard_exec_open_args "$@" || exit 2
    out_f="$TMPD/exec.out"
    err_f="$TMPD/exec.err"
    run_buffered "$out_f" "$err_f" "$@"
    rc=$?
    cat "$out_f"
    [ -s "$err_f" ] && cat "$err_f" >&2
    if [ "$rc" -ne 0 ]; then exit "$rc"; fi
    check_json_ok "$out_f" 0 || exit 1
    exit 0
    ;;

  invoke)
    SESS=""
    CODE_FILE=""
    ARGS_FILE=""
    FN_NAME=""
    EXT_UUID=""
    TIMEOUT_MS=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --session) shift; [ $# -gt 0 ] || { echo "Missing --session" >&2; exit 2; }; SESS="$1" ;;
        --file|--code-file) shift; [ $# -gt 0 ] || { echo "Missing --file" >&2; exit 2; }; CODE_FILE="$1" ;;
        --args-file) shift; [ $# -gt 0 ] || { echo "Missing --args-file" >&2; exit 2; }; ARGS_FILE="$1" ;;
        --fn) shift; [ $# -gt 0 ] || { echo "Missing --fn" >&2; exit 2; }; FN_NAME="$1" ;;
        --ext-uuid) shift; [ $# -gt 0 ] || { echo "Missing --ext-uuid" >&2; exit 2; }; EXT_UUID="$1" ;;
        --timeout) shift; [ $# -gt 0 ] || { echo "Missing --timeout" >&2; exit 2; }; TIMEOUT_MS="$1" ;;
        *) echo "Unknown invoke option: $1" >&2; exit 2 ;;
      esac
      shift
    done
    [ -n "$SESS" ] || { echo "invoke requires --session <id>" >&2; exit 2; }
    [ -n "$CODE_FILE" ] || { echo "invoke requires --file <script.js>" >&2; exit 2; }
    if [ "$CODE_FILE" != "-" ] && [ ! -f "$CODE_FILE" ]; then
      echo "Script file not found: $CODE_FILE" >&2; exit 2
    fi

    ARGS_JSON=""
    if [ -n "$ARGS_FILE" ]; then
      [ -f "$ARGS_FILE" ] || { echo "Args file not found: $ARGS_FILE" >&2; exit 2; }
      if command -v python3 >/dev/null 2>&1; then
        ARGS_JSON=$(python3 - "$ARGS_FILE" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as e:
    sys.stderr.write(f"Invalid JSON in --args-file: {e}\n")
    sys.exit(2)
if not isinstance(d, dict):
    sys.stderr.write("--args-file must contain a JSON object ({...}), not array/primitive\n")
    sys.exit(2)
out = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
if len(out.encode("utf-8")) > 24576:
    sys.stderr.write("--args-file exceeds 24 KiB inline CLI budget; read large payloads from disk inside JS instead\n")
    sys.exit(2)
print(out)
PY
) || exit 2
      else
        ARGS_JSON=$(tr -d '\r\n' < "$ARGS_FILE")
        case "$ARGS_JSON" in
          \{*\}) ;;
          *) echo "--args-file must contain a JSON object ({...})" >&2; exit 2 ;;
        esac
      fi
    fi

    cmd_args=("invoke" "--session" "$SESS" "--code-file" "$CODE_FILE")
    [ -n "$ARGS_JSON" ] && cmd_args+=("--args" "$ARGS_JSON")
    [ -n "$FN_NAME" ] && cmd_args+=("--fn" "$FN_NAME")
    [ -n "$EXT_UUID" ] && cmd_args+=("--ext-uuid" "$EXT_UUID")
    [ -n "$TIMEOUT_MS" ] && cmd_args+=("--timeout" "$TIMEOUT_MS")

    out_f="$TMPD/invoke.out"
    err_f="$TMPD/invoke.err"
    run_buffered "$out_f" "$err_f" ${cmd_args[@]+"${cmd_args[@]}"}
    rc=$?
    cat "$out_f"
    [ -s "$err_f" ] && cat "$err_f" >&2
    if [ "$rc" -ne 0 ]; then exit "$rc"; fi
    check_json_ok "$out_f" 0 || exit 1
    exit 0
    ;;

  validate)
    TARGET=""
    LENIENT=0
    NO_SCHEMA=0
    MAX_PROBLEMS=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --lenient) LENIENT=1 ;;
        --no-schema) NO_SCHEMA=1 ;;
        --max-problems) shift; [ $# -gt 0 ] || { echo "Missing --max-problems" >&2; exit 2; }; MAX_PROBLEMS="$1" ;;
        -*) echo "Unknown validate option: $1" >&2; exit 2 ;;
        *) [ -z "$TARGET" ] && TARGET="$1" || { echo "Unexpected extra argument: $1" >&2; exit 2; } ;;
      esac
      shift
    done
    [ -n "$TARGET" ] || { echo "validate requires <file-or-project-dir>" >&2; exit 2; }
    [ -e "$TARGET" ] || { echo "Path not found: $TARGET" >&2; exit 2; }

    case "$TARGET" in
      *.eprj3)
        if [ -f "$TARGET" ]; then
          echo "format validate expects V3 source streams (.esch2/.epcb2/.epan2/.ecfg/.evar), not a .eprj3 JSON manifest. Pass the project directory instead: $(dirname "$TARGET")" >&2
          exit 2
        fi
        ;;
    esac

    FILES_LIST="$TMPD/files.list"
    : > "$FILES_LIST"
    if [ -d "$TARGET" ]; then
      find "$TARGET" \
        \( -name '.git' -o -name 'tmp' -o -name 'node_modules' \) -prune -o \
        -type f \( -name '*.esch2' -o -name '*.epcb2' -o -name '*.epan2' -o -name '*.ecfg' -o -name '*.evar' \) -print \
        | sort > "$FILES_LIST"
    else
      printf '%s\n' "$TARGET" > "$FILES_LIST"
    fi

    CHECKED=0
    FAILED=0
    ITEMS_JSON="$TMPD/items.json"
    : > "$ITEMS_JSON"

    while IFS= read -r f; do
      [ -n "$f" ] || continue
      CHECKED=$((CHECKED + 1))
      v_args=("format" "validate" "--file" "$f")
      [ "$LENIENT" -eq 1 ] && v_args+=("--lenient" "true")
      [ "$NO_SCHEMA" -eq 1 ] && v_args+=("--no-schema" "true")
      [ -n "$MAX_PROBLEMS" ] && v_args+=("--max-problems" "$MAX_PROBLEMS")

      out_f="$TMPD/val_$CHECKED.out"
      err_f="$TMPD/val_$CHECKED.err"
      run_buffered "$out_f" "$err_f" ${v_args[@]+"${v_args[@]}"}
      rc=$?

      f_ok=false
      if [ "$rc" -eq 0 ] && check_json_ok "$out_f" 1; then
        f_ok=true
      else
        FAILED=$((FAILED + 1))
      fi

      raw_out=$(tr -d '\r' < "$out_f")
      raw_err=$(tr -d '\r' < "$err_f")
      if [ -n "$raw_out" ] && [ "$(printf '%s' "$raw_out" | awk '/[^[:space:]]/{gsub(/^[[:space:]]+/,""); print substr($0,1,1); exit}')" = "{" ]; then
        printf '{"file":%s,"ok":%s,"exitCode":%s,"response":%s}\n' \
          "$(json_string "$f")" "$f_ok" "$rc" "$raw_out" >> "$ITEMS_JSON"
      else
        printf '{"file":%s,"ok":%s,"exitCode":%s,"error":%s}\n' \
          "$(json_string "$f")" "$f_ok" "$rc" "$(json_string "${raw_err:-$raw_out}")" >> "$ITEMS_JSON"
      fi
    done < "$FILES_LIST"

    if [ "$CHECKED" -eq 0 ]; then
      printf '{"ok":false,"checked":0,"failed":0,"error":"No .esch2/.epcb2/.epan2/.ecfg/.evar files found under target","files":[]}\n'
      exit 1
    fi

    ALL_OK=true
    [ "$FAILED" -gt 0 ] && ALL_OK=false
    printf '{"ok":%s,"checked":%s,"failed":%s,"files":[' "$ALL_OK" "$CHECKED" "$FAILED"
    first=1
    while IFS= read -r item; do
      [ "$first" -eq 1 ] || printf ','
      first=0
      printf '%s' "$item"
    done < "$ITEMS_JSON"
    printf ']}\n'
    [ "$ALL_OK" = true ] && exit 0
    exit 1
    ;;

  cleanup-cli-sessions)
    DRY_RUN=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --dry-run) DRY_RUN=1 ;;
        *) echo "Unknown cleanup-cli-sessions option: $1" >&2; exit 2 ;;
      esac
      shift
    done

    out_f="$TMPD/sess.out"
    err_f="$TMPD/sess.err"
    run_buffered "$out_f" "$err_f" session list
    rc=$?
    if [ "$rc" -ne 0 ]; then
      echo "Failed to list sessions (exit $rc): $(cat "$err_f" "$out_f")" >&2
      exit 1
    fi

    # Fail-safe session classification: ONLY origin=="cli" && status!="closed".
    PLAN_FILE="$TMPD/plan.tsv"
    if command -v python3 >/dev/null 2>&1; then
      python3 - "$out_f" > "$PLAN_FILE" <<'PY' || { echo "Failed to parse session list JSON; refusing to close any session." >&2; exit 1; }
import json, sys
d = json.loads(open(sys.argv[1], encoding="utf-8", errors="replace").read().strip())
if d.get("ok") is not True or not isinstance(d.get("value"), list):
    sys.exit(1)
for s in d["value"]:
    if not isinstance(s, dict):
        continue
    sid = str(s.get("sessionId") or "")
    origin = str(s.get("origin") or "")
    status = str(s.get("status") or "")
    if not sid:
        continue
    if status == "closed":
        print(f"SKIP_CLOSED\t{sid}")
    elif origin == "user":
        print(f"SKIP_USER\t{sid}")
    elif origin == "cli":
        print(f"CLOSE\t{sid}")
    else:
        print(f"SKIP_UNKNOWN\t{sid}")
PY
    else
      # Pure awk fail-safe JSON object scanner for flat session objects
      awk '
        BEGIN { ok = 0; bad = 0 }
        { buf = buf $0 }
        END {
          if (buf !~ /"ok"[[:space:]]*:[[:space:]]*true/) exit 1
          s = buf
          while (match(s, /\{[^{}]*"sessionId"[^{}]*\}/)) {
            obj = substr(s, RSTART, RLENGTH)
            s = substr(s, RSTART + RLENGTH)
            sid = ""; orig = ""; st = ""
            if (match(obj, /"sessionId"[[:space:]]*:[[:space:]]*"[^"]+"/)) {
              sid = substr(obj, RSTART, RLENGTH); sub(/^.*:[[:space:]]*"/, "", sid); sub(/"$/, "", sid)
            }
            if (match(obj, /"origin"[[:space:]]*:[[:space:]]*"[^"]+"/)) {
              orig = substr(obj, RSTART, RLENGTH); sub(/^.*:[[:space:]]*"/, "", orig); sub(/"$/, "", orig)
            }
            if (match(obj, /"status"[[:space:]]*:[[:space:]]*"[^"]+"/)) {
              st = substr(obj, RSTART, RLENGTH); sub(/^.*:[[:space:]]*"/, "", st); sub(/"$/, "", st)
            }
            if (sid == "") continue
            if (st == "closed") print "SKIP_CLOSED\t" sid
            else if (orig == "user") print "SKIP_USER\t" sid
            else if (orig == "cli") print "CLOSE\t" sid
            else print "SKIP_UNKNOWN\t" sid
          }
        }
      ' "$out_f" > "$PLAN_FILE" || { echo "Failed to parse session list JSON; refusing to close any session." >&2; exit 1; }
    fi

    CLOSED_LIST="$TMPD/closed.list"
    ERR_LIST="$TMPD/err.list"
    : > "$CLOSED_LIST"; : > "$ERR_LIST"
    SKIP_USER=0; SKIP_CLOSED=0; HAD_ERR=0

    while IFS=$'\t' read -r action sid; do
      [ -n "$action" ] || continue
      case "$action" in
        SKIP_USER) SKIP_USER=$((SKIP_USER + 1)) ;;
        SKIP_CLOSED) SKIP_CLOSED=$((SKIP_CLOSED + 1)) ;;
        CLOSE)
          if [ "$DRY_RUN" -eq 1 ]; then
            printf '%s\n' "$sid" >> "$CLOSED_LIST"
          else
            c_out="$TMPD/close_$sid.out"
            c_err="$TMPD/close_$sid.err"
            run_buffered "$c_out" "$c_err" session close --session "$sid" --destroy
            c_rc=$?
            if [ "$c_rc" -eq 0 ] && check_json_ok "$c_out" 0; then
              printf '%s\n' "$sid" >> "$CLOSED_LIST"
            else
              HAD_ERR=1
              printf '%s: %s\n' "$sid" "$(tr -d '\r\n' < "$c_out") $(tr -d '\r\n' < "$c_err")" >> "$ERR_LIST"
            fi
          fi
          ;;
      esac
    done < "$PLAN_FILE"

    CLEAN_OK=true
    [ "$HAD_ERR" -ne 0 ] && CLEAN_OK=false
    printf '{"ok":%s,"dryRun":%s,"skippedUser":%s,"skippedClosed":%s,"closed":[' \
      "$CLEAN_OK" "$( [ "$DRY_RUN" -eq 1 ] && echo true || echo false )" "$SKIP_USER" "$SKIP_CLOSED"
    first=1
    while IFS= read -r cid; do
      [ -n "$cid" ] || continue
      [ "$first" -eq 1 ] || printf ','
      first=0
      json_string "$cid"
    done < "$CLOSED_LIST"
    printf '],"errors":['
    first=1
    while IFS= read -r er; do
      [ -n "$er" ] || continue
      [ "$first" -eq 1 ] || printf ','
      first=0
      json_string "$er"
    done < "$ERR_LIST"
    printf ']}\n'
    [ "$CLEAN_OK" = true ] && exit 0
    exit 1
    ;;

  *)
    echo "Unknown subcommand: $SUBCMD" >&2
    usage >&2
    exit 2
    ;;
esac
