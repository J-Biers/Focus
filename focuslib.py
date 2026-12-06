"""Shared helpers for the Focus CLI, daemon, and menu bar plugin.

Everything here is stdlib-only. Most functions are pure (strings in, strings
out) so they can be unit tested without touching /etc/hosts.
"""

import errno
import json
import math
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time

# --------------------------------------------------------------------------
# Constants and paths
# --------------------------------------------------------------------------

LABEL = "com.focus.blocker"
PLIST_PATH = f"/Library/LaunchDaemons/{LABEL}.plist"
DAEMON_INSTALL_DIR = "/usr/local/libexec/focus"
LOG_PATH = "/var/log/focus.log"
HOSTS_PATH = os.environ.get("FOCUS_HOSTS_FILE", "/etc/hosts")
HOSTS_BACKUP = "/etc/hosts.focus-backup"

MARK_BEGIN = "# >>> FOCUS BLOCK (managed) >>>"
MARK_END = "# <<< FOCUS BLOCK <<<"

FRICTION_PHRASE = "I am choosing to break my focus"
FRICTION_SECONDS = 60
MAX_SESSION_SECONDS = 7 * 24 * 3600

HTTP_PORT = int(os.environ.get("FOCUS_HTTP_PORT", "80"))
HTTPS_PORT = int(os.environ.get("FOCUS_HTTPS_PORT", "443"))
HEALTH_PATH = "/__focus/health"

REPO_DIR = os.path.dirname(os.path.realpath(__file__))


def data_dir():
    return os.environ.get(
        "FOCUS_DATA_DIR",
        os.path.expanduser("~/Library/Application Support/Focus"),
    )


def state_path():
    return os.path.join(data_dir(), "state.json")


def blocklist_path():
    return os.environ.get("FOCUS_BLOCKLIST", os.path.join(data_dir(), "blocklist.txt"))


def certs_dir():
    return os.path.join(data_dir(), "certs")


def cert_paths():
    d = certs_dir()
    return os.path.join(d, "focus.pem"), os.path.join(d, "focus-key.pem")


# --------------------------------------------------------------------------
# Reading user-controlled files (the root daemon reads these)
# --------------------------------------------------------------------------

MAX_USER_FILE = 1024 * 1024


class UnsafeFile(OSError):
    pass


def owner_uid():
    """The uid that owns Focus's user files, from the launchd plist. Unset in
    the CLI and menu bar plugin, which only ever read as the user anyway."""
    v = os.environ.get("FOCUS_OWNER_UID", "")
    return int(v) if v.isdigit() else None


def read_user_bytes(path, max_bytes=MAX_USER_FILE):
    """Read a file the (unprivileged) user controls, safely enough for root:

    * no symlink as the last path component (O_NOFOLLOW),
    * must be a regular file (no FIFOs, devices or directories, which could
      block or never end), opened O_NONBLOCK so even a race can't hang us,
    * if FOCUS_OWNER_UID is set, must be owned by that user. A symlinked
      parent directory or a hard link to a root-only file fails this check,
    * at most `max_bytes`.

    Raises FileNotFoundError if missing, UnsafeFile / OSError otherwise.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        if e.errno == errno.ELOOP:  # the last component is a symlink
            raise UnsafeFile(f"{path} is a symlink; Focus only reads regular files") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFile(f"{path} is not a regular file")
        uid = owner_uid()
        if uid is not None and st.st_uid != uid:
            raise UnsafeFile(f"{path} is not owned by uid {uid}")
        if st.st_size > max_bytes:
            raise UnsafeFile(f"{path} is too large ({st.st_size} bytes)")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            total += len(b)
            if total > max_bytes:
                raise UnsafeFile(f"{path} is too large")
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_user_text(path, max_bytes=MAX_USER_FILE):
    # errors="replace": a bad byte just makes that line invalid (and skipped).
    return read_user_bytes(path, max_bytes).decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# Domains / blocklist
# --------------------------------------------------------------------------

_DOMAIN_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


def normalize_domain(raw):
    """Turn user input like 'https://www.YouTube.com/watch?v=1' into
    'youtube.com'. Returns None if the result is not a valid hostname.

    Validation is strict on purpose: these strings end up in /etc/hosts,
    written by a root process, so nothing but [a-z0-9.-] may get through.
    """
    s = raw.strip().lower()
    if not s:
        return None
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s)  # scheme
    s = re.split(r"[/?#]", s, 1)[0]  # path, query, fragment
    s = s.rsplit("@", 1)[-1]  # userinfo
    s = s.split(":", 1)[0]  # port
    s = s.strip(".")
    if s.startswith("www."):
        s = s[4:]
    if len(s) > 253 or not _DOMAIN_RE.fullmatch(s):
        return None
    labels = s.split(".")
    if any(len(label) > 63 or label.startswith("-") or label.endswith("-")
           for label in labels):
        return None
    if not re.search(r"[a-z]", labels[-1]):  # 1.2.3.4 is an address, not a site
        return None
    return s


def parse_blocklist(text):
    """Return the normalized, de-duplicated domains in a blocklist file.
    Blank lines, '#' comments and invalid entries are skipped."""
    seen = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        d = normalize_domain(line)
        if d and d not in seen:
            seen.append(d)
    return seen


def expand_domains(domains):
    """Each domain plus its www. variant (hosts files have no wildcards)."""
    out = []
    for d in domains:
        for v in (d, "www." + d):
            if v not in out:
                out.append(v)
    return out


def read_blocklist(path=None):
    path = path or blocklist_path()
    try:
        return parse_blocklist(read_user_text(path))
    except FileNotFoundError:
        return []


def blocklist_add(text, domains):
    """Append domains not already present. Returns (new_text, added)."""
    existing = parse_blocklist(text)
    added = [d for d in domains if d not in existing]
    if not added:
        return text, []
    if text and not text.endswith("\n"):
        text += "\n"
    text += "".join(d + "\n" for d in added)
    return text, added


def blocklist_remove(text, domains):
    """Remove lines whose entry normalizes to one of `domains`. Comments and
    other lines are preserved. Returns (new_text, removed)."""
    targets = set(domains)
    removed = []
    out = []
    for line in text.splitlines(keepends=True):
        entry = line.split("#", 1)[0].strip()
        d = normalize_domain(entry) if entry else None
        if d in targets:
            if d not in removed:
                removed.append(d)
            continue
        out.append(line)
    return "".join(out), removed


# --------------------------------------------------------------------------
# /etc/hosts managed block
# --------------------------------------------------------------------------


def render_block(domains):
    """The managed block for these (already-normalized) domains."""
    lines = [MARK_BEGIN,
             "# Managed by Focus. Do not edit by hand; run `focus off` instead."]
    for host in expand_domains(domains):
        lines.append(f"127.0.0.1\t{host}")
        lines.append(f"::1\t\t{host}")
    lines.append(MARK_END)
    return "\n".join(lines) + "\n"


def _is_begin(line):
    return line.strip().startswith("# >>> FOCUS BLOCK")


def _is_end(line):
    return line.strip().startswith("# <<< FOCUS BLOCK")


def strip_block(text):
    """Remove managed blocks from hosts text. Everything else is preserved
    byte-for-byte; text with no markers comes back unchanged.

    A complete block (begin..end) is removed along with the single blank
    separator line apply_block puts before it. A stray marker without its
    partner is removed on its own: we never delete unmarked lines on a guess.
    """
    lines = text.splitlines(keepends=True)
    drop = set()
    i = 0
    while i < len(lines):
        if _is_begin(lines[i]):
            j = next((k for k in range(i + 1, len(lines)) if _is_end(lines[k])
                      or _is_begin(lines[k])), None)
            if j is not None and _is_end(lines[j]):
                drop.update(range(i, j + 1))
                if i > 0 and lines[i - 1].strip() == "" and (i - 1) not in drop:
                    drop.add(i - 1)
                i = j + 1
                continue
            drop.add(i)  # orphan begin marker
        elif _is_end(lines[i]):
            drop.add(i)  # orphan end marker
        i += 1
    if not drop:
        return text
    return "".join(line for n, line in enumerate(lines) if n not in drop)


def apply_block(text, domains):
    """Hosts text with exactly one managed block for `domains` at the end
    (or none, if domains is empty). Idempotent."""
    base = strip_block(text)
    if not domains:
        return base
    if base and not base.endswith("\n"):
        base += "\n"
    return base + "\n" + render_block(domains)


def extract_block(text):
    """The managed block currently in `text`, or '' if there is none."""
    lines = []
    inside = False
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith("# >>> FOCUS BLOCK"):
            inside = True
        if inside:
            lines.append(line)
            if s.startswith("# <<< FOCUS BLOCK"):
                inside = False
    return "".join(lines)


def has_block(text):
    return "# >>> FOCUS BLOCK" in text


def atomic_write(path, data, mode=0o644, errors="strict"):
    """Write via temp file + rename in the same directory."""
    real = os.path.realpath(path)
    d = os.path.dirname(real)
    fd, tmp = tempfile.mkstemp(prefix=".focus-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors=errors) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# --------------------------------------------------------------------------
# Durations / time
# --------------------------------------------------------------------------

_DUR_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?$")


def parse_duration(s):
    """'25m' / '1h' / '1h30m' / '90' (minutes) -> seconds. Raises ValueError."""
    s = s.strip().lower().replace(" ", "")
    if s.isdigit():
        secs = int(s) * 60
    else:
        m = _DUR_RE.match(s)
        if not s or not m or not any(m.groups()):
            raise ValueError(f"can't understand duration {s!r} (try 25m, 2h, 1h30m)")
        secs = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60
    if secs <= 0:
        raise ValueError("duration must be more than zero")
    if secs > MAX_SESSION_SECONDS:
        raise ValueError("maximum is 7 days (168h). Use `focus on` for no end time.")
    return secs


def format_remaining(seconds):
    """Compact human form: '42m', '1h 05m', '<1m'."""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "<1m"
    minutes = (seconds + 59) // 60  # round up: '1m' left until it hits zero
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def format_clock(epoch):
    try:
        lt = time.localtime(epoch)
    except (OverflowError, OSError, ValueError):
        return "?"
    if time.localtime().tm_yday != lt.tm_yday or abs(epoch - time.time()) > 86400:
        return time.strftime("%a %H:%M", lt)
    return time.strftime("%H:%M", lt)


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

DEFAULT_STATE = {"active": False, "until": None, "started": None}


def load_state(path=None):
    path = path or state_path()
    try:
        raw = json.loads(read_user_text(path))
    except (ValueError, OSError):
        return dict(DEFAULT_STATE)
    state = dict(DEFAULT_STATE)
    if isinstance(raw, dict):
        state["active"] = raw.get("active") is True
        for k in ("until", "started"):
            v = raw.get(k)
            ok = (isinstance(v, (int, float)) and not isinstance(v, bool)
                  and math.isfinite(v) and 0 <= v < 4e9)
            state[k] = v if ok else None
        # A hand-edited end time far in the future is treated as "no end time".
        if state["until"] and state["until"] > time.time() + 366 * 86400:
            state["until"] = None
    return state


def save_state(state, path=None):
    path = path or state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = json.dumps({k: state.get(k) for k in DEFAULT_STATE}, indent=2) + "\n"
    atomic_write(path, data, mode=0o644)


def is_blocking(state, now=None):
    """Active and not past its end time."""
    now = time.time() if now is None else now
    if not state.get("active"):
        return False
    until = state.get("until")
    return until is None or until > now


def is_shortening(state, new_until, now=None):
    """Would replacing the current session with one ending at `new_until`
    (None = no end) end blocking earlier than it's currently set to?"""
    if not is_blocking(state, now):
        return False
    cur = state.get("until")
    if new_until is None:
        return False
    return cur is None or new_until < cur


# --------------------------------------------------------------------------
# Friction
# --------------------------------------------------------------------------


class FrictionCancelled(Exception):
    pass


def friction(reason, phrase=FRICTION_PHRASE, seconds=FRICTION_SECONDS,
             input_fn=input, sleep_fn=time.sleep, out=None, isatty=None):
    """Make the user retype a phrase and sit through a countdown.
    Raises FrictionCancelled on mismatch, Ctrl-C or no terminal."""
    out = out or sys.stdout
    tty = sys.stdin.isatty() if isatty is None else isatty
    if not tty:
        raise FrictionCancelled("this needs an interactive terminal")
    out.write(f"\n  {reason}\n\n  To continue, type exactly:\n\n      {phrase}\n\n")
    out.flush()
    try:
        typed = input_fn("  > ")
    except (KeyboardInterrupt, EOFError):
        out.write("\n")
        raise FrictionCancelled("cancelled")
    if typed.strip() != phrase:
        raise FrictionCancelled("phrase didn't match")
    out.write("\n  OK. Take a breath. Ctrl-C to change your mind.\n")
    try:
        for left in range(seconds, 0, -1):
            out.write(f"\r  Continuing in {left:2d}s… ")
            out.flush()
            sleep_fn(1)
    except KeyboardInterrupt:
        out.write("\n")
        raise FrictionCancelled("cancelled — still focused")
    out.write("\r" + " " * 30 + "\r")
    out.flush()


# --------------------------------------------------------------------------
# Certificates (mkcert, run as the user)
# --------------------------------------------------------------------------


def cert_names(domains):
    names = ["localhost", "127.0.0.1", "::1"]
    for d in domains:
        names += [d, "*." + d]
    return names


def _cert_stamp_path():
    return os.path.join(certs_dir(), "domains.txt")


def cert_is_stale(domains):
    cert, key = cert_paths()
    if not (os.path.exists(cert) and os.path.exists(key)):
        return True
    try:
        with open(_cert_stamp_path(), encoding="utf-8", errors="replace") as f:
            return f.read().split() != list(domains)
    except OSError:
        return True


def find_mkcert():
    for p in (os.environ.get("FOCUS_MKCERT"), "/opt/homebrew/bin/mkcert",
              "/usr/local/bin/mkcert"):
        if p and os.path.exists(p):
            return p
    from shutil import which
    return which("mkcert")


def manifest_value(key):
    try:
        with open(os.path.join(data_dir(), "install-manifest"), encoding="utf-8") as f:
            for line in f:
                k, _, v = line.rstrip("\n").partition("=")
                if k == key:
                    return v
    except OSError:
        pass
    return None


def generate_cert(domains):
    """(Re)issue the block page certificate for `domains`. Must run as the
    user who ran `mkcert -install`. Returns (ok, message)."""
    try:
        return _generate_cert(domains)
    except OSError as e:
        return False, f"couldn't write the certificate: {e}"


def _generate_cert(domains):
    import fcntl
    mk = find_mkcert()
    if not mk:
        return False, "mkcert not found (brew install mkcert)"
    env = dict(os.environ)
    caroot = manifest_value("CAROOT")  # the CA install.sh set up and trusted
    if caroot:
        env["CAROOT"] = caroot
    else:
        caroot = subprocess.run([mk, "-CAROOT"], capture_output=True, text=True,
                                env=env).stdout.strip()
    if not caroot or not os.path.exists(os.path.join(caroot, "rootCA.pem")):
        # Otherwise mkcert would quietly create a new CA that nothing trusts.
        return False, "no trusted mkcert CA found. Run `mkcert -install` (or ./install.sh)"
    d = certs_dir()
    os.makedirs(d, exist_ok=True)
    cert, key = cert_paths()
    with open(os.path.join(d, ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # CLI and menu bar plugin may race
        suffix = f".{os.getpid()}.tmp"
        tmp_cert, tmp_key = cert + suffix, key + suffix
        proc = subprocess.run(
            [mk, "-cert-file", tmp_cert, "-key-file", tmp_key, *cert_names(domains)],
            capture_output=True, text=True, env=env,
        )
        if proc.returncode != 0:
            for p in (tmp_cert, tmp_key):
                if os.path.exists(p):
                    os.unlink(p)
            return False, proc.stderr.strip() or "mkcert failed"
        os.chmod(tmp_key, 0o600)
        # Key first: the daemon reloads when the cert's mtime changes.
        os.replace(tmp_key, key)
        os.replace(tmp_cert, cert)
        atomic_write(_cert_stamp_path(), "\n".join(domains) + "\n")
    return True, f"certificate covers {len(domains)} domain(s)"


# --------------------------------------------------------------------------
# launchd
# --------------------------------------------------------------------------


def launchd_plist(python, daemon_dir, user_data_dir, blocklist, uid):
    return plistlib.dumps({
        "Label": LABEL,
        # -I: ignore PYTHON* env vars and user site; -S: skip site-packages
        # entirely. The daemon needs only the standard library.
        "ProgramArguments": [python, "-I", "-S", os.path.join(daemon_dir, "focusd.py")],
        "EnvironmentVariables": {
            "FOCUS_DATA_DIR": user_data_dir,
            "FOCUS_BLOCKLIST": blocklist,
            # The daemon reads only files this user owns (see read_user_bytes).
            "FOCUS_OWNER_UID": str(uid),
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "ExitTimeOut": 10,
        "StandardOutPath": LOG_PATH,
        "StandardErrorPath": LOG_PATH,
    })


def launchctl_disabled():
    """True if `focus quit` has disabled the daemon (persists across reboots)."""
    try:
        out = subprocess.run(["launchctl", "print-disabled", "system"],
                             capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    m = re.search(r'"%s"\s*=>\s*(\w+)' % re.escape(LABEL), out)
    return bool(m) and m.group(1) in ("disabled", "true")


def health(timeout=1.0):
    """Ask the daemon how it's doing. Returns a dict, or None if it's down."""
    import urllib.request
    url = f"http://127.0.0.1:{HTTP_PORT}{HEALTH_PATH}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
    try:
        with opener.open(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data if data.get("focus") is True else None
    except Exception:
        return None
