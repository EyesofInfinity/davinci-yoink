"""The standalone command: JSON results, one retry after a yt-dlp update, and a bounded wait for Resolve."""
import contextlib, io, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import davinci_yoink as dy


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            dy._main(argv)
        except SystemExit as e:
            return e.code, out.getvalue()
    return None, out.getvalue()


class Cli(unittest.TestCase):
    def test_json_reports_each_link_and_the_exit_code(self):
        def fake(url, *a):
            if "bad" in url:
                raise RuntimeError("no such video")
            return __file__, "A title"
        with mock.patch.object(dy, "download", fake):
            code, text = run(["get", "https://x/good", "https://x/bad", "--json"])
        rows = [json.loads(l) for l in text.splitlines()]
        self.assertEqual((code, [r["ok"] for r in rows]), (1, [True, False]))
        self.assertEqual(rows[0]["file"], __file__)

    def test_a_bare_link_downloads(self):
        with mock.patch.object(dy, "download", lambda *a: (__file__, "t")):
            self.assertEqual(run(["https://x/good"]), (0, __file__ + "\n"))


class Retry(unittest.TestCase):
    def go(self, updated, error="old yt-dlp"):
        calls = []

        def fetch(*a):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError(error)
            return os.path.join(a[2], "v.mp4"), "t"
        with tempfile.TemporaryDirectory() as t, mock.patch.object(dy, "_fetch", fetch), \
                mock.patch.object(dy, "ytdlp_env", lambda: {"PATH": ""}), \
                mock.patch.object(dy, "SYSTEM", "Windows"), mock.patch.object(dy.shutil, "which", lambda *a, **k: "x"), \
                mock.patch.object(dy, "update_ytdlp", lambda *a: updated):
            try:
                dy.download("u", folder=t, status=lambda s: None)
            except RuntimeError:
                return len(calls), False
        return len(calls), True

    def test_retries_once_after_an_update(self):
        self.assertEqual(self.go(True), (2, True))

    def test_no_second_try_when_nothing_was_updated(self):
        self.assertEqual(self.go(False), (1, False))

    def test_a_passing_403_gets_a_second_try(self):
        self.assertEqual(self.go(False, "HTTP Error 403: Forbidden"), (2, True))


class HungResolve(unittest.TestCase):
    def test_a_hang_ends_with_a_message(self):
        with mock.patch.object(dy.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            ok, msg = dy.send_to_resolve("f")
        self.assertFalse(ok)
        self.assertIn("did not answer", msg)


if __name__ == "__main__":
    unittest.main()
