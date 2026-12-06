import io
import os
import plistlib
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import focuslib as fl  # noqa: E402

HOSTS = """##
# Host Database
##
127.0.0.1\tlocalhost
255.255.255.255\tbroadcasthost
::1             localhost
"""


class TestDomains(unittest.TestCase):
    def test_normalize(self):
        cases = {
            "youtube.com": "youtube.com",
            "  YouTube.COM ": "youtube.com",
            "https://www.youtube.com/watch?v=abc": "youtube.com",
            "http://user@reddit.com:8080/r/x": "reddit.com",
            "old.reddit.com": "old.reddit.com",
            "news.ycombinator.com.": "news.ycombinator.com",
            "www.x.com": "x.com",
        }
        for raw, want in cases.items():
            self.assertEqual(fl.normalize_domain(raw), want, raw)

    def test_normalize_rejects_trailing_newline(self):
        self.assertIsNone(fl.normalize_domain("evil.com\n/"))

    def test_normalize_rejects_garbage(self):
        for raw in ["", "localhost", "foo bar.com", "evil.com\n127.0.0.1 x",
                    "a_b.com", "-bad.com", "bad-.com", "*.reddit.com", "..",
                    "x" * 64 + ".com", "1.2.3.4", "10.0.0.1"]:
            self.assertIsNone(fl.normalize_domain(raw), repr(raw))

    def test_parse_blocklist(self):
        text = "# comment\nyoutube.com\n\nwww.youtube.com  # dup\nReddit.com\nnot valid\n"
        self.assertEqual(fl.parse_blocklist(text), ["youtube.com", "reddit.com"])

    def test_expand(self):
        self.assertEqual(fl.expand_domains(["a.com", "b.org"]),
                         ["a.com", "www.a.com", "b.org", "www.b.org"])

    def test_blocklist_add_remove_preserve_comments(self):
        text = "# header\nyoutube.com\n# keep me\nreddit.com  # inline\n"
        new, added = fl.blocklist_add(text, ["x.com", "youtube.com"])
        self.assertEqual(added, ["x.com"])
        self.assertTrue(new.startswith(text))
        self.assertTrue(new.endswith("x.com\n"))

        new2, removed = fl.blocklist_remove(new, ["reddit.com", "nope.com"])
        self.assertEqual(removed, ["reddit.com"])
        self.assertIn("# header", new2)
        self.assertIn("# keep me", new2)
        self.assertEqual(fl.parse_blocklist(new2), ["youtube.com", "x.com"])

    def test_blocklist_add_without_trailing_newline(self):
        new, _ = fl.blocklist_add("a.com", ["b.com"])
        self.assertEqual(new, "a.com\nb.com\n")


class TestHostsBlock(unittest.TestCase):
    def test_apply_and_strip_roundtrip(self):
        blocked = fl.apply_block(HOSTS, ["youtube.com"])
        self.assertIn(fl.MARK_BEGIN, blocked)
        self.assertIn("127.0.0.1\tyoutube.com", blocked)
        self.assertIn("::1\t\twww.youtube.com", blocked)
        self.assertTrue(blocked.startswith(HOSTS))
        self.assertEqual(fl.strip_block(blocked), HOSTS)

    def test_apply_replaces_not_duplicates(self):
        once = fl.apply_block(HOSTS, ["a.com"])
        twice = fl.apply_block(once, ["b.com"])
        self.assertEqual(twice.count(fl.MARK_BEGIN), 1)
        self.assertNotIn("a.com", twice)
        self.assertIn("b.com", twice)
        self.assertEqual(fl.apply_block(twice, ["b.com"]), twice)  # idempotent

    def test_apply_empty_removes(self):
        self.assertEqual(fl.apply_block(fl.apply_block(HOSTS, ["a.com"]), []), HOSTS)

    def test_strip_leaves_other_lines(self):
        text = HOSTS + "10.0.0.5 nas.local\n"
        blocked = fl.apply_block(text, ["a.com"])
        stripped = fl.strip_block(blocked + "192.168.1.1 router\n")
        self.assertIn("nas.local", stripped)
        self.assertIn("router", stripped)
        self.assertNotIn("FOCUS", stripped)

    def test_strip_block_in_middle(self):
        text = "a\n" + fl.render_block(["x.com"]) + "b\n"
        self.assertEqual(fl.strip_block(text), "a\nb\n")

    def test_no_block_is_byte_for_byte(self):
        for text in ["127.0.0.1 localhost\n\n\n", "127.0.0.1 localhost", "", "\n",
                     "a\r\nb\r\n"]:
            self.assertEqual(fl.strip_block(text), text)
            self.assertEqual(fl.apply_block(text, []), text)

    def test_roundtrip_with_trailing_blank_lines(self):
        text = "127.0.0.1 localhost\n\n\n"
        blocked = fl.apply_block(text, ["a.com"])
        self.assertEqual(fl.apply_block(blocked, ["a.com"]), blocked)
        self.assertEqual(fl.strip_block(blocked), text)

    def test_orphan_begin_marker_keeps_following_lines(self):
        text = "a\n# >>> FOCUS BLOCK (managed) >>>\n10.0.0.5 nas\nb\n"
        self.assertEqual(fl.strip_block(text), "a\n10.0.0.5 nas\nb\n")
        out = fl.apply_block(text, ["x.com"])
        self.assertIn("10.0.0.5 nas", out)
        self.assertEqual(out.count(fl.MARK_BEGIN), 1)
        self.assertEqual(fl.apply_block(out, ["x.com"]), out)

    def test_orphan_end_marker(self):
        self.assertEqual(fl.strip_block("a\n# <<< FOCUS BLOCK <<<\nb\n"), "a\nb\n")

    def test_two_blocks_both_removed(self):
        text = "a\n" + fl.render_block(["x.com"]) + "b\n" + fl.render_block(["y.com"])
        self.assertEqual(fl.strip_block(text), "a\nb\n")

    def test_extract(self):
        blocked = fl.apply_block(HOSTS, ["a.com"])
        self.assertEqual(fl.extract_block(blocked), fl.render_block(["a.com"]))
        self.assertEqual(fl.extract_block(HOSTS), "")
        self.assertFalse(fl.has_block(HOSTS))
        self.assertTrue(fl.has_block(blocked))

    def test_strip_matches_uninstall_sed(self):
        # uninstall.sh uses: sed '/# >>> FOCUS BLOCK/,/# <<< FOCUS BLOCK/d'
        import subprocess
        blocked = fl.apply_block(HOSTS, ["a.com", "b.com"])
        out = subprocess.run(["sed", "/# >>> FOCUS BLOCK/,/# <<< FOCUS BLOCK/d"],
                             input=blocked, capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), HOSTS.strip())

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "hosts")
            fl.atomic_write(p, "hello\n")
            with open(p) as f:
                self.assertEqual(f.read(), "hello\n")
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o644)
            self.assertEqual(os.listdir(d), ["hosts"])


class TestTime(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(fl.parse_duration("25m"), 25 * 60)
        self.assertEqual(fl.parse_duration("2h"), 2 * 3600)
        self.assertEqual(fl.parse_duration("1h30m"), 90 * 60)
        self.assertEqual(fl.parse_duration("90"), 90 * 60)
        self.assertEqual(fl.parse_duration(" 1H 5M "), 65 * 60)
        self.assertEqual(fl.parse_duration("168h"), 7 * 24 * 3600)
        for bad in ["", "abc", "0", "0m", "1d", "m", "h", "-5m", "1.5h", "169h",
                    "99999999999999h"]:
            with self.assertRaises(ValueError, msg=bad):
                fl.parse_duration(bad)

    def test_format_remaining(self):
        self.assertEqual(fl.format_remaining(0), "<1m")
        self.assertEqual(fl.format_remaining(59), "<1m")
        self.assertEqual(fl.format_remaining(60), "1m")
        self.assertEqual(fl.format_remaining(61), "2m")
        self.assertEqual(fl.format_remaining(42 * 60), "42m")
        self.assertEqual(fl.format_remaining(65 * 60), "1h 05m")


class TestState(unittest.TestCase):
    def test_load_missing_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            self.assertEqual(fl.load_state(p), fl.DEFAULT_STATE)
            with open(p, "w") as f:
                f.write("{not json")
            self.assertEqual(fl.load_state(p), fl.DEFAULT_STATE)
            with open(p, "w") as f:
                f.write('{"active": "yes", "until": "soon"}')
            self.assertEqual(fl.load_state(p), fl.DEFAULT_STATE)

    def test_load_rejects_absurd_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            for raw in ['{"active": true, "until": Infinity}',
                        '{"active": true, "until": NaN}',
                        '{"active": true, "until": 1e300}',
                        '{"active": true, "until": -5}']:
                with open(p, "w") as f:
                    f.write(raw)
                st = fl.load_state(p)
                self.assertTrue(st["active"], raw)
                self.assertIsNone(st["until"], raw)  # treated as no end time
            with open(p, "w") as f:
                f.write('{"active": true, "until": 3999999999}')
            self.assertIsNone(fl.load_state(p)["until"])  # > 1 year out

    def test_format_clock_never_raises(self):
        import time as _t
        self.assertEqual(len(fl.format_clock(_t.time() + 60)), 5)
        self.assertEqual(fl.format_clock(1e300), "?")

    def test_save_load(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "state.json")
            s = {"active": True, "until": 1000.5, "started": 10}
            fl.save_state(s, p)
            self.assertEqual(fl.load_state(p), s)

    def test_is_blocking(self):
        self.assertFalse(fl.is_blocking({"active": False, "until": None}, 0))
        self.assertTrue(fl.is_blocking({"active": True, "until": None}, 0))
        self.assertTrue(fl.is_blocking({"active": True, "until": 100}, 99))
        self.assertFalse(fl.is_blocking({"active": True, "until": 100}, 100))

    def test_is_shortening(self):
        on_forever = {"active": True, "until": None}
        on_until_100 = {"active": True, "until": 100}
        self.assertFalse(fl.is_shortening({"active": False}, 50, 0))
        self.assertFalse(fl.is_shortening(on_forever, None, 0))
        self.assertTrue(fl.is_shortening(on_forever, 50, 0))
        self.assertTrue(fl.is_shortening(on_until_100, 50, 0))
        self.assertFalse(fl.is_shortening(on_until_100, 150, 0))
        self.assertFalse(fl.is_shortening(on_until_100, None, 0))
        self.assertFalse(fl.is_shortening(on_until_100, 50, 200))  # already expired


class TestFriction(unittest.TestCase):
    def run_friction(self, typed, interrupt_at=None):
        ticks = []

        def sleep(_):
            ticks.append(1)
            if interrupt_at is not None and len(ticks) == interrupt_at:
                raise KeyboardInterrupt

        fl.friction("why", input_fn=lambda _: typed, sleep_fn=sleep,
                    out=io.StringIO(), isatty=True, seconds=5)
        return len(ticks)

    def test_success_counts_down(self):
        self.assertEqual(self.run_friction(fl.FRICTION_PHRASE), 5)

    def test_wrong_phrase(self):
        with self.assertRaises(fl.FrictionCancelled):
            self.run_friction("i am choosing to break my focus")

    def test_ctrl_c_during_countdown(self):
        with self.assertRaises(fl.FrictionCancelled):
            self.run_friction(fl.FRICTION_PHRASE, interrupt_at=3)

    def test_no_tty(self):
        with self.assertRaises(fl.FrictionCancelled):
            fl.friction("why", isatty=False, out=io.StringIO())


class TestMisc(unittest.TestCase):
    def test_cert_names(self):
        names = fl.cert_names(["a.com"])
        self.assertEqual(names, ["localhost", "127.0.0.1", "::1", "a.com", "*.a.com"])

    def test_plist(self):
        data = plistlib.loads(fl.launchd_plist(
            "/usr/bin/python3", "/usr/local/libexec/focus",
            "/Users/me/Library/Application Support/Focus", "/repo/blocklist.txt", 501))
        self.assertEqual(data["Label"], fl.LABEL)
        self.assertEqual(data["ProgramArguments"],
                         ["/usr/bin/python3", "-I", "-S", "/usr/local/libexec/focus/focusd.py"])
        self.assertTrue(data["KeepAlive"])
        self.assertEqual(data["EnvironmentVariables"]["FOCUS_DATA_DIR"],
                         "/Users/me/Library/Application Support/Focus")
        self.assertEqual(data["EnvironmentVariables"]["FOCUS_OWNER_UID"], "501")


class TestPaths(unittest.TestCase):
    def test_blocklist_lives_in_data_dir_by_default(self):
        env = {k: os.environ.pop(k) for k in ("FOCUS_BLOCKLIST", "FOCUS_DATA_DIR") if k in os.environ}
        try:
            os.environ["FOCUS_DATA_DIR"] = "/tmp/focus-data"
            self.assertEqual(fl.blocklist_path(), "/tmp/focus-data/blocklist.txt")
            os.environ["FOCUS_BLOCKLIST"] = "/elsewhere/list.txt"
            self.assertEqual(fl.blocklist_path(), "/elsewhere/list.txt")
        finally:
            os.environ.pop("FOCUS_BLOCKLIST", None)
            os.environ.pop("FOCUS_DATA_DIR", None)
            os.environ.update(env)

    def test_starter_blocklist_parses(self):
        path = os.path.join(fl.REPO_DIR, "blocklist.default.txt")
        with open(path) as f:
            self.assertIn("youtube.com", fl.parse_blocklist(f.read()))


class TestReadUserFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.f = os.path.join(self.tmp, "f")
        with open(self.f, "w") as fh:
            fh.write("youtube.com\n")
        self.old = os.environ.pop("FOCUS_OWNER_UID", None)

    def tearDown(self):
        if self.old is not None:
            os.environ["FOCUS_OWNER_UID"] = self.old
        else:
            os.environ.pop("FOCUS_OWNER_UID", None)
        shutil.rmtree(self.tmp)

    def test_reads_regular_file(self):
        self.assertEqual(fl.read_user_text(self.f), "youtube.com\n")

    def test_symlink_refused(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.f, link)
        with self.assertRaises(fl.UnsafeFile):
            fl.read_user_bytes(link)
        self.assertEqual(fl.load_state(link), fl.DEFAULT_STATE)

    def test_fifo_refused_without_blocking(self):
        fifo = os.path.join(self.tmp, "fifo")
        os.mkfifo(fifo)
        with self.assertRaises(fl.UnsafeFile):
            fl.read_user_bytes(fifo)

    def test_directory_refused(self):
        with self.assertRaises(OSError):
            fl.read_user_bytes(self.tmp)

    def test_wrong_owner_refused(self):
        os.environ["FOCUS_OWNER_UID"] = str(os.getuid() + 1)
        with self.assertRaises(fl.UnsafeFile):
            fl.read_user_bytes(self.f)
        os.environ["FOCUS_OWNER_UID"] = str(os.getuid())
        self.assertTrue(fl.read_user_bytes(self.f))

    def test_size_cap(self):
        with self.assertRaises(fl.UnsafeFile):
            fl.read_user_bytes(self.f, max_bytes=3)

    def test_bad_utf8_is_replaced(self):
        with open(self.f, "wb") as fh:
            fh.write(b"caf\xe9.com\nreddit.com\n")
        self.assertEqual(fl.read_blocklist(self.f), ["reddit.com"])


if __name__ == "__main__":
    unittest.main()
