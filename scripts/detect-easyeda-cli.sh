#!/usr/bin/env bash
# detect-easyeda-cli.sh
#
# Zero-dependency cross-platform detector for EasyEDA Pro (easyeda-pro) and
# JLCEDA Pro / 嘉立创EDA专业版 (lceda-pro) desktop CLI installations.
# Supports macOS (Bash 3.2+), Linux, WSL/WSLg, and Windows (Git Bash/MSYS2/Cygwin).
#
# Read-only: never installs, launches, or closes the editor.
# Exit codes: 0 = usable installation selected (or found under --no-probe),
#             1 = none found / all probes failed / requested edition missing,
#             2 = usage error.

set -u

PROBE_TIMEOUT=20
OUTPUT_MODE=json
PROBE=1
DOCTOR=0
MAX_PROBE=8
EDITION_FILTER=""
SCRIPT_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd -P)

usage() {
  cat <<'EOF'
Usage: bash detect-easyeda-cli.sh [options]

Options:
  --json                         Print JSON (default)
  --text                         Print a human-readable summary
  --no-probe                     Do not run `<exe> --help` (faster; uses plist/version file)
  --doctor                       Also probe bridge (`doctor`), `mode query`, and active sessions
  --edition <mainland|intl>      Restrict to one edition (mainland|lceda-pro|international|easyeda-pro)
  --timeout SEC                  Per-probe timeout in seconds (>= 1, default: 20)
  -h, --help                     Show this help

Environment:
  EASYEDA_CLI_PATH               Explicit executable path override (fail-fast if invalid)

Exit codes: 0 = installation selected, 1 = none usable, 2 = usage error.
EOF
}

normalize_edition_filter() {
  local raw
  raw=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$raw" in
    mainland|cn|zh|lceda|lceda-pro) printf 'lceda-pro' ;;
    international|intl|overseas|en|easyeda|easyeda-pro) printf 'easyeda-pro' ;;
    *) return 1 ;;
  esac
}

while [ $# -gt 0 ]; do
  case "$1" in
    --json) OUTPUT_MODE=json ;;
    --text) OUTPUT_MODE=text ;;
    --no-probe) PROBE=0 ;;
    --doctor) DOCTOR=1 ;;
    --edition)
      shift
      [ $# -gt 0 ] || { echo "Missing value for --edition" >&2; exit 2; }
      EDITION_FILTER=$(normalize_edition_filter "$1") || {
        echo "Invalid --edition value: $1 (use mainland|international|lceda-pro|easyeda-pro)" >&2
        exit 2
      }
      ;;
    --edition=*)
      EDITION_FILTER=$(normalize_edition_filter "${1#*=}") || {
        echo "Invalid --edition value: ${1#*=}" >&2
        exit 2
      }
      ;;
    --timeout)
      shift
      [ $# -gt 0 ] || { echo "Missing value for --timeout" >&2; exit 2; }
      PROBE_TIMEOUT="$1"
      ;;
    --timeout=*) PROBE_TIMEOUT="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

case "$PROBE_TIMEOUT" in
  ''|*[!0-9]*)
    echo "Invalid --timeout value: $PROBE_TIMEOUT" >&2
    exit 2
    ;;
esac
if [ "$PROBE_TIMEOUT" -lt 1 ]; then
  echo "Invalid --timeout value: $PROBE_TIMEOUT (must be >= 1)" >&2
  exit 2
fi

TMPD=$(mktemp -d 2>/dev/null || mktemp -d -t easyeda-detect)
trap 'rm -rf "$TMPD"' EXIT INT TERM
RECORDS="$TMPD/records"
SEEN_KEYS="$TMPD/seen_keys"
RESULTS="$TMPD/results"
WARNINGS="$TMPD/warnings"
LAYOUT_ISSUES="$TMPD/layout_issues"
ALLOWED_ROOTS="$TMPD/allowed_roots"
: > "$RECORDS"
: > "$SEEN_KEYS"
: > "$RESULTS"
: > "$WARNINGS"
: > "$LAYOUT_ISSUES"
: > "$ALLOWED_ROOTS"

# ----------------------------------------------------------------- basics ---

OS=unknown
case "$(uname -s 2>/dev/null || echo unknown)" in
  Linux*) OS=linux ;;
  Darwin*) OS=macos ;;
  MINGW*|MSYS*|CYGWIN*) OS=windows ;;
esac

WSL=0
if [ "$OS" = linux ] && [ -r /proc/version ] && grep -qi microsoft /proc/version 2>/dev/null; then
  WSL=1
fi

ARCH=$(uname -m 2>/dev/null || echo unknown)
case "$ARCH" in
  x86_64|amd64|AMD64) ARCH=x64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  i386|i686) ARCH=x86 ;;
esac

now_utc() { date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo ""; }
lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
base_name() { printf '%s' "$1" | sed 's:.*/::'; }

to_posix() {
  if [ "$OS" = windows ] && command -v cygpath >/dev/null 2>&1; then
    cygpath -u "$1" 2>/dev/null || printf '%s' "$1"
  elif [ "$WSL" = 1 ] && command -v wslpath >/dev/null 2>&1; then
    wslpath -u "$1" 2>/dev/null || printf '%s' "$1"
  else
    printf '%s' "$1"
  fi
}

to_output() {
  if [ "$OS" = windows ] && command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1" 2>/dev/null || printf '%s' "$1"
  else
    printf '%s' "$1" | sed 's:\\:/:g'
  fi
}

canon() {
  if command -v realpath >/dev/null 2>&1; then
    local rp
    rp=$(realpath "$1" 2>/dev/null) && { printf '%s' "$rp"; return 0; }
  fi
  if command -v perl >/dev/null 2>&1; then
    local pp
    pp=$(perl -MCwd=abs_path -e 'my $p=abs_path($ARGV[0]); print $p if defined $p' "$1" 2>/dev/null)
    [ -n "$pp" ] && { printf '%s' "$pp"; return 0; }
  fi
  local d b
  d=$(cd "$(dirname "$1")" 2>/dev/null && pwd -P) || return 1
  b=$(basename "$1")
  printf '%s/%s' "$d" "$b"
}

resolve_exe() {
  local p="$1"
  if [ "$OS" = windows ] && [ -e "$p.exe" ] && [ ! -d "$p.exe" ]; then
    printf '%s' "$p.exe"; return 0
  fi
  if [ -e "$p" ] && [ ! -d "$p" ]; then
    printf '%s' "$p"; return 0
  fi
  if [ -e "$p.exe" ] && [ ! -d "$p.exe" ]; then
    printf '%s' "$p.exe"; return 0
  fi
  return 1
}

# RFC-8259 compliant JSON string escaper in pure POSIX awk (handles control chars < 0x20).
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
      n = length($0)
      out = ""
      for (i = 1; i <= n; i++) {
        ch = substr($0, i, 1)
        out = out (ch in esc ? esc[ch] : ch)
      }
      printf "%s", out
    }
  '
}

json_string() { printf '"%s"' "$(json_escape "$1")"; }
sanitize_field() { printf '%s' "$1" | tr '\t\n\r\037' '    '; }
warn() { printf '%s\n' "$1" >> "$WARNINGS"; }

# Reliable timeout runner across GNU Linux, macOS (Perl fork/waitpid), and pure Bash fallback.
run_with_timeout() {
  local secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
    return $?
  fi
  if command -v gtimeout >/dev/null 2>&1; then
    gtimeout "$secs" "$@"
    return $?
  fi
  if command -v perl >/dev/null 2>&1; then
    perl -e '
      my $secs = shift @ARGV;
      my $pid = fork();
      die "fork failed: $!" unless defined $pid;
      if ($pid == 0) { exec @ARGV; exit 127; }
      my $timed_out = 0;
      local $SIG{ALRM} = sub {
        $timed_out = 1;
        kill "TERM", $pid;
        select(undef, undef, undef, 0.8);
        kill "KILL", $pid;
      };
      alarm($secs);
      waitpid($pid, 0);
      my $status = $?;
      alarm(0);
      exit 124 if $timed_out;
      exit(($status & 127) ? (128 + ($status & 127)) : ($status >> 8));
    ' "$secs" "$@"
    return $?
  fi

  "$@" &
  local pid=$!
  (
    spid=""
    trap 'if [ -n "$spid" ]; then kill "$spid" 2>/dev/null; fi; exit 0' TERM INT
    sleep "$secs" &
    spid=$!
    wait "$spid" 2>/dev/null
    kill -TERM "$pid" 2>/dev/null
    sleep 1
    kill -KILL "$pid" 2>/dev/null
  ) </dev/null >/dev/null 2>&1 &
  local watcher=$!
  wait "$pid"
  local rc=$?
  kill -TERM "$watcher" 2>/dev/null || true
  wait "$watcher" 2>/dev/null || true
  return $rc
}

# ----------------------------------------------------------- skill layout ---

SKILL_ROOT=$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd -P)
SKILL_LAYOUT_OK=true
if [ ! -f "$SKILL_ROOT/SKILL.md" ]; then
  SKILL_LAYOUT_OK=false
  printf 'SKILL.md not found directly inside %s\n' "$(to_output "$SKILL_ROOT")" >> "$LAYOUT_ISSUES"
  for nested in "$SKILL_ROOT"/*/SKILL.md; do
    if [ -f "$nested" ]; then
      printf 'Found nested SKILL.md at %s (flatten the extra folder layer)\n' "$(to_output "$nested")" >> "$LAYOUT_ISSUES"
      break
    fi
  done
fi
case "$(base_name "$SKILL_ROOT")" in
  easyeda-cli-skill-main|easyeda-cli-skill-master)
    SKILL_LAYOUT_OK=false
    printf 'Skill folder is still named "%s"; rename it to "easyeda-cli"\n' "$(base_name "$SKILL_ROOT")" >> "$LAYOUT_ISSUES"
    ;;
esac

# -------------------------------------------------------------- discovery ---

classify_exe() {
  local b
  b=$(lower "$(base_name "$1")")
  b=${b%.exe}
  case "$b" in
    lceda-pro) printf 'lceda-pro' ;;
    easyeda-pro) printf 'easyeda-pro' ;;
  esac
}

classify_appimage() {
  local b
  b=$(lower "$(base_name "$1")")
  case "$b" in
    *unins*|*server*|*sim*) return 0 ;;
  esac
  b=${b%.appimage}
  case "$b" in
    lceda-pro|lceda-pro[-_.]*) printf 'lceda-pro' ;;
    easyeda-pro|easyeda-pro[-_.]*) printf 'easyeda-pro' ;;
  esac
}

dist_edition() {
  case "$1" in
    lceda-pro) printf 'mainland' ;;
    easyeda-pro) printf 'international' ;;
    *) printf 'unknown' ;;
  esac
}

dist_product() {
  case "$1" in
    lceda-pro) printf 'JLCEDA Pro' ;;
    easyeda-pro) printf 'EasyEDA Pro' ;;
    *) printf 'EasyEDA Pro' ;;
  esac
}

# File identity key: dev:inode (when reliable and non-zero) else canonical path.
dedupe_key() {
  local p="$1" key=""
  if [ "$OS" = macos ]; then
    key=$(stat -L -f '%d:%i' "$p" 2>/dev/null || true)
  elif [ "$OS" = linux ]; then
    key=$(stat -L -c '%d:%i' "$p" 2>/dev/null || true)
  fi
  case "$key" in
    *[!0-9:]*|''|*:0) key="" ;;
  esac
  if [ -n "$key" ] && [ "$OS" != windows ]; then
    printf 'ino:%s' "$key"
    return 0
  fi
  if [ "$OS" = windows ] || [ "$OS" = macos ]; then
    printf 'path:%s' "$(lower "$p")"
  elif [ "$WSL" = 1 ]; then
    case "$p" in
      /mnt/[A-Za-z]/*) printf 'path:%s' "$(lower "$p")" ;;
      *) printf 'path:%s' "$p" ;;
    esac
  else
    printf 'path:%s' "$p"
  fi
}

add_candidate() { # source, path, [distribution]
  local src="$1" raw="$2" dist="${3:-}" p base key
  [ -n "$raw" ] || return 0
  raw=$(printf '%s' "$raw" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//')
  [ -n "$raw" ] || return 0
  p=$(resolve_exe "$raw") || return 0
  base=$(lower "$(base_name "$p")")
  case "$base" in
    unins*|*uninstall*|*server*|*sim.exe) return 0 ;;
  esac
  if [ -z "$dist" ]; then
    dist=$(classify_exe "$p")
  fi
  [ -n "$dist" ] || return 0
  p=$(canon "$p") || p="$p"
  key=$(dedupe_key "$p")
  if grep -Fxq "$key" "$SEEN_KEYS" 2>/dev/null; then
    return 0
  fi
  printf '%s\n' "$key" >> "$SEEN_KEYS"
  printf '%s\t%s\t%s\n' "$src" "$p" "$dist" >> "$RECORDS"
}

add_win_registry_dir() { # src, win_path
  local src="$1" raw="$2" dir_posix exe
  [ -n "$raw" ] || return 0
  raw=$(printf '%s' "$raw" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//')
  # Strip trailing ",0" icon index or arguments after .exe
  raw=$(printf '%s' "$raw" | sed -E 's/,[0-9]+$//; s/\.exe[[:space:]].*$/.exe/i')
  case "$(lower "$raw")" in
    *.exe) raw=$(printf '%s' "$raw" | sed -E 's:[\\/][^\\/]+$::') ;;
  esac
  [ -n "$raw" ] || return 0
  dir_posix=$(to_posix "$raw")
  for exe in lceda-pro easyeda-pro; do
    add_candidate "$src" "$dir_posix/$exe.exe"
  done
}

scan_win_registry() { # src
  local src="$1" reg_bin="reg.exe" hive out line val
  command -v "$reg_bin" >/dev/null 2>&1 || return 0
  for hive in \
    'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall' \
    'HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall' \
    'HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'; do
    if [ "$WSL" = 1 ]; then
      out=$(cd /mnt/c 2>/dev/null && run_with_timeout 6 "$reg_bin" query "$hive" /s /f "eda-pro" 2>/dev/null || true)
    else
      out=$(MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' run_with_timeout 6 "$reg_bin" query "$hive" /s /f "eda-pro" 2>/dev/null || true)
    fi
    [ -n "$out" ] || continue
    while IFS= read -r line; do
      line=$(printf '%s' "$line" | tr -d '\r')
      case "$line" in
        *InstallLocation*REG_*|*DisplayIcon*REG_*|*UninstallString*REG_*)
          val=$(printf '%s' "$line" | sed -E 's/^[[:space:]]*(InstallLocation|DisplayIcon|UninstallString)[[:space:]]+REG_[A-Z_]+[[:space:]]+//')
          add_win_registry_dir "$src" "$val"
          ;;
      esac
    done <<EOF
$out
EOF
  done
}

scan_macos_app() { # app_path, src
  local app="$1" src="$2" plist exe_name al exe
  [ -d "$app" ] || return 0
  case "$app" in
    */.Trash/*|/Volumes/*) return 0 ;;
  esac
  plist="$app/Contents/Info.plist"
  exe_name=""
  if command -v plutil >/dev/null 2>&1 && [ -f "$plist" ]; then
    exe_name=$(plutil -extract CFBundleExecutable raw -o - "$plist" 2>/dev/null || true)
  fi
  if [ -z "$exe_name" ] && command -v defaults >/dev/null 2>&1 && [ -f "$plist" ]; then
    exe_name=$(defaults read "$app/Contents/Info" CFBundleExecutable 2>/dev/null || true)
  fi
  al=$(lower "$(base_name "$app")")
  case "$al" in
    *lceda*pro*|*easyeda*pro*|*jlc*pro*) ;;
    *)
      [ -n "$(classify_exe "$exe_name")" ] || return 0
      ;;
  esac
  if [ -n "$exe_name" ]; then
    add_candidate "$src" "$app/Contents/MacOS/$exe_name"
  fi
  for exe in lceda-pro easyeda-pro; do
    add_candidate "$src" "$app/Contents/MacOS/$exe"
  done
}

# Explicit override via EASYEDA_CLI_PATH (fail-fast: skip general discovery).
OVERRIDE_USED=0
if [ -n "${EASYEDA_CLI_PATH:-}" ]; then
  OVERRIDE_USED=1
  override_p=$(to_posix "$EASYEDA_CLI_PATH")
  override_dist=$(classify_exe "$override_p")
  if [ -z "$override_dist" ]; then
    override_dist=$(classify_appimage "$override_p")
  fi
  if [ -n "$override_dist" ]; then
    add_candidate "env" "$override_p" "$override_dist"
  else
    warn "EASYEDA_CLI_PATH ('$EASYEDA_CLI_PATH') does not name an EasyEDA Pro / JLCEDA Pro executable (lceda-pro / easyeda-pro)."
  fi
fi

if [ "$OVERRIDE_USED" -eq 0 ]; then
  # 1) All PATH entries (use type -aP to avoid broken entry shadowing a working one).
  path_cmds="lceda-pro easyeda-pro"
  if [ "$WSL" = 1 ]; then
    path_cmds="$path_cmds lceda-pro.exe easyeda-pro.exe"
  fi
  for cmd in $path_cmds; do
    hits=$(type -aP "$cmd" 2>/dev/null || true)
    [ -n "$hits" ] || continue
    while IFS= read -r hit; do
      [ -n "$hit" ] || continue
      case "$hit" in
        /*|[A-Za-z]:[\\/]*)
          if [ "$WSL" = 1 ] && [ "${hit%.exe}" != "$hit" ]; then
            add_candidate "wsl-path" "$hit"
          else
            add_candidate "path" "$hit"
          fi
          ;;
      esac
    done <<EOF
$hits
EOF
  done

  # 2) Windows (Git Bash / MSYS2 / Cygwin)
  if [ "$OS" = windows ]; then
    PF=$(printenv ProgramFiles 2>/dev/null || true)
    [ -n "$PF" ] || PF='C:\Program Files'
    PF86=$(printenv 'ProgramFiles(x86)' 2>/dev/null || true)
    PFW64=$(printenv ProgramW6432 2>/dev/null || true)
    PF_X=$(to_posix "$PF")
    PF86_X=""; [ -n "$PF86" ] && PF86_X=$(to_posix "$PF86")
    PFW64_X=""; [ -n "$PFW64" ] && PFW64_X=$(to_posix "$PFW64")

    LOCALAPPDATA_X=""
    if [ -n "${LOCALAPPDATA:-}" ]; then
      LOCALAPPDATA_X=$(to_posix "$LOCALAPPDATA")
    elif [ -n "${USERPROFILE:-}" ]; then
      LOCALAPPDATA_X="$(to_posix "$USERPROFILE")/AppData/Local"
    fi

    for root in "$PF_X" "$PF86_X" "$PFW64_X"; do
      [ -n "$root" ] || continue
      for exe in lceda-pro easyeda-pro; do
        add_candidate "known-dir" "$root/$exe/$exe.exe"
        add_candidate "known-dir" "$root/JLCEDA Pro/$exe.exe"
        add_candidate "known-dir" "$root/EasyEDA Pro/$exe.exe"
      done
    done
    if [ -n "$LOCALAPPDATA_X" ]; then
      for exe in lceda-pro easyeda-pro; do
        add_candidate "known-dir" "$LOCALAPPDATA_X/Programs/$exe/$exe.exe"
        add_candidate "known-dir" "$LOCALAPPDATA_X/Programs/JLCEDA Pro/$exe.exe"
        add_candidate "known-dir" "$LOCALAPPDATA_X/Programs/EasyEDA Pro/$exe.exe"
      done
    fi
    scan_win_registry "registry"
  fi

  # 3) macOS
  if [ "$OS" = macos ]; then
    for base in "/Applications" "$HOME/Applications"; do
      [ -d "$base" ] || continue
      for app in "$base"/*.app "$base"/*/*.app; do
        [ -d "$app" ] || continue
        scan_macos_app "$app" "app-bundle"
      done
    done
    for p in \
      /usr/local/bin/lceda-pro /usr/local/bin/easyeda-pro \
      /opt/homebrew/bin/lceda-pro /opt/homebrew/bin/easyeda-pro \
      "$HOME/.local/bin/lceda-pro" "$HOME/.local/bin/easyeda-pro"; do
      add_candidate "known-dir" "$p"
    done
    if command -v mdfind >/dev/null 2>&1; then
      md_hits=$(run_with_timeout 5 mdfind "kMDItemContentType == 'com.apple.application-bundle' && (kMDItemCFBundleIdentifier == '*easyeda*' || kMDItemCFBundleIdentifier == '*lceda*')" 2>/dev/null || true)
      while IFS= read -r app; do
        [ -n "$app" ] && scan_macos_app "$app" "spotlight"
      done <<EOF
$md_hits
EOF
    fi
    ps_hits=$(ps -axo comm= 2>/dev/null | grep -iE '(lceda-pro|easyeda-pro)$' || true)
    while IFS= read -r proc_exe; do
      [ -n "$proc_exe" ] && add_candidate "running-proc" "$proc_exe"
    done <<EOF
$ps_hits
EOF
  fi

  # 4) Linux (including native installs inside WSL2/WSLg)
  if [ "$OS" = linux ]; then
    for p in \
      /opt/lceda-pro/lceda-pro /opt/easyeda-pro/easyeda-pro \
      "/opt/JLCEDA Pro/lceda-pro" "/opt/EasyEDA Pro/easyeda-pro" \
      /usr/lib/lceda-pro/lceda-pro /usr/lib/easyeda-pro/easyeda-pro \
      /usr/bin/lceda-pro /usr/bin/easyeda-pro \
      /usr/local/bin/lceda-pro /usr/local/bin/easyeda-pro \
      "$HOME/.local/bin/lceda-pro" "$HOME/.local/bin/easyeda-pro"; do
      add_candidate "known-dir" "$p"
    done

    # Parse .desktop Exec/TryExec safely (preserves quoted paths containing spaces).
    for d in "$HOME/.local/share/applications" /usr/share/applications /usr/local/share/applications; do
      [ -d "$d" ] || continue
      for f in "$d"/*.desktop; do
        [ -f "$f" ] || continue
        line=$(grep -m1 -iE '^(Exec|TryExec)[[:space:]]*=' "$f" 2>/dev/null || true)
        [ -n "$line" ] || continue
        case "$(lower "$line")" in
          *lceda-pro*|*easyeda-pro*) ;;
          *) continue ;;
        esac
        cmd=$(printf '%s' "${line#*=}" | awk '
          {
            s = $0
            sub(/^[[:space:]]+/, "", s)
            while (s ~ /^(env[[:space:]]+|[A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)/) {
              sub(/^(env[[:space:]]+|[A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)/, "", s)
            }
            if (substr(s, 1, 1) == "\"") {
              s = substr(s, 2)
              idx = index(s, "\"")
              if (idx > 0) s = substr(s, 1, idx - 1)
            } else if (substr(s, 1, 1) == "\x27") {
              s = substr(s, 2)
              idx = index(s, "\x27")
              if (idx > 0) s = substr(s, 1, idx - 1)
            } else {
              sub(/[[:space:]].*$/, "", s)
            }
            print s
          }
        ')
        [ -n "$cmd" ] || continue
        case "$cmd" in
          /*) add_candidate "desktop-file" "$cmd" ;;
          *)
            hp=$(command -v "$cmd" 2>/dev/null || true)
            [ -n "$hp" ] && add_candidate "desktop-file" "$hp"
            ;;
        esac
      done
    done

    for d in "$HOME/Applications" "$HOME/Downloads" "$HOME/Desktop" /opt; do
      [ -d "$d" ] || continue
      for f in \
        "$d"/*lceda*.AppImage "$d"/*Lceda*.AppImage "$d"/*LCEDA*.AppImage \
        "$d"/*easyeda*.AppImage "$d"/*EasyEDA*.AppImage; do
        [ -f "$f" ] || continue
        dist=$(classify_appimage "$f")
        [ -n "$dist" ] && add_candidate "appimage" "$f" "$dist"
      done
    done
  fi

  # 5) WSL Windows interop discovery
  if [ "$WSL" = 1 ]; then
    for root in "/mnt/c/Program Files" "/mnt/c/Program Files (x86)"; do
      [ -d "$root" ] || continue
      for exe in lceda-pro easyeda-pro; do
        add_candidate "wsl-windows" "$root/$exe/$exe.exe"
        add_candidate "wsl-windows" "$root/JLCEDA Pro/$exe.exe"
        add_candidate "wsl-windows" "$root/EasyEDA Pro/$exe.exe"
      done
    done
    win_local=""
    if command -v cmd.exe >/dev/null 2>&1; then
      win_local=$( (cd /mnt/c 2>/dev/null && run_with_timeout 5 cmd.exe /c "echo %LOCALAPPDATA%") 2>/dev/null | tr -d '\r' | tail -n 1 || true )
    fi
    if [ -n "$win_local" ] && [ "$win_local" != "%LOCALAPPDATA%" ]; then
      win_local_x=$(to_posix "$win_local")
      for exe in lceda-pro easyeda-pro; do
        add_candidate "wsl-windows" "$win_local_x/Programs/$exe/$exe.exe"
        add_candidate "wsl-windows" "$win_local_x/Programs/JLCEDA Pro/$exe.exe"
        add_candidate "wsl-windows" "$win_local_x/Programs/EasyEDA Pro/$exe.exe"
      done
    elif [ -n "${USER:-}" ]; then
      for exe in lceda-pro easyeda-pro; do
        add_candidate "wsl-windows" "/mnt/c/Users/${USER}/AppData/Local/Programs/$exe/$exe.exe"
        add_candidate "wsl-windows" "/mnt/c/Users/${USER}/AppData/Local/Programs/JLCEDA Pro/$exe.exe"
        add_candidate "wsl-windows" "/mnt/c/Users/${USER}/AppData/Local/Programs/EasyEDA Pro/$exe.exe"
      done
    fi
    scan_win_registry "wsl-registry"
  fi
fi

# ---------------------------------------------------------------- probing ---

extract_semver() {
  # Strictly extract major.minor.patch; ignore trailing git commit hashes!
  printf '%s' "$1" | awk '
    {
      if (match($0, /[vV]?[0-9]+\.[0-9]+\.[0-9]+/)) {
        s = substr($0, RSTART, RLENGTH)
        sub(/^[vV]/, "", s)
        print s
      }
    }
  '
}

semver_ge() { # semver_ge <ver> <target_major.minor.patch>
  local v="$1" t="$2"
  [ -n "$v" ] || return 1
  awk -v a="$v" -v b="$t" 'BEGIN {
    na = split(a, A, /\./)
    nb = split(b, B, /\./)
    for (i = 1; i <= 3; i++) {
      x = (i <= na ? A[i] + 0 : 0)
      y = (i <= nb ? B[i] + 0 : 0)
      if (x > y) exit 0
      if (x < y) exit 1
    }
    exit 0
  }'
}

semver_gt() { # exit 0 when $1 > $2 (strict major.minor.patch only)
  local a="$1" b="$2"
  [ -n "$a" ] || return 1
  [ -n "$b" ] || return 0
  awk -v a="$a" -v b="$b" 'BEGIN {
    na = split(a, A, /\./)
    nb = split(b, B, /\./)
    for (i = 1; i <= 3; i++) {
      x = (i <= na ? A[i] + 0 : 0)
      y = (i <= nb ? B[i] + 0 : 0)
      if (x > y) exit 0
      if (x < y) exit 1
    }
    exit 1
  }'
}

read_build_id() {
  local f="$(dirname "$1")/version"
  [ -f "$f" ] && head -n 1 "$f" 2>/dev/null | tr -d '\r'
}

read_macos_plist_version() {
  local exe="$1" plist=""
  case "$exe" in
    *.app/Contents/MacOS/*) plist="${exe%%/Contents/MacOS/*}/Contents/Info.plist" ;;
    *) return 0 ;;
  esac
  [ -f "$plist" ] || return 0
  if command -v plutil >/dev/null 2>&1; then
    plutil -extract CFBundleShortVersionString raw -o - "$plist" 2>/dev/null || true
  elif command -v defaults >/dev/null 2>&1; then
    defaults read "${plist%.plist}" CFBundleShortVersionString 2>/dev/null || true
  fi
}

PROBE_RC=0
PROBE_HEADER=""
PROBE_VERSION=""
PROBE_OK=0
PROBE_ERR=""

probe_exe() {
  local exe="$1" out header
  PROBE_RC=0; PROBE_HEADER=""; PROBE_VERSION=""; PROBE_OK=0; PROBE_ERR=""
  out=$(run_with_timeout "$PROBE_TIMEOUT" "$exe" --help 2>&1)
  PROBE_RC=$?
  out=$(printf '%s' "$out" | tr -d '\r')
  if [ "$PROBE_RC" -eq 0 ] && printf '%s\n' "$out" | grep -qE '^(Usage:|Commands:)'; then
    PROBE_OK=1
    header=$(printf '%s\n' "$out" | sed -n '1,12p' | grep -m1 -E '(JLCEDA|EasyEDA|EASYEDA)[^0-9]*[vV]?[0-9]' || true)
    [ -n "$header" ] || header=$(printf '%s\n' "$out" | sed -n '/[^[:space:]]/{p;q;}')
    header=$(printf '%s' "$header" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    PROBE_HEADER="$header"
    PROBE_VERSION=$(printf '%s' "$PROBE_HEADER" | sed -E 's/^.*[[:space:]]+[vV]?([0-9][0-9A-Za-z._-]*)$/\1/')
    [ "$PROBE_VERSION" = "$PROBE_HEADER" ] && PROBE_VERSION=""
  elif [ "$PROBE_RC" -eq 124 ]; then
    PROBE_ERR="probe timed out after ${PROBE_TIMEOUT}s"
  else
    PROBE_ERR=$(printf '%s\n' "$out" | sed -n '/[^[:space:]]/{p;q;}')
    [ -n "$PROBE_ERR" ] || PROBE_ERR="probe failed (exit $PROBE_RC)"
  fi
}

TOTAL=0
PROBED=0
USABLE_COUNT=0
BEST_PATH_LINE=""
BEST_ANY_LINE=""
SEEN_DISTS_PROBED=" "
SEEN_DISTS_ALL=" "
HAD_WSL_WINDOWS=0
ANY_NOT_ON_PATH=0
ANY_OLD=0

while IFS=$'\t' read -r src exe dist; do
  [ -n "$exe" ] || continue
  if [ -n "$EDITION_FILTER" ] && [ "$dist" != "$EDITION_FILTER" ]; then
    continue
  fi
  TOTAL=$((TOTAL + 1))
  case "$src" in
    wsl-*) HAD_WSL_WINDOWS=1 ;;
  esac

  on_path=false
  case "$src" in
    path|wsl-path) on_path=true ;;
  esac

  cli_ok=unknown
  version=""
  semver=""
  build_id=$(read_build_id "$exe")
  version_source="unknown"
  header=""
  err=""

  if [ "$PROBE" -eq 1 ] && [ "$PROBED" -lt "$MAX_PROBE" ]; then
    PROBED=$((PROBED + 1))
    probe_exe "$exe"
    if [ "$PROBE_OK" -eq 1 ]; then
      cli_ok=true
      USABLE_COUNT=$((USABLE_COUNT + 1))
      version="$PROBE_VERSION"
      header="$PROBE_HEADER"
      [ -n "$version" ] && version_source="help"
    else
      cli_ok=false
      err="$PROBE_ERR"
    fi
  elif [ "$PROBE" -eq 1 ]; then
    err="skipped probe (too many candidates)"
  fi

  if [ -z "$version" ] && [ "$OS" = macos ]; then
    plist_v=$(read_macos_plist_version "$exe")
    if [ -n "$plist_v" ]; then
      version="$plist_v"
      version_source="info-plist"
    fi
  fi
  if [ -z "$version" ] && [ -n "$build_id" ]; then
    version_source="version-file-only"
  fi
  semver=$(extract_semver "$version")

  case "$SEEN_DISTS_ALL" in
    *" $dist "*) ;;
    *) SEEN_DISTS_ALL="$SEEN_DISTS_ALL$dist " ;;
  esac
  if [ "$cli_ok" = true ]; then
    case "$SEEN_DISTS_PROBED" in
      *" $dist "*) ;;
      *) SEEN_DISTS_PROBED="$SEEN_DISTS_PROBED$dist " ;;
    esac
  fi

  s_src=$(sanitize_field "$src")
  s_exe=$(sanitize_field "$exe")
  s_dist=$(sanitize_field "$dist")
  s_ver=$(sanitize_field "$version")
  s_sem=$(sanitize_field "$semver")
  s_bld=$(sanitize_field "$build_id")
  s_vsrc=$(sanitize_field "$version_source")
  s_hdr=$(sanitize_field "$header")
  s_err=$(sanitize_field "$err")

  row=$(printf '%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s' \
    "$s_src" "$s_exe" "$s_dist" "$on_path" "$cli_ok" "$s_ver" "$s_bld" "$s_vsrc" "$s_hdr" "$s_err" "$s_sem")
  printf '%s\n' "$row" >> "$RESULTS"

  [ "$on_path" = false ] && ANY_NOT_ON_PATH=1
  if [ "$cli_ok" = true ] && [ -n "$semver" ] && ! semver_ge "$semver" "4.1.70"; then
    ANY_OLD=1
  fi

  # Rank candidates: cliCapable=true > higher semver (strict 3-part).
  if [ -z "$BEST_ANY_LINE" ]; then
    BEST_ANY_LINE="$row"
  else
    old_cli=$(printf '%s' "$BEST_ANY_LINE" | awk -F'\037' '{ print $5 }')
    old_sem=$(printf '%s' "$BEST_ANY_LINE" | awk -F'\037' '{ print $11 }')
    if [ "$cli_ok" = true ] && [ "$old_cli" != true ]; then
      BEST_ANY_LINE="$row"
    elif [ "$cli_ok" = "$old_cli" ] && semver_gt "$semver" "$old_sem"; then
      BEST_ANY_LINE="$row"
    fi
  fi

  if [ "$on_path" = true ]; then
    if [ -z "$BEST_PATH_LINE" ]; then
      BEST_PATH_LINE="$row"
    else
      old_cli=$(printf '%s' "$BEST_PATH_LINE" | awk -F'\037' '{ print $5 }')
      old_sem=$(printf '%s' "$BEST_PATH_LINE" | awk -F'\037' '{ print $11 }')
      if [ "$cli_ok" = true ] && [ "$old_cli" != true ]; then
        BEST_PATH_LINE="$row"
      elif [ "$cli_ok" = "$old_cli" ] && semver_gt "$semver" "$old_sem"; then
        BEST_PATH_LINE="$row"
      fi
    fi
  fi
done < "$RECORDS"

SELECTED_LINE=""
SELECTED_REASON=""
BEST_PATH_CLI=""
BEST_ANY_CLI=""
[ -n "$BEST_PATH_LINE" ] && BEST_PATH_CLI=$(printf '%s' "$BEST_PATH_LINE" | awk -F'\037' '{ print $5 }')
[ -n "$BEST_ANY_LINE" ] && BEST_ANY_CLI=$(printf '%s' "$BEST_ANY_LINE" | awk -F'\037' '{ print $5 }')

PATH_FALLBACK=0
if [ -n "$BEST_PATH_LINE" ] && [ "$BEST_PATH_CLI" = false ] && [ "$BEST_ANY_CLI" = true ]; then
  PATH_FALLBACK=1
fi

OK=false
if [ "$PROBE" -eq 1 ]; then
  if [ "$USABLE_COUNT" -gt 0 ]; then
    OK=true
    if [ -n "$BEST_PATH_LINE" ] && [ "$PATH_FALLBACK" -eq 0 ] && [ "$BEST_PATH_CLI" = true ]; then
      SELECTED_LINE="$BEST_PATH_LINE"
      SELECTED_REASON="on PATH"
    else
      SELECTED_LINE="$BEST_ANY_LINE"
      if [ "$OVERRIDE_USED" -eq 1 ]; then
        SELECTED_REASON="EASYEDA_CLI_PATH override"
      else
        SELECTED_REASON="highest version (not on PATH)"
      fi
    fi
  elif [ "$TOTAL" -gt 0 ]; then
    SELECTED_REASON="none (all probes failed)"
  fi
else
  # --no-probe: select without claiming version-probed superiority
  if [ "$TOTAL" -gt 0 ]; then
    OK=true
    if [ -n "$BEST_PATH_LINE" ]; then
      SELECTED_LINE="$BEST_PATH_LINE"
      SELECTED_REASON="on PATH (not probed)"
    else
      SELECTED_LINE="$BEST_ANY_LINE"
      if [ "$OVERRIDE_USED" -eq 1 ]; then
        SELECTED_REASON="EASYEDA_CLI_PATH override (not probed)"
      else
        SELECTED_REASON="first candidate (not probed)"
      fi
    fi
  fi
fi

AMBIGUOUS=false
if [ "$PROBE" -eq 1 ]; then
  DIST_COUNT=$(printf '%s' "$SEEN_DISTS_PROBED" | wc -w | tr -d ' ')
else
  DIST_COUNT=$(printf '%s' "$SEEN_DISTS_ALL" | wc -w | tr -d ' ')
fi
[ "$DIST_COUNT" -gt 1 ] && AMBIGUOUS=true

# Warnings
if [ "$TOTAL" -eq 0 ]; then
  if [ -n "$EDITION_FILTER" ]; then
    warn "No installation found matching requested edition '$EDITION_FILTER'."
  elif [ "$OVERRIDE_USED" -eq 1 ]; then
    warn "EASYEDA_CLI_PATH ('$EASYEDA_CLI_PATH') could not be resolved to an existing executable."
  else
    warn "No EasyEDA Pro CLI installation found. Install desktop client v4.1.70+ (lceda.cn for mainland, easyeda.com for international), then re-run."
  fi
elif [ "$PROBE" -eq 1 ] && [ "$USABLE_COUNT" -eq 0 ]; then
  warn "Found $TOTAL candidate(s), but ALL --help probes failed. Inspect installations[].probeError and repair or upgrade the client."
fi
if [ "$OK" = true ] && [ "$ANY_NOT_ON_PATH" -eq 1 ] && [ -z "$BEST_PATH_LINE" ]; then
  warn "The client is installed but not on PATH. Use the quoted absolute executable path, or add installDir to PATH."
fi
if [ "$PATH_FALLBACK" -eq 1 ] && [ -n "$SELECTED_LINE" ]; then
  broken_exe=$(printf '%s' "$BEST_PATH_LINE" | awk -F'\037' '{ print $2 }')
  broken_err=$(printf '%s' "$BEST_PATH_LINE" | awk -F'\037' '{ print $10 }')
  sel_dist=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $3 }')
  sel_exe=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $2 }')
  warn "PATH entry '$broken_exe' failed --help${broken_err:+ ($broken_err)}; selected working install '$sel_dist' ($sel_exe)."
fi
if [ "$AMBIGUOUS" = true ]; then
  warn "Both lceda-pro (mainland) and easyeda-pro (international) are available. Ask the user which edition to drive (or pass --edition); never mix sessions."
fi
if [ "$ANY_OLD" -eq 1 ]; then
  warn "At least one detected client is older than 4.1.70. The CLI requires v4.1.70+; ask the user to upgrade."
fi
if [ "$HAD_WSL_WINDOWS" -eq 1 ]; then
  warn "A Windows client was found from WSL. Prefer running the CLI from Windows/Git Bash for reliable desktop bridge attachment."
fi
if [ "$SKILL_LAYOUT_OK" = false ]; then
  while IFS= read -r li; do
    [ -n "$li" ] && warn "Skill layout issue: $li"
  done < "$LAYOUT_ISSUES"
fi

# ------------------------------------------------ config.json & dataDir -----

DATA_DIR=""
resolve_data_dir_and_roots() { # distribution
  local dist="$1" folder="" cand="" docs="" cfg=""
  case "$dist" in
    lceda-pro) folder="LCEDA-Pro" ;;
    easyeda-pro) folder="EasyEDA-Pro" ;;
    *) return 0 ;;
  esac

  if [ "$OS" = macos ]; then
    cand="$HOME/Documents/$folder"
  elif [ "$OS" = windows ]; then
    local up="${USERPROFILE:-}"
    [ -n "$up" ] && up=$(to_posix "$up")
    for d in "$up/Documents/$folder" "$up/OneDrive/Documents/$folder"; do
      if [ -d "$d" ]; then cand="$d"; break; fi
    done
    [ -n "$cand" ] || [ -z "$up" ] || cand="$up/Documents/$folder"
  else
    if command -v xdg-user-dir >/dev/null 2>&1; then
      docs=$(xdg-user-dir DOCUMENTS 2>/dev/null || true)
    fi
    for d in "${docs:+$docs/$folder}" "$HOME/Documents/$folder" "$HOME/.config/$folder" "$HOME/.config/$dist"; do
      [ -n "$d" ] || continue
      if [ -d "$d" ]; then cand="$d"; break; fi
    done
  fi

  [ -n "$cand" ] && [ -d "$cand" ] || return 0
  DATA_DIR=$(to_output "$cand")
  cfg="$cand/config.json"
  [ -f "$cfg" ] || return 0

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$cfg" <<'PY' 2>/dev/null > "$ALLOWED_ROOTS" || true
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    roots = d.get("APP_PROJECT_DIR")
    if isinstance(roots, str):
        roots = [roots]
    if isinstance(roots, list):
        for r in roots:
            if isinstance(r, str) and r.strip():
                print(r.replace("\\", "/"))
except Exception:
    pass
PY
  elif command -v jq >/dev/null 2>&1; then
    jq -r '(.APP_PROJECT_DIR // []) | if type=="string" then [.] else . end | .[] | select(type=="string") | gsub("\\\\"; "/")' "$cfg" 2>/dev/null > "$ALLOWED_ROOTS" || true
  else
    # Pure POSIX awk fallback for APP_PROJECT_DIR array/string in config.json
    awk '
      BEGIN { in_key = 0; in_arr = 0 }
      /"APP_PROJECT_DIR"[[:space:]]*:/ {
        line = $0
        sub(/^.*"APP_PROJECT_DIR"[[:space:]]*:[[:space:]]*/, "", line)
        if (line ~ /^"/) {
          sub(/^"/, "", line); sub(/".*$/, "", line); gsub(/\\+/, "/", line); print line; exit
        }
        in_arr = 1
        $0 = line
      }
      in_arr {
        s = $0
        while (match(s, /"[^"]+"/)) {
          val = substr(s, RSTART + 1, RLENGTH - 2)
          gsub(/\\+/, "/", val)
          if (val != "") print val
          s = substr(s, RSTART + RLENGTH)
        }
        if ($0 ~ /\]/) exit
      }
    ' "$cfg" 2>/dev/null > "$ALLOWED_ROOTS" || true
  fi
}

SEL_DIST=""
SEL_EXE=""
SEL_SEMVER=""
if [ -n "$SELECTED_LINE" ]; then
  SEL_EXE=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $2 }')
  SEL_DIST=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $3 }')
  SEL_SEMVER=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $11 }')
  resolve_data_dir_and_roots "$SEL_DIST"
fi

# ------------------------------------------------------- minVersionGates ----

emit_gates_json() {
  local sv="$1"
  if [ -z "$sv" ]; then
    printf '{"cli":null,"waitForReady":null,"schSource":null,"pinGeometry":null,"commandGroup":null,"persistBarrier":null,"canvasConsistent":null}'
    return 0
  fi
  local g_cli=false g_ready=false g_sch=false g_pin=false g_cmd=false g_per=false g_can=false
  semver_ge "$sv" "4.1.70"  && g_cli=true
  semver_ge "$sv" "4.1.79"  && g_ready=true
  semver_ge "$sv" "4.1.83"  && g_sch=true
  semver_ge "$sv" "4.1.91"  && g_pin=true
  semver_ge "$sv" "4.1.93"  && g_cmd=true
  semver_ge "$sv" "4.1.106" && g_per=true
  semver_ge "$sv" "4.1.118" && g_can=true
  printf '{"cli":%s,"waitForReady":%s,"schSource":%s,"pinGeometry":%s,"commandGroup":%s,"persistBarrier":%s,"canvasConsistent":%s}' \
    "$g_cli" "$g_ready" "$g_sch" "$g_pin" "$g_cmd" "$g_per" "$g_can"
}

# ---------------------------------------------------------- --doctor mode ---

DOCTOR_JSON="null"
DOC_SUMMARY_OK=false
DOC_SUMMARY_CONNECTED=false
DOC_SUMMARY_ENDPOINT=""
DOC_SUMMARY_BRIDGE=""
DOC_SUMMARY_VMATCH="null"
DOC_SUMMARY_RCHAN="null"
DOC_SUMMARY_MODE=""
DOC_SUMMARY_ACTIVE="null"
DOC_SUMMARY_ACTIVE_CLI="null"
DOC_SUMMARY_ACTIVE_USER="null"

if [ "$DOCTOR" -eq 1 ] && [ -n "$SEL_EXE" ]; then
  doc_file="$TMPD/doctor.out"
  mode_file="$TMPD/mode.out"
  sess_file="$TMPD/sess.out"
  run_with_timeout "$PROBE_TIMEOUT" "$SEL_EXE" doctor >"$doc_file" 2>&1 || true
  run_with_timeout "$PROBE_TIMEOUT" "$SEL_EXE" mode query >"$mode_file" 2>&1 || true

  doc_out=$(tr -d '\r' < "$doc_file")
  mode_out=$(tr -d '\r' < "$mode_file")

  if command -v python3 >/dev/null 2>&1; then
    parsed=$(python3 - "$doc_file" "$mode_file" <<'PY' 2>/dev/null || true
import json, sys
def load_json(p):
    try:
        return json.loads(open(p, encoding="utf-8", errors="replace").read().strip())
    except Exception:
        return None
d = load_json(sys.argv[1]) or {}
m = load_json(sys.argv[2]) or {}
val = d.get("value") if isinstance(d.get("value"), dict) else {}
ok = "true" if d.get("ok") is True else "false"
conn = "true" if val.get("connected") is True else "false"
ep = str(val.get("endpoint") or "")
bv = str(val.get("bridgeVersion") or "")
vm_raw = val.get("versionMatch")
vm = "true" if vm_raw is True else ("false" if vm_raw is False else "null")
rc_raw = val.get("resultChannel")
if rc_raw is True: rc = "true"
elif rc_raw is False: rc = "false"
elif isinstance(rc_raw, str): rc = json.dumps(rc_raw)
else: rc = "null"
mv = m.get("value") if isinstance(m.get("value"), dict) else {}
rmode = str(mv.get("mode") or "")
print("\x1f".join([ok, conn, ep, bv, vm, rc, rmode]))
PY
)
    if [ -n "$parsed" ]; then
      DOC_SUMMARY_OK=$(printf '%s' "$parsed" | awk -F'\037' '{ print $1 }')
      DOC_SUMMARY_CONNECTED=$(printf '%s' "$parsed" | awk -F'\037' '{ print $2 }')
      DOC_SUMMARY_ENDPOINT=$(printf '%s' "$parsed" | awk -F'\037' '{ print $3 }')
      DOC_SUMMARY_BRIDGE=$(printf '%s' "$parsed" | awk -F'\037' '{ print $4 }')
      DOC_SUMMARY_VMATCH=$(printf '%s' "$parsed" | awk -F'\037' '{ print $5 }')
      DOC_SUMMARY_RCHAN=$(printf '%s' "$parsed" | awk -F'\037' '{ print $6 }')
      DOC_SUMMARY_MODE=$(printf '%s' "$parsed" | awk -F'\037' '{ print $7 }')
    fi
  else
    # Pure POSIX awk JSON field extractor fallback (zero dependencies)
    case "$doc_out" in *'"ok":true'*|*'"ok": true'*) DOC_SUMMARY_OK=true ;; esac
    case "$doc_out" in *'"connected":true'*|*'"connected": true'*) DOC_SUMMARY_CONNECTED=true ;; esac
    DOC_SUMMARY_ENDPOINT=$(printf '%s' "$doc_out" | awk '{ if (match($0, /"endpoint"[[:space:]]*:[[:space:]]*"[^"]*"/)) { s=substr($0,RSTART,RLENGTH); sub(/^"endpoint"[[:space:]]*:[[:space:]]*"/,"",s); sub(/"$/,"",s); print s; exit } }')
    DOC_SUMMARY_BRIDGE=$(printf '%s' "$doc_out" | awk '{ if (match($0, /"bridgeVersion"[[:space:]]*:[[:space:]]*"[^"]*"/)) { s=substr($0,RSTART,RLENGTH); sub(/^"bridgeVersion"[[:space:]]*:[[:space:]]*"/,"",s); sub(/"$/,"",s); print s; exit } }')
    DOC_SUMMARY_VMATCH=$(printf '%s' "$doc_out" | awk '{ if (match($0, /"versionMatch"[[:space:]]*:[[:space:]]*(true|false)/)) { s=substr($0,RSTART,RLENGTH); sub(/^.*:[[:space:]]*/,"",s); print s; exit } else print "null" }')
    DOC_SUMMARY_RCHAN=$(printf '%s' "$doc_out" | awk '{ if (match($0, /"resultChannel"[[:space:]]*:[[:space:]]*(true|false|null|"[^"]*")/)) { s=substr($0,RSTART,RLENGTH); sub(/^.*:[[:space:]]*/,"",s); print s; exit } else print "null" }')
    DOC_SUMMARY_MODE=$(printf '%s' "$mode_out" | awk '{ if (match($0, /"mode"[[:space:]]*:[[:space:]]*"[^"]*"/)) { s=substr($0,RSTART,RLENGTH); sub(/^"mode"[[:space:]]*:[[:space:]]*"/,"",s); sub(/"$/,"",s); print s; exit } }')
  fi

  if [ "$DOC_SUMMARY_CONNECTED" = true ]; then
    run_with_timeout "$PROBE_TIMEOUT" "$SEL_EXE" session list >"$sess_file" 2>&1 || true
    if command -v python3 >/dev/null 2>&1; then
      sp=$(python3 - "$sess_file" <<'PY' 2>/dev/null || true
import json, sys
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8", errors="replace").read().strip())
    if d.get("ok") is True and isinstance(d.get("value"), list):
        active = [s for s in d["value"] if isinstance(s, dict) and s.get("status") != "closed"]
        cli_n = sum(1 for s in active if s.get("origin") == "cli")
        usr_n = sum(1 for s in active if s.get("origin") == "user")
        print(f"{len(active)} {cli_n} {usr_n}")
except Exception:
    pass
PY
)
      if [ -n "$sp" ]; then
        DOC_SUMMARY_ACTIVE=$(printf '%s' "$sp" | awk '{ print $1 }')
        DOC_SUMMARY_ACTIVE_CLI=$(printf '%s' "$sp" | awk '{ print $2 }')
        DOC_SUMMARY_ACTIVE_USER=$(printf '%s' "$sp" | awk '{ print $3 }')
      fi
    fi
  fi

  if [ "$DOC_SUMMARY_VMATCH" = false ]; then
    warn "CLI and running editor bridge versions do not match (versionMatch=false). Restart or upgrade the desktop client."
  fi

  DOCTOR_JSON=$(printf '{"ok":%s,"connected":%s,"endpoint":%s,"bridgeVersion":%s,"versionMatch":%s,"resultChannel":%s,"runMode":%s,"activeSessions":%s,"activeCliSessions":%s,"activeUserSessions":%s,"raw":%s}' \
    "$DOC_SUMMARY_OK" "$DOC_SUMMARY_CONNECTED" "$(json_string "$DOC_SUMMARY_ENDPOINT")" \
    "$(json_string "$DOC_SUMMARY_BRIDGE")" "$DOC_SUMMARY_VMATCH" "$DOC_SUMMARY_RCHAN" \
    "$(json_string "$DOC_SUMMARY_MODE")" "$DOC_SUMMARY_ACTIVE" "$DOC_SUMMARY_ACTIVE_CLI" \
    "$DOC_SUMMARY_ACTIVE_USER" "$(json_string "$doc_out")")
fi

# ----------------------------------------------------------------- output ---

emit_installation_json() { # 10 fields (exact upstream compatibility)
  local src="$1" exe="$2" dist="$3" on_path="$4" cli_ok="$5"
  local version="$6" build_id="$7" version_source="$8" header="$9" err="${10}"
  local install_dir cli_json probed
  case "$exe" in
    *.app/Contents/MacOS/*) install_dir="${exe%%/Contents/MacOS/*}" ;;
    *) install_dir=$(dirname "$exe") ;;
  esac
  install_dir=$(to_output "$install_dir")
  exe=$(to_output "$exe")
  cli_json="$cli_ok"; probed=true
  if [ "$cli_ok" = unknown ]; then cli_json=null; probed=false; fi

  printf '{"distribution":%s,"edition":%s,"product":%s,' \
    "$(json_string "$dist")" "$(json_string "$(dist_edition "$dist")")" "$(json_string "$(dist_product "$dist")")"
  printf '"command":%s,"installDir":%s,"executable":%s,' \
    "$(json_string "$dist")" "$(json_string "$install_dir")" "$(json_string "$exe")"
  printf '"onPath":%s,"cliCapable":%s,"probed":%s,"version":%s,"buildId":%s,' \
    "$on_path" "$cli_json" "$probed" "$(json_string "$version")" "$(json_string "$build_id")"
  printf '"versionSource":%s,"versionHeader":%s,"probeError":%s,"source":%s}' \
    "$(json_string "$version_source")" "$(json_string "$header")" \
    "$(json_string "$err")" "$(json_string "$src")"
}

if [ "$OUTPUT_MODE" = text ]; then
  printf 'EasyEDA Pro CLI detection\n'
  printf 'OS: %s (%s)%s\n' "$OS" "$ARCH" "$( [ "$WSL" = 1 ] && printf ', WSL' )"
  if [ "$TOTAL" -gt 0 ]; then
    printf 'Found %s candidate(s)\n' "$TOTAL"
    while IFS=$'\037' read -r src exe dist on_path cli_ok version build_id version_source header err semver; do
      case "$exe" in
        *.app/Contents/MacOS/*) idir="${exe%%/Contents/MacOS/*}" ;;
        *) idir=$(dirname "$exe") ;;
      esac
      printf '\n'
      printf '  edition    : %s (%s)\n' "$dist" "$(dist_edition "$dist")"
      printf '  installDir : %s\n' "$(to_output "$idir")"
      printf '  executable : %s\n' "$(to_output "$exe")"
      printf '  version    : %s\n' "${version:-unknown}"
      [ -n "$build_id" ] && printf '  buildId    : %s\n' "$build_id"
      printf '  on PATH    : %s\n' "$on_path"
      case "$cli_ok" in
        unknown) printf '  CLI usable : not probed\n' ;;
        *) printf '  CLI usable : %s\n' "$cli_ok" ;;
      esac
      printf '  source     : %s\n' "$src"
      [ -n "$err" ] && printf '  probe error: %s\n' "$err"
    done < "$RESULTS"
  else
    printf 'No EasyEDA Pro CLI installation found.\n'
  fi

  if [ -n "$SELECTED_LINE" ]; then
    printf '\nSelected: %s\n' "$SELECTED_REASON"
    printf '  %s  ->  %s\n' "$SEL_DIST" "$(to_output "$SEL_EXE")"
    printf '  minVersionGates: %s\n' "$(emit_gates_json "$SEL_SEMVER")"
    [ -n "$DATA_DIR" ] && printf '  dataDir        : %s\n' "$DATA_DIR"
    if [ -s "$ALLOWED_ROOTS" ]; then
      printf '  projectRoots   : %s\n' "$(paste -sd ', ' "$ALLOWED_ROOTS" 2>/dev/null || tr '\n' ' ' < "$ALLOWED_ROOTS")"
    fi
  elif [ -n "$SELECTED_REASON" ]; then
    printf '\nSelected: %s\n' "$SELECTED_REASON"
  fi

  if [ "$DOCTOR" -eq 1 ] && [ -n "$SEL_EXE" ]; then
    printf '\nDoctor:\n'
    printf '  ok             : %s\n' "$DOC_SUMMARY_OK"
    printf '  connected      : %s\n' "$DOC_SUMMARY_CONNECTED"
    printf '  endpoint       : %s\n' "${DOC_SUMMARY_ENDPOINT:-none}"
    printf '  bridgeVersion  : %s\n' "${DOC_SUMMARY_BRIDGE:-none}"
    printf '  versionMatch   : %s\n' "$DOC_SUMMARY_VMATCH"
    printf '  runMode        : %s\n' "${DOC_SUMMARY_MODE:-unknown}"
    printf '  activeSessions : %s (cli=%s, user=%s)\n' "$DOC_SUMMARY_ACTIVE" "$DOC_SUMMARY_ACTIVE_CLI" "$DOC_SUMMARY_ACTIVE_USER"
  fi

  printf '\nSkill layout ok: %s\n' "$SKILL_LAYOUT_OK"
  if [ -s "$WARNINGS" ]; then
    printf '\nWarnings:\n'
    sed 's/^/  - /' "$WARNINGS"
  fi
  printf '\n'
  [ "$OK" = true ] && exit 0
  exit 1
fi

# JSON output (backward-compatible 21 upstream keys + additive keys)
printf '{'
printf '"ok":%s,"skill":"easyeda-cli","detectedAt":%s,' "$OK" "$(json_string "$(now_utc)")"
printf '"os":%s,"arch":%s,"wsl":%s,"ambiguous":%s,' \
  "$(json_string "$OS")" "$(json_string "$ARCH")" "$( [ "$WSL" = 1 ] && echo true || echo false )" "$AMBIGUOUS"

if [ -n "$SELECTED_LINE" ]; then
  s_src=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $1 }')
  s_exe=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $2 }')
  s_dist=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $3 }')
  s_onpath=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $4 }')
  s_cli=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $5 }')
  s_ver=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $6 }')
  s_bld=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $7 }')
  s_vsrc=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $8 }')
  s_hdr=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $9 }')
  s_err=$(printf '%s' "$SELECTED_LINE" | awk -F'\037' '{ print $10 }')
  s_install="${s_exe%%/Contents/MacOS/*}"
  [ "$s_install" = "$s_exe" ] && s_install=$(dirname "$s_exe")

  printf '"distribution":%s,"edition":%s,"product":%s,' \
    "$(json_string "$s_dist")" "$(json_string "$(dist_edition "$s_dist")")" "$(json_string "$(dist_product "$s_dist")")"
  printf '"command":%s,"installDir":%s,"executable":%s,' \
    "$(json_string "$s_dist")" "$(json_string "$(to_output "$s_install")")" "$(json_string "$(to_output "$s_exe")")"
  printf '"version":%s,"semver":%s,"buildId":%s,"onPath":%s,' \
    "$(json_string "$s_ver")" "$(json_string "$SEL_SEMVER")" "$(json_string "$s_bld")" "$s_onpath"
  printf '"selected":'
  emit_installation_json "$s_src" "$s_exe" "$s_dist" "$s_onpath" "$s_cli" "$s_ver" "$s_bld" "$s_vsrc" "$s_hdr" "$s_err"
  printf ','
else
  printf '"distribution":"","edition":"","product":"","command":"",'
  printf '"installDir":"","executable":"","version":"","semver":"","buildId":"",'
  printf '"onPath":false,"selected":null,'
fi

printf '"selectedReason":%s,' "$(json_string "$SELECTED_REASON")"
printf '"minVersionGates":%s,' "$(emit_gates_json "$SEL_SEMVER")"
printf '"dataDir":%s,' "$(json_string "$DATA_DIR")"

printf '"allowedProjectRoots":['
first_item=1
while IFS= read -r r; do
  [ -n "$r" ] || continue
  [ "$first_item" -eq 1 ] || printf ','
  first_item=0
  json_string "$r"
done < "$ALLOWED_ROOTS"
printf '],'

printf '"skillLayoutOk":%s,"skillLayoutIssues":[' "$SKILL_LAYOUT_OK"
first_item=1
while IFS= read -r li; do
  [ -n "$li" ] || continue
  [ "$first_item" -eq 1 ] || printf ','
  first_item=0
  json_string "$li"
done < "$LAYOUT_ISSUES"
printf '],'

printf '"installations":['
first_item=1
while IFS=$'\037' read -r src exe dist on_path cli_ok version build_id version_source header err semver; do
  [ -n "$exe" ] || continue
  [ "$first_item" -eq 1 ] || printf ','
  first_item=0
  emit_installation_json "$src" "$exe" "$dist" "$on_path" "$cli_ok" "$version" "$build_id" "$version_source" "$header" "$err"
done < "$RESULTS"
printf '],'

printf '"warnings":['
first_item=1
while IFS= read -r w; do
  [ -n "$w" ] || continue
  [ "$first_item" -eq 1 ] || printf ','
  first_item=0
  json_string "$w"
done < "$WARNINGS"
printf '],'

printf '"doctor":%s}\n' "$DOCTOR_JSON"

[ "$OK" = true ] && exit 0
exit 1
