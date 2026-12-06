#!/bin/bash
# Install Focus: a locally trusted HTTPS certificate (mkcert), the root launchd
# service, the `focus` command, and (optionally) a SwiftBar menu bar indicator.
# Safe to re-run: it updates an existing install in place.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
LABEL="com.focus.blocker"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
DAEMON_DIR="/usr/local/libexec/focus"
BIN_LINK="/usr/local/bin/focus"
DATA_DIR="$HOME/Library/Application Support/Focus"
MANIFEST="$DATA_DIR/install-manifest"
BACKUP="/etc/hosts.focus-backup"
PLUGIN_NAME="focus.5s.sh"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
note() { printf '  \033[2m%s\033[0m\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { # ask "question" y|n   (second arg is the default)
  local prompt="[y/N]" reply=""
  [[ "$2" == y ]] && prompt="[Y/n]"
  read -r -p "  $1 $prompt " reply || true
  reply="${reply:-$2}"
  [[ "$reply" =~ ^[Yy] ]]
}

# ---- install manifest: records what Focus itself added --------------------
# uninstall.sh removes only things marked here, so tools you already had
# (mkcert, its CA, SwiftBar) are left alone.
manifest_get() { [[ -f "$MANIFEST" ]] && grep -E "^$1=" "$MANIFEST" | tail -1 | cut -d= -f2- || true; }
manifest_set() {
  local tmp; tmp="$(mktemp)"
  { [[ -f "$MANIFEST" ]] && grep -vE "^$1=" "$MANIFEST" || true; echo "$1=$2"; } > "$tmp"
  mv "$tmp" "$MANIFEST"
}
manifest_set_once() { [[ -n "$(manifest_get "$1")" ]] || manifest_set "$1" "$2"; }

# ---- 0. preflight ----------------------------------------------------------
bold "Focus installer"
[[ "$(uname -s)" == Darwin ]] || die "Focus only runs on macOS."
[[ $EUID -ne 0 ]] || die "run ./install.sh as yourself, not with sudo. It asks for your password when it needs it."

PY_CMD="$(command -v python3 || true)"
[[ -n "$PY_CMD" ]] || die "python3 not found. Install it (e.g. xcode-select --install or brew install python)."
# PY: the Python you run as yourself (CLI, menu bar). Keep the PATH form
# (e.g. /opt/homebrew/bin/python3) rather than a versioned Cellar path that
# disappears after `brew upgrade`.
PY="$PY_CMD"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
  || die "Python 3.8+ is required ($PY is too old)."
ok "Python: $PY"

# DAEMON_PY: the Python that runs as root. It must be owned and writable only
# by root, or anything able to modify it (a pip install, a brew upgrade,
# another admin-group process) could run code as root.
python_is_root_safe() { # prints the problem paths; succeeds if there are none
  # Checks the path exactly as the plist will run it, every folder above it,
  # and every symlink along the way (and where each one points), plus the
  # standard library. If a non-root user could change any of them, they
  # could run code as root.
  "$1" -I -S - "$1" <<'EOF'
import os, stat, sys, sysconfig
bad, seen = [], set()

def check(path, depth=0):
    path = os.path.normpath(path)
    if path in seen or depth > 40:
        return
    seen.add(path)
    parent = os.path.dirname(path)
    if parent != path:
        check(parent, depth + 1)
    try:
        st = os.lstat(path)
    except OSError as e:
        bad.append("%s (%s)" % (path, e.strerror))
        return
    if st.st_uid != 0:
        bad.append(path)
    elif stat.S_ISLNK(st.st_mode):
        check(os.path.join(parent, os.readlink(path)), depth + 1)
    elif st.st_mode & 0o022:
        bad.append(path)

check(os.path.abspath(sys.argv[1]))
for k in ("stdlib", "platstdlib"):
    p = sysconfig.get_paths().get(k)
    if p and os.path.isdir(p):
        check(p)
if sys.version_info < (3, 8):
    bad.append("Python %d.%d is too old" % sys.version_info[:2])
print("\n".join(bad))
sys.exit(1 if bad else 0)
EOF
}
DAEMON_PY=""
for cand in /Library/Developer/CommandLineTools/usr/bin/python3 \
            /Applications/Xcode.app/Contents/Developer/usr/bin/python3 \
            "$PY"; do
  [[ -x "$cand" ]] || continue
  if python_is_root_safe "$cand" >/dev/null 2>&1; then DAEMON_PY="$cand"; break; fi
done
if [[ -n "$DAEMON_PY" ]]; then
  ok "Python for the root service: $DAEMON_PY (root-owned)"
else
  warn "No root-owned Python found for the Focus service. These are writable by non-root users:"
  python_is_root_safe "$PY" 2>/dev/null | sed 's/^/      /' || true
  warn "Running the service with $PY means anything that can modify it could run code as root."
  warn "Recommended: cancel, run \`xcode-select --install\` (Apple's Command Line Tools), then re-run."
  ask "Use $PY for the root service anyway?" n || die "Cancelled. Nothing was installed."
  DAEMON_PY="$PY"
fi

mkdir -p "$DATA_DIR"
[[ -f "$MANIFEST" ]] || echo "# Written by Focus install.sh; read by uninstall.sh." > "$MANIFEST"
manifest_set REPO "$REPO"

BREW="$(command -v brew || true)"
[[ -n "$BREW" ]] || for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do [[ -x "$b" ]] && BREW="$b"; done

find_mkcert() {
  command -v mkcert 2>/dev/null || for m in /opt/homebrew/bin/mkcert /usr/local/bin/mkcert; do
    [[ -x "$m" ]] && { echo "$m"; return; }; done; true
}

# ---- 1. mkcert -------------------------------------------------------------
bold "1. HTTPS certificate tool (mkcert)"
MKCERT="$(find_mkcert)"
if [[ -n "$MKCERT" ]]; then
  manifest_set_once MKCERT_INSTALLED_BY_FOCUS 0
  ok "mkcert already installed"
else
  [[ -n "$BREW" ]] || die "Homebrew is needed to install mkcert: https://brew.sh"
  "$BREW" install mkcert
  manifest_set_once MKCERT_INSTALLED_BY_FOCUS 1
  MKCERT="$(find_mkcert)"
  ok "installed mkcert"
fi

if [[ -n "$BREW" && ( -d /Applications/Firefox.app || -d "$HOME/Applications/Firefox.app" ) ]]; then
  if "$BREW" list nss >/dev/null 2>&1; then
    manifest_set_once NSS_INSTALLED_BY_FOCUS 0
    ok "nss (Firefox support) already installed"
  else
    "$BREW" install nss
    manifest_set_once NSS_INSTALLED_BY_FOCUS 1
    ok "installed nss so Firefox trusts the block page"
  fi
fi

CAROOT="$("$MKCERT" -CAROOT)"
manifest_set_once CAROOT "$CAROOT"
if [[ -f "$CAROOT/rootCA.pem" ]]; then
  manifest_set_once CA_CREATED_BY_FOCUS 0
  ok "using your existing mkcert certificate authority"
else
  manifest_set_once CA_CREATED_BY_FOCUS 1
  note "Creating a local certificate authority. macOS will ask for your password to trust it."
fi
"$MKCERT" -install
ok "local certificate authority is trusted"

# ---- 2. data dir and certificate ------------------------------------------
bold "2. Settings and certificate"
if [[ ! -f "$DATA_DIR/state.json" ]]; then
  printf '{\n  "active": false,\n  "until": null,\n  "started": null\n}\n' > "$DATA_DIR/state.json"
fi
ok "settings in $DATA_DIR"
BLOCKLIST="$DATA_DIR/blocklist.txt"
LEGACY_BLOCKLIST="$REPO/blocklist.txt"   # where older versions kept your list
if [[ -f "$BLOCKLIST" ]]; then
  ok "using your blocklist: $BLOCKLIST"
elif [[ -f "$LEGACY_BLOCKLIST" && ! -L "$LEGACY_BLOCKLIST" ]]; then
  cp "$LEGACY_BLOCKLIST" "$BLOCKLIST"
  ok "moved your blocklist from the repo to $BLOCKLIST"
else
  cp "$REPO/blocklist.default.txt" "$BLOCKLIST"
  ok "created your blocklist from the starter list: $BLOCKLIST"
fi
"$PY" "$REPO/focus" certs
chmod +x "$REPO/focus"

# ---- 3. privileged steps ---------------------------------------------------
bold "3. Focus service (needs your password)"
sudo -v

if [[ -f "$PLIST" ]] || sudo launchctl print "system/$LABEL" >/dev/null 2>&1; then
  sudo launchctl bootout "system/$LABEL" 2>/dev/null || true
  # The service cleans /etc/hosts and closes its servers on the way out, which
  # can take a few seconds. Wait until it's gone and ports 80/443 are free, or
  # the port check and `launchctl bootstrap` below fail on a re-run.
  for _ in $(seq 1 60); do
    if ! sudo launchctl print "system/$LABEL" >/dev/null 2>&1 \
       && ! sudo lsof -nP -iTCP:80 -iTCP:443 -sTCP:LISTEN >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
  note "stopped the existing Focus service to update it"
fi

if [[ ! -f "$BACKUP" ]]; then
  if [[ "$(grep -c '# >>> FOCUS BLOCK' /etc/hosts || true)" == "$(grep -c '# <<< FOCUS BLOCK' /etc/hosts || true)" ]]; then
    sudo sh -c "sed '/# >>> FOCUS BLOCK/,/# <<< FOCUS BLOCK/d' /etc/hosts > '$BACKUP'"
  else  # unpaired marker: a range delete could drop the rest of the file
    sudo cp /etc/hosts "$BACKUP"
  fi
  ok "backed up /etc/hosts to $BACKUP"
else
  note "keeping the existing backup at $BACKUP"
fi

for port in 80 443; do
  users="$(sudo lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | awk 'NR>1 {print $1" (pid "$2")"}' | sort -u || true)"
  [[ -z "$users" ]] || die "port $port is already in use by: $users
The block page needs ports 80 and 443. Stop that program and re-run ./install.sh."
done
ok "ports 80 and 443 are free"

# Every existing folder above the service files must be root-only, or a
# non-root user could swap in their own focusd.py and have it run as root.
d="$(dirname "$DAEMON_DIR")"
while :; do
  if [[ -L "$d" ]]; then
    die "$d is a symlink; refusing to install the root service under it."
  elif [[ -e "$d" ]]; then
    d_owner="$(stat -f '%Su' "$d")"; d_mode="$(stat -f '%Lp' "$d")"
    d_group="${d_mode: -2:1}"; d_other="${d_mode: -1}"
    if [[ "$d_owner" != root || "$d_group" =~ [2367] || "$d_other" =~ [2367] ]]; then
      die "$d is not root-only ($d_owner, mode $d_mode), so the service files under it could be replaced by non-root users.
Fix it with: sudo chown root:wheel '$d' && sudo chmod go-w '$d'   (then re-run ./install.sh)"
    fi
  fi
  [[ "$d" == / ]] && break
  d="$(dirname "$d")"
done
sudo mkdir -p "$DAEMON_DIR"
sudo install -m 644 -o root -g wheel "$REPO/focusd.py" "$REPO/focuslib.py" "$REPO/blocked.html" "$DAEMON_DIR/"
sudo chown root:wheel "$DAEMON_DIR"
sudo chmod 755 "$DAEMON_DIR"
ok "service files copied to $DAEMON_DIR (root-owned)"

TMP_PLIST="$(mktemp)"
"$PY" - "$REPO" "$DAEMON_PY" "$DAEMON_DIR" "$DATA_DIR" "$BLOCKLIST" "$(id -u)" > "$TMP_PLIST" <<'EOF'
import sys
sys.path.insert(0, sys.argv[1])
import focuslib
sys.stdout.buffer.write(focuslib.launchd_plist(*sys.argv[2:]))
EOF
plutil -lint "$TMP_PLIST" >/dev/null || die "generated plist is invalid"
sudo install -m 644 -o root -g wheel "$TMP_PLIST" "$PLIST"
rm -f "$TMP_PLIST"
ok "installed $PLIST"

sudo launchctl enable "system/$LABEL"
sudo launchctl bootstrap system "$PLIST"
for _ in $(seq 1 40); do
  curl --noproxy '*' -fsS -m 1 "http://127.0.0.1/__focus/health" >/dev/null 2>&1 && break
  sleep 0.25
done
curl --noproxy '*' -fsS -m 1 "http://127.0.0.1/__focus/health" >/dev/null 2>&1 \
  || die "the Focus service didn't start. See /var/log/focus.log"
ok "Focus service is running (always on, starts at boot)"
# The service now reads the list from $BLOCKLIST, so the old copy in the repo
# is no longer used. Remove it only if it matches what was moved.
if [[ -f "$LEGACY_BLOCKLIST" && ! -L "$LEGACY_BLOCKLIST" ]] && cmp -s "$LEGACY_BLOCKLIST" "$BLOCKLIST"; then
  rm -f "$LEGACY_BLOCKLIST" && ok "removed the old copy of your blocklist from the repo"
fi

# ---- 4. the focus command --------------------------------------------------
bold "4. The focus command"
if [[ -L "$BIN_LINK" || ! -e "$BIN_LINK" ]]; then
  current="$(readlink "$BIN_LINK" 2>/dev/null || true)"
  if [[ -z "$current" || "$current" == "$REPO/"* || ! -e "$current" ]]; then
    sudo mkdir -p "$(dirname "$BIN_LINK")"
    sudo ln -sfn "$REPO/focus" "$BIN_LINK"
    ok "$BIN_LINK → $REPO/focus"
  else
    warn "$BIN_LINK already points to $current; left it alone. Use $REPO/focus instead."
  fi
else
  warn "$BIN_LINK exists and isn't a symlink; left it alone. Use $REPO/focus instead."
fi

# ---- 5. menu bar -----------------------------------------------------------
bold "5. Menu bar indicator (SwiftBar)"
swiftbar_app() {
  for a in /Applications/SwiftBar.app "$HOME/Applications/SwiftBar.app"; do [[ -d "$a" ]] && { echo "$a"; return; }; done; true
}
if ask "Show Focus in the menu bar using SwiftBar?" y; then
  if [[ -n "$(swiftbar_app)" ]]; then
    manifest_set_once SWIFTBAR_INSTALLED_BY_FOCUS 0
    ok "SwiftBar already installed"
  elif [[ -n "$BREW" ]]; then
    "$BREW" install --cask swiftbar
    manifest_set_once SWIFTBAR_INSTALLED_BY_FOCUS 1
    ok "installed SwiftBar"
  else
    warn "Homebrew not found; install SwiftBar from https://swiftbar.app and re-run."
  fi

  if [[ -n "$(swiftbar_app)" ]]; then
    PLUGIN_DIR="$(defaults read com.ameba.SwiftBar PluginDirectory 2>/dev/null || true)"
    PLUGIN_DIR="${PLUGIN_DIR/#\~/$HOME}"
    if [[ -z "$PLUGIN_DIR" ]]; then
      PLUGIN_DIR="$HOME/Library/Application Support/SwiftBar/Plugins"
      defaults write com.ameba.SwiftBar PluginDirectory "$PLUGIN_DIR"
      manifest_set_once SWIFTBAR_PLUGIN_DIR_SET_BY_FOCUS 1
    fi
    mkdir -p "$PLUGIN_DIR"
    PLUGIN="$PLUGIN_DIR/$PLUGIN_NAME"
    cat > "$PLUGIN" <<EOF
#!/bin/bash
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# Focus menu bar plugin, generated by $REPO/install.sh
exec "$PY" "$REPO/menubar/focus_menu.py"
EOF
    chmod +x "$PLUGIN"
    manifest_set PLUGIN_PATH "$PLUGIN"
    # Launching SwiftBar again while it's running makes it show an
    # "already running" alert, so only launch it if it isn't; otherwise just
    # ask it to reload plugins (picks up the rewritten wrapper).
    if pgrep -xq SwiftBar; then
      open -g "swiftbar://refreshallplugins" 2>/dev/null || true
    else
      open -g -a "$(swiftbar_app)" || true
    fi
    ok "menu bar plugin: $PLUGIN"
  fi
else
  note "skipped. Re-run ./install.sh any time to add it."
fi

# ---- done ------------------------------------------------------------------
bold "Done."
cat <<EOF
  focus on 50m      block for 50 minutes
  focus on          block with no end time
  focus off         stop blocking
  focus add x.com   add a site
  focus status      see what's going on
  focus quit        stop the Focus service (focus start to resume)
  ./uninstall.sh    remove everything
EOF
