#!/bin/bash
# Remove Focus from this Mac.
#
# Pure bash (no Python, doesn't need the service to be running), idempotent
# (safe to re-run, works on a half-broken install), and it removes only what
# install.sh added, according to the install manifest.
# The repo folder itself is left in place.
set -uo pipefail

LABEL="com.focus.blocker"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
DAEMON_DIR="/usr/local/libexec/focus"
BIN_LINK="/usr/local/bin/focus"
DATA_DIR="$HOME/Library/Application Support/Focus"
MANIFEST="$DATA_DIR/install-manifest"
STATE="$DATA_DIR/state.json"
BACKUP="/etc/hosts.focus-backup"
LOG="/var/log/focus.log"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PHRASE="I am choosing to break my focus"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
gone() { printf '  \033[2m– %s (already gone)\033[0m\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
fail() { printf '  \033[31m✗ %s\033[0m\n' "$*"; PROBLEMS=$((PROBLEMS + 1)); }
die()  { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
ask()  {
  local prompt="[y/N]" reply=""
  [[ "$2" == y ]] && prompt="[Y/n]"
  read -r -p "  $1 $prompt " reply || true
  reply="${reply:-$2}"
  [[ "$reply" =~ ^[Yy] ]]
}
BREW="$(command -v brew || true)"
for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do [[ -z "$BREW" && -x "$b" ]] && BREW="$b"; done
manifest_get() { [[ -f "$MANIFEST" ]] && grep -E "^$1=" "$MANIFEST" | tail -1 | cut -d= -f2- || true; }
PROBLEMS=0

[[ $EUID -ne 0 ]] || die "Run ./uninstall.sh as yourself, not with sudo. It asks for your password when it needs it."

# ---- friction, if a focus session is running --------------------------------
session_active() {
  [[ -f "$STATE" ]] || return 1
  [[ "$(plutil -extract active raw -o - "$STATE" 2>/dev/null)" == "true" ]] || return 1
  local until
  until="$(plutil -extract until raw -o - "$STATE" 2>/dev/null || true)"
  until="${until%%.*}"
  [[ -z "$until" || ! "$until" =~ ^[0-9]+$ ]] && return 0   # no end time
  (( until > $(date +%s) ))
}

bold "Uninstall Focus"
if session_active; then
  [[ -t 0 ]] || die "A focus session is running. Uninstall needs an interactive terminal."
  printf '\n  A focus session is running. Uninstalling ends it.\n\n  To continue, type exactly:\n\n      %s\n\n' "$PHRASE"
  read -r -p "  > " typed || typed=""
  [[ "$typed" == "$PHRASE" ]] || die "Phrase didn't match. Nothing was changed."
  trap 'printf "\n"; die "Cancelled. Still focused; nothing was changed."' INT
  printf '\n  OK. Take a breath. Ctrl-C to change your mind.\n'
  for ((i = 60; i > 0; i--)); do printf '\r  Continuing in %2ds… ' "$i"; sleep 1; done
  printf '\r%30s\r' ''
  trap - INT
else
  ask "This removes the Focus service, its /etc/hosts entries, and its settings. Continue?" y \
    || die "Nothing was changed."
fi

sudo -v || die "Needs your password to remove the service."

# ---- 1. service -------------------------------------------------------------
bold "1. Focus service"
if sudo launchctl print "system/$LABEL" >/dev/null 2>&1; then
  # The service removes its own /etc/hosts entries when it stops.
  sudo launchctl bootout "system/$LABEL" 2>/dev/null
  for _ in $(seq 1 20); do sudo launchctl print "system/$LABEL" >/dev/null 2>&1 || break; sleep 0.25; done
  ok "stopped the service"
else
  gone "service not running"
fi
# Clear the "disabled" override that `focus quit` leaves in launchd's database.
sudo launchctl enable "system/$LABEL" 2>/dev/null || true
if [[ -f "$PLIST" ]]; then sudo rm -f "$PLIST" && ok "removed $PLIST"; else gone "$PLIST"; fi
if [[ -d "$DAEMON_DIR" ]]; then sudo rm -rf "$DAEMON_DIR" && ok "removed $DAEMON_DIR"; else gone "$DAEMON_DIR"; fi

# ---- 2. /etc/hosts ----------------------------------------------------------
bold "2. /etc/hosts"
if grep -q "# >>> FOCUS BLOCK" /etc/hosts 2>/dev/null || grep -q "# <<< FOCUS BLOCK" /etc/hosts 2>/dev/null; then
  begins="$(grep -c '# >>> FOCUS BLOCK' /etc/hosts || true)"
  ends="$(grep -c '# <<< FOCUS BLOCK' /etc/hosts || true)"
  if [[ "$begins" == "$ends" ]]; then
    sudo sed -i '' '/# >>> FOCUS BLOCK/,/# <<< FOCUS BLOCK/d' /etc/hosts
  else
    # Unpaired marker (hand-edited?): a range delete could eat the rest of the
    # file, so remove only the marker lines and let you check the rest.
    sudo sed -i '' -e '/# >>> FOCUS BLOCK/d' -e '/# <<< FOCUS BLOCK/d' /etc/hosts
    warn "markers were unpaired; removed only the marker lines. Check /etc/hosts for leftover 127.0.0.1 entries."
  fi
  ok "removed Focus entries"
else
  gone "no Focus entries"
fi
if grep -q "FOCUS BLOCK" /etc/hosts 2>/dev/null; then
  fail "/etc/hosts still mentions FOCUS BLOCK; remove those lines by hand (sudo nano /etc/hosts)"
fi
sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder 2>/dev/null || true
ok "flushed DNS cache"

if [[ -f "$BACKUP" ]]; then
  if ask "Delete the backup at $BACKUP? (keep it if unsure)" n; then
    sudo rm -f "$BACKUP" && ok "removed $BACKUP"
  else
    ok "kept $BACKUP"
  fi
else
  gone "$BACKUP"
fi

# ---- 3. the focus command ---------------------------------------------------
bold "3. The focus command"
if [[ -L "$BIN_LINK" ]]; then
  target="$(readlink "$BIN_LINK")"
  manifest_repo="$(manifest_get REPO)"
  if [[ "$target" == "$REPO/focus" || ( -n "$manifest_repo" && "$target" == "$manifest_repo/focus" ) ]]; then
    sudo rm -f "$BIN_LINK" && ok "removed $BIN_LINK"
  else
    warn "$BIN_LINK points to $target, not this repo; left it alone"
  fi
else
  gone "$BIN_LINK"
fi

# ---- 4. menu bar ------------------------------------------------------------
bold "4. Menu bar (SwiftBar)"
plugin="$(manifest_get PLUGIN_PATH)"
if [[ -z "$plugin" ]]; then
  dir="$(defaults read com.ameba.SwiftBar PluginDirectory 2>/dev/null || true)"
  [[ -n "$dir" ]] && plugin="${dir/#\~/$HOME}/focus.5s.sh"
fi
if [[ -n "$plugin" && -f "$plugin" ]]; then
  rm -f "$plugin" && ok "removed menu bar plugin"
  open -g "swiftbar://refreshallplugins" 2>/dev/null || true
else
  gone "menu bar plugin"
fi
if [[ "$(manifest_get SWIFTBAR_INSTALLED_BY_FOCUS)" == 1 ]]; then
  if ask "Focus installed SwiftBar. Uninstall SwiftBar too?" n; then
    osascript -e 'quit app "SwiftBar"' 2>/dev/null || true
    "${BREW:-brew}" uninstall --cask swiftbar && ok "uninstalled SwiftBar"
    if [[ "$(manifest_get SWIFTBAR_PLUGIN_DIR_SET_BY_FOCUS)" == 1 ]]; then
      defaults delete com.ameba.SwiftBar PluginDirectory 2>/dev/null || true
    fi
  else
    ok "kept SwiftBar"
  fi
fi

# ---- 5. certificates ----------------------------------------------------------
bold "5. Certificates"
MKCERT="$(command -v mkcert || true)"
for m in /opt/homebrew/bin/mkcert /usr/local/bin/mkcert; do [[ -z "$MKCERT" && -x "$m" ]] && MKCERT="$m"; done
if [[ "$(manifest_get CA_CREATED_BY_FOCUS)" == 1 ]]; then
  caroot="$(manifest_get CAROOT)"
  if ask "Focus created a local certificate authority. Remove it? (say no if you've since used mkcert for other projects)" y; then
    untrusted=0
    if [[ -n "$MKCERT" ]]; then
      printf '  macOS may ask for your password to remove it from the keychain.\n'
      CAROOT="${caroot:-$("$MKCERT" -CAROOT)}" "$MKCERT" -uninstall && untrusted=1
    fi
    if (( untrusted )); then
      ok "untrusted the certificate authority"
      if [[ -n "$caroot" && -d "$caroot" ]]; then rm -rf "$caroot" && ok "removed $caroot"; fi
    else
      warn "Couldn't untrust it automatically, so its files in ${caroot:-the mkcert CAROOT} were kept."
      warn "Open Keychain Access → System → Certificates, delete the \"mkcert …\" certificate, then delete that folder."
    fi
  else
    ok "kept the certificate authority"
  fi
else
  ok "left your existing mkcert certificate authority alone"
fi

for pkg in mkcert nss; do
  key="$(echo "$pkg" | tr '[:lower:]' '[:upper:]')_INSTALLED_BY_FOCUS"
  if [[ "$(manifest_get "$key")" == 1 ]] && "${BREW:-brew}" list "$pkg" >/dev/null 2>&1; then
    if ask "Focus installed $pkg with Homebrew. Uninstall it?" n; then
      "${BREW:-brew}" uninstall "$pkg" && ok "uninstalled $pkg"
    else
      ok "kept $pkg"
    fi
  fi
done

# ---- 6. settings and log --------------------------------------------------------
bold "6. Settings and log"
if [[ -d "$DATA_DIR" ]]; then
  if [[ -f "$DATA_DIR/blocklist.txt" ]] && ask "Keep your blocklist for a future install? ($DATA_DIR/blocklist.txt)" y; then
    find "$DATA_DIR" -mindepth 1 -maxdepth 1 ! -name blocklist.txt -exec rm -rf {} + \
      && ok "removed settings and certificates; kept your blocklist in $DATA_DIR"
  else
    rm -rf "$DATA_DIR" && ok "removed $DATA_DIR"
  fi
else
  gone "$DATA_DIR"
fi
if [[ -f "$LOG" ]]; then sudo rm -f "$LOG" && ok "removed $LOG"; else gone "$LOG"; fi

# ---- 7. final check --------------------------------------------------------------
bold "7. Final check"
sudo launchctl print "system/$LABEL" >/dev/null 2>&1 && fail "service is still loaded" || ok "no Focus service"
[[ -e "$PLIST" ]] && fail "$PLIST still exists" || ok "no launchd plist"
grep -q "FOCUS BLOCK" /etc/hosts 2>/dev/null && fail "/etc/hosts still has Focus entries" || ok "/etc/hosts is clean"
for port in 80 443; do
  who="$(sudo lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | awk 'NR>1 {print $1}' | sort -u | tr '\n' ' ')"
  if [[ -n "$who" ]]; then
    if [[ "$who" == *Python* || "$who" == *python* ]]; then fail "port $port still in use by $who"
    else warn "port $port is in use by $who (not Focus)"; fi
  else
    ok "port $port is free"
  fi
done

echo
if (( PROBLEMS == 0 )); then
  printf '\033[32mFocus is uninstalled.\033[0m The repo folder (%s) was kept; delete it if you like.\n' "$REPO"
else
  printf '\033[33mFinished with %d problem(s) above.\033[0m See the README for the manual steps.\n' "$PROBLEMS"
  exit 1
fi
