#!/usr/bin/env python3
"""Focus daemon. Runs as root under launchd (com.focus.blocker).

* Every 2s it reconciles /etc/hosts with the desired state (state.json +
  blocklist.txt, both written by the user's `focus` CLI).
* It serves the "this site is blocked" page on 127.0.0.1 / ::1, ports 80 & 443.
* On SIGTERM (focus quit, uninstall, shutdown) it removes its block from
  /etc/hosts before exiting: if the daemon isn't running, nothing is blocked.
"""

import html
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Launched with `python -I`, which leaves the script's own directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import focuslib as fl  # noqa: E402

RECONCILE_INTERVAL = 2.0
HERE = os.path.dirname(os.path.realpath(__file__))
TEMPLATE_PATH = os.path.join(HERE, "blocked.html")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def describe(exc):
    """Exception -> short message. Never repr(): a UnicodeDecodeError's repr
    contains the raw bytes of whatever file was being read."""
    msg = f"{type(exc).__name__}: {exc}"
    return msg if len(msg) <= 200 else msg[:197] + "..."


# --------------------------------------------------------------------------
# /etc/hosts reconciliation
# --------------------------------------------------------------------------


def flush_dns():
    if os.geteuid() != 0:
        return  # dev/test runs against a scratch hosts file
    subprocess.run(["/usr/bin/dscacheutil", "-flushcache"], check=False)
    subprocess.run(["/usr/bin/killall", "-HUP", "mDNSResponder"], check=False,
                   stderr=subprocess.DEVNULL)


def _fingerprint(st):
    return (st.st_ino, st.st_mtime_ns, st.st_size)


# surrogateescape: a hosts file with stray non-UTF-8 bytes round-trips intact.
def read_hosts():
    """(text, fingerprint) of the hosts file."""
    with open(fl.HOSTS_PATH, encoding="utf-8", errors="surrogateescape") as f:
        fp = _fingerprint(os.fstat(f.fileno()))
        return f.read(), fp


class HostsChanged(Exception):
    """Someone else wrote /etc/hosts while we were working; retry next tick."""


def write_hosts_if_changed(new_text, current, fp):
    if new_text == current:
        return False
    # Don't clobber an edit another program (an editor, a VPN client, Docker)
    # made between our read and our write.
    if _fingerprint(os.stat(fl.HOSTS_PATH)) != fp:
        raise HostsChanged()
    fl.atomic_write(fl.HOSTS_PATH, new_text, mode=0o644, errors="surrogateescape")
    flush_dns()
    return True


def desired_domains(now=None):
    state = fl.load_state()
    if not fl.is_blocking(state, now):
        return state, []
    return state, fl.read_blocklist()


def reconcile():
    state, domains = desired_domains()
    current, fp = read_hosts()
    new = fl.apply_block(current, domains)
    try:
        changed = write_hosts_if_changed(new, current, fp)
    except HostsChanged:
        return state, domains  # try again in 2s
    if changed:
        if domains:
            log(f"blocking {len(domains)} domain(s)")
        else:
            log("block removed from hosts file")
    return state, domains


def remove_block():
    for _ in range(5):
        try:
            current, fp = read_hosts()
            if write_hosts_if_changed(fl.strip_block(current), current, fp):
                log("block removed from hosts file (shutting down)")
            return
        except HostsChanged:
            time.sleep(0.2)
        except Exception as e:  # never die halfway through cleanup silently
            log(f"ERROR removing block on shutdown: {describe(e)}")
            return
    log("ERROR removing block on shutdown: /etc/hosts kept changing")


# --------------------------------------------------------------------------
# Block page
# --------------------------------------------------------------------------


def load_template():
    try:
        with open(TEMPLATE_PATH, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<h1>{{HOST}} is blocked by Focus</h1><p>{{STATUS}}</p>"


def render_page(host):
    state = fl.load_state()
    now = time.time()
    if fl.is_blocking(state, now):
        until = state.get("until")
        if until:
            status = (f"Focus session ends at {fl.format_clock(until)} "
                      f"({fl.format_remaining(until - now)} left).")
        else:
            status = "Focus session has no end time."
    else:
        status = ("Blocking is off — this page is probably cached. "
                  "Reload in a few seconds.")
    page = load_template()
    page = page.replace("{{HOST}}", html.escape(host or "This site"))
    page = page.replace("{{STATUS}}", html.escape(status))
    return page


class Handler(BaseHTTPRequestHandler):
    server_version = "Focus"
    sys_version = ""
    timeout = 10  # also bounds the TLS handshake

    def log_message(self, fmt, *args):  # keep the log quiet
        pass

    def _host(self):
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):  # [::1]:443
            host = host[1:].split("]", 1)[0]
        else:
            host = host.split(":", 1)[0]
        return host.lower()

    def _send(self, code, body, ctype):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?", 1)[0] == fl.HEALTH_PATH:
            # Only cheap, non-raising work here: load_state never raises, and
            # the domain count comes from the last reconcile, so a broken
            # blocklist shows up as an error rather than as "server down".
            state = fl.load_state()
            body = json.dumps({
                "focus": True,
                "pid": os.getpid(),
                "blocking": fl.is_blocking(state),
                "until": state.get("until"),
                "domains": STATUS["domains"],
                "https": self.server.focus_https_ok(),
                "error": STATUS["error"],
            })
            return self._send(200, body, "application/json")
        self._send(200, render_page(self._host()), "text/html; charset=utf-8")

    do_HEAD = do_GET

    def do_POST(self):
        self.do_GET()

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST


def _load_context(cert_pem, key_pem):
    """SSLContext from in-memory PEM bytes. load_cert_chain only takes paths,
    so copy the (already safely read) bytes into a private root-only dir
    rather than letting OpenSSL open the user's files itself."""
    d = tempfile.mkdtemp(prefix="focus-cert-")  # mode 0700
    try:
        paths = []
        for name, data in (("cert.pem", cert_pem), ("key.pem", key_pem)):
            p = os.path.join(d, name)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            paths.append(p)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*paths)
        return ctx
    finally:
        shutil.rmtree(d, ignore_errors=True)


class CertStore:
    """Holds the current SSLContext; reloads when mkcert rewrites the cert."""

    def __init__(self):
        self._lock = threading.Lock()
        self._mtime = None
        self._ctx = None

    def context(self):
        cert, key = fl.cert_paths()
        try:
            # lstat: a symlink or FIFO gets a fingerprint too, and is then
            # rejected by read_user_bytes below without ever being opened.
            sc, sk = os.lstat(cert), os.lstat(key)
        except OSError:
            return None
        mtime = (sc.st_mtime_ns, sk.st_mtime_ns, sc.st_ino, sk.st_ino)
        with self._lock:
            if mtime == self._mtime:
                return self._ctx
        # Read and parse outside the lock, so one slow load can't wedge every
        # connection and health check behind it.
        try:
            ctx = _load_context(fl.read_user_bytes(cert), fl.read_user_bytes(key))
            log("loaded block page certificate")
        except (ssl.SSLError, OSError) as e:
            log(f"could not load certificate: {describe(e)}")
            ctx = None
        with self._lock:
            self._ctx, self._mtime = ctx, mtime
            return ctx


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, addr, family, certs=None):
        self.address_family = family
        self.certs = certs
        super().__init__(addr, Handler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()

    def focus_https_ok(self):
        return CERTS.context() is not None

    def get_request(self):
        sock, addr = self.socket.accept()
        if self.certs is None:
            return sock, addr
        ctx = self.certs.context()
        if ctx is None:
            sock.close()
            raise OSError("no certificate yet")  # dropped by socketserver
        # The handshake happens lazily in the handler thread, so one slow
        # client can't stall the accept loop.
        return ctx.wrap_socket(sock, server_side=True,
                               do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        # TLS handshake failures, resets, timeouts: normal noise, not logged.
        exc = sys.exc_info()[1]
        if not isinstance(exc, (OSError, ssl.SSLError)):
            log(f"error serving block page: {describe(exc)}")


CERTS = CertStore()
# Result of the last reconcile, for the health endpoint and `focus status`.
STATUS = {"domains": 0, "error": None}


def start_servers():
    servers = []
    for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
        for port, certs in ((fl.HTTP_PORT, None), (fl.HTTPS_PORT, CERTS)):
            try:
                srv = Server((host, port), family, certs)
            except OSError as e:
                log(f"could not listen on [{host}]:{port}: {e}")
                continue
            t = threading.Thread(target=srv.serve_forever, daemon=True,
                                 name=f"{host}:{port}")
            t.start()
            servers.append(srv)
            log(f"serving block page on [{host}]:{port}")
    return servers


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------


def main():
    stop = threading.Event()

    def on_signal(signum, _frame):
        log(f"received signal {signum}, shutting down")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)

    log(f"focusd starting (pid {os.getpid()}, data {fl.data_dir()}, "
        f"blocklist {fl.blocklist_path()}, hosts {fl.HOSTS_PATH})")
    servers = start_servers()
    if not servers:
        log("no listeners could start; exiting")
        return 1

    try:
        while not stop.is_set():
            try:
                _, domains = reconcile()
                STATUS["domains"] = len(domains)
                if STATUS["error"]:
                    log("reconcile recovered")
                STATUS["error"] = None
            except Exception as e:
                msg = describe(e)
                if msg != STATUS["error"]:  # log once per distinct error, not every 2s
                    log(f"reconcile error: {msg}")
                STATUS["error"] = msg
            stop.wait(RECONCILE_INTERVAL)
    finally:
        remove_block()
        for srv in servers:
            srv.server_close()
        log("focusd stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
