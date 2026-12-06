"""Integration test: runs the real focusd.py as an unprivileged process against
a scratch hosts file on high ports, so it needs no sudo and touches nothing
outside a temp directory."""

import http.client
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import focuslib as fl  # noqa: E402

HOSTS = "127.0.0.1\tlocalhost\n::1\tlocalhost\n"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_cert(certdir, cn):
    os.makedirs(certdir, exist_ok=True)
    cert, key = os.path.join(certdir, "focus.pem"), os.path.join(certdir, "focus-key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", f"/CN={cn}", "-keyout", key + ".tmp", "-out", cert + ".tmp"],
        check=True, capture_output=True)
    os.replace(key + ".tmp", key)
    os.replace(cert + ".tmp", cert)


def wait_until(pred, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


@unittest.skipUnless(shutil.which("openssl"), "openssl needed for the HTTPS test")
class TestDaemon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.hosts = os.path.join(self.tmp, "hosts")
        self.data = os.path.join(self.tmp, "data dir")  # space on purpose
        self.blocklist = os.path.join(self.tmp, "blocklist.txt")
        with open(self.hosts, "w") as f:
            f.write(HOSTS)
        with open(self.blocklist, "w") as f:
            f.write("youtube.com\nreddit.com\n")
        os.makedirs(self.data)
        make_cert(os.path.join(self.data, "certs"), "first")
        self.http, self.https = free_port(), free_port()
        self.log = open(os.path.join(self.tmp, "log"), "w+")
        self.start_daemon()
        self.assertTrue(wait_until(lambda: self.health() is not None), self.logtext())

    def start_daemon(self):
        env = dict(os.environ, FOCUS_HOSTS_FILE=self.hosts, FOCUS_DATA_DIR=self.data,
                   FOCUS_BLOCKLIST=self.blocklist, FOCUS_HTTP_PORT=str(self.http),
                   FOCUS_HTTPS_PORT=str(self.https), FOCUS_OWNER_UID=str(os.getuid()))
        # -B: don't leave __pycache__ in the repo (-I ignores PYTHONDONTWRITEBYTECODE)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-I", "-S", os.path.join(REPO, "focusd.py")],
            env=env, stdout=self.log, stderr=subprocess.STDOUT)

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.log.close()
        shutil.rmtree(self.tmp)

    def logtext(self):
        self.log.flush()
        with open(self.log.name) as f:
            return f.read()

    def set_state(self, active, until=None):
        fl.save_state({"active": active, "until": until, "started": time.time()},
                      os.path.join(self.data, "state.json"))

    def raw_hosts(self):
        with open(self.hosts, "rb") as f:
            return f.read()

    def hosts_text(self):
        with open(self.hosts) as f:
            return f.read()

    def get(self, host, path="/", https=False):
        if https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection("127.0.0.1", self.https, timeout=5, context=ctx)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", self.http, timeout=5)
        conn.request("GET", path, headers={"Host": host})
        peer = conn.sock.getpeercert(binary_form=True) if https else None
        r = conn.getresponse()
        body = r.read().decode()
        conn.close()
        return r.status, body, r.getheader("Cache-Control"), peer

    def health(self):
        try:
            _, body, _, _ = self.get("127.0.0.1", fl.HEALTH_PATH)
            return json.loads(body)
        except OSError:
            return None

    # ------------------------------------------------------------------

    def test_full_lifecycle(self):
        self.assertFalse(self.health()["blocking"])
        self.assertEqual(self.hosts_text(), HOSTS)

        # Session on -> block appears
        self.set_state(True)
        self.assertTrue(wait_until(lambda: fl.has_block(self.hosts_text())))
        self.assertIn("127.0.0.1\twww.reddit.com", self.hosts_text())
        self.assertTrue(self.hosts_text().startswith(HOSTS))
        self.assertTrue(self.health()["blocking"])

        # Block page over HTTP and HTTPS
        status, body, cache, _ = self.get("youtube.com:80")
        self.assertEqual(status, 200)
        self.assertIn("youtube.com is blocked", body)
        self.assertIn("focus off", body)
        self.assertIn("no end time", body)
        self.assertIn("no-store", cache)
        _, body, _, cert1 = self.get("www.reddit.com", "/r/all?x=1", https=True)
        self.assertIn("www.reddit.com is blocked", body)
        self.assertTrue(cert1)

        # Host header is escaped
        _, body, _, _ = self.get("<script>x</script>")
        self.assertNotIn("<script>x", body)
        self.assertIn("&lt;script&gt;", body)

        # Blocklist edit is picked up live
        with open(self.blocklist, "a") as f:
            f.write("x.com\n")
        self.assertTrue(wait_until(lambda: "\tx.com" in self.hosts_text()))

        # Cert is reloaded without a restart
        time.sleep(0.05)
        make_cert(os.path.join(self.data, "certs"), "second")
        self.assertTrue(wait_until(
            lambda: self.get("x.com", https=True)[3] != cert1, timeout=4))

        # Timed session that has already expired -> block removed
        self.set_state(True, until=time.time() - 1)
        self.assertTrue(wait_until(lambda: not fl.has_block(self.hosts_text())))
        self.assertEqual(self.hosts_text(), HOSTS)

        # Session on, then SIGTERM -> block removed on the way out
        self.set_state(True, until=time.time() + 600)
        self.assertTrue(wait_until(lambda: fl.has_block(self.hosts_text())))
        _, body, _, _ = self.get("youtube.com")
        self.assertIn("left", body)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=10), 0, self.logtext())
        self.assertEqual(self.hosts_text(), HOSTS)

        # ...and restored when it starts again (launchd KeepAlive behaviour)
        self.start_daemon()
        self.assertTrue(wait_until(lambda: fl.has_block(self.hosts_text())), self.logtext())

    def test_non_utf8_hosts_survives(self):
        raw = b"127.0.0.1\tlocalhost\n10.0.0.9\tcaf\xe9-nas\n"
        with open(self.hosts, "wb") as f:
            f.write(raw)
        self.set_state(True)
        self.assertTrue(wait_until(lambda: b"FOCUS BLOCK" in self.raw_hosts()),
                        self.logtext())
        self.set_state(False)
        self.assertTrue(wait_until(lambda: self.raw_hosts() == raw), self.logtext())

    def test_health_ignores_proxy_env(self):
        old = os.environ.get("http_proxy")
        os.environ["http_proxy"] = "http://127.0.0.1:9"  # nothing listens here
        try:
            import importlib
            importlib.reload(fl)
            fl.HTTP_PORT = self.http
            self.assertIsNotNone(fl.health())
        finally:
            if old is None:
                os.environ.pop("http_proxy", None)
            else:
                os.environ["http_proxy"] = old

    def test_https_without_cert_drops_connection_but_http_works(self):
        os.unlink(os.path.join(self.data, "certs", "focus.pem"))
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            self.get("youtube.com", https=True)
        self.assertIsNotNone(self.health())

    # ---- hostile files (the real daemon runs as root) ----------------------

    def test_symlinked_blocklist_is_refused_and_not_logged(self):
        secret = os.path.join(self.tmp, "secret.bin")
        with open(secret, "wb") as f:
            f.write(b"SECRET-BEGIN \x00\xff\xfe secret-host.example.com\n SECRET-END")
        os.unlink(self.blocklist)
        os.symlink(secret, self.blocklist)
        self.set_state(True)
        self.assertTrue(wait_until(lambda: (self.health() or {}).get("error")), self.logtext())
        h = self.health()
        self.assertIn("symlink", h["error"])
        self.get("youtube.com")  # page still served
        self.assertNotIn("SECRET", self.logtext())
        self.assertNotIn("secret-host", self.hosts_text())

    def test_bad_utf8_blocklist_keeps_health_up(self):
        with open(self.blocklist, "wb") as f:
            f.write(b"youtube.com\ncaf\xe9.com\nreddit.com\n")
        self.set_state(True)
        self.assertTrue(wait_until(lambda: (self.health() or {}).get("domains") == 2),
                        self.logtext())
        self.assertIsNone(self.health()["error"])
        self.assertIn("\treddit.com", self.hosts_text())

    def test_unreadable_blocklist_reports_error_not_down(self):
        os.chmod(self.blocklist, 0)
        try:
            self.set_state(True)
            self.assertTrue(wait_until(lambda: (self.health() or {}).get("error")),
                            self.logtext())
            self.assertTrue(self.health()["blocking"])
        finally:
            os.chmod(self.blocklist, 0o644)

    def test_fifo_state_does_not_wedge_shutdown(self):
        state = os.path.join(self.data, "state.json")
        os.unlink(state) if os.path.exists(state) else None
        os.mkfifo(state)
        time.sleep(2.5)  # at least one reconcile against the FIFO
        self.assertIsNotNone(self.health())
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=10), 0, self.logtext())

    def test_symlinked_key_is_refused(self):
        certs = os.path.join(self.data, "certs")
        other = os.path.join(self.tmp, "other")
        make_cert(other, "other")
        for name in ("focus.pem", "focus-key.pem"):
            os.unlink(os.path.join(certs, name))
            os.symlink(os.path.join(other, name), os.path.join(certs, name))
        self.assertTrue(wait_until(lambda: self.health() and not self.health()["https"]),
                        self.logtext())
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            self.get("youtube.com", https=True)


if __name__ == "__main__":
    unittest.main()
