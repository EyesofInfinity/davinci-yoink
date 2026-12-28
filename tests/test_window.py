"""The window: links picked out of text, plain error words, one progress for picture and sound, and its states."""
import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import davinci_yoink as dy

LINK = "https://www.youtube.com/watch?v=abc&t=5"


class Links(unittest.TestCase):
    def test_found_in_shared_text(self):
        for text in (LINK, f"  '{LINK}' ", f"Look at this: {LINK}\nsent from my phone"):
            self.assertEqual(dy.find_link(text), LINK)
        self.assertEqual(dy.find_link("vimeo.com/123"), "https://vimeo.com/123")

    def test_plain_words_are_no_link(self):
        for text in ("", None, "hello there", "e.g. this"):
            self.assertIsNone(dy.find_link(text))


class Errors(unittest.TestCase):
    def test_plain_words(self):
        for said, head in (("ERROR: [youtube] x: Private video. Sign in if you've been granted access", "needs a sign-in"),
                           ("ERROR: [youtube] x: Sign in to confirm you're not a bot", "wants a break"),
                           ("ERROR: Unsupported URL: https://example.com/", "No video"),
                           ("ERROR: [youtube] x: Video unavailable", "gone"),
                           ("ERROR: Failed to resolve 'x' ([Errno 11001] getaddrinfo failed)", "No connection"),
                           ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "said no")):
            self.assertIn(head, dy.plain_error("yt-dlp failed: " + said)[0])

    def test_unknown_errors_keep_their_own_words(self):
        self.assertEqual(dy.plain_error("yt-dlp failed: ERROR: [x] Odd thing | more")[1], "Odd thing")


class Progress(unittest.TestCase):
    def test_picture_and_sound_count_as_one(self):
        w = dy._Whole()
        w.sizes([[900, 100], [None, None]])
        self.assertAlmostEqual(w.at("50.0%", "450", "10", "45", "137")["part"], .45)
        now = w.at("50.0%", "50", "10", "5", "140")
        self.assertAlmostEqual(now["part"], .95)
        self.assertEqual((now["have"], now["total"], now["left"]), (950, 1000, 5))

    def test_unknown_sizes_and_numbers(self):
        w = dy._Whole()
        w.sizes([[None, None], None])
        self.assertAlmostEqual(w.at("100%", "NA", "NA", "NA", "a")["part"], .9)
        self.assertIsNone(w.at("N/A", "NA", "NA", "NA", "a"))


class Stop(unittest.TestCase):
    def test_a_stop_before_it_began_still_ends_it(self):
        job, proc = dy._Job(lambda *a: None), mock.Mock(pid=1)
        proc.poll.return_value = 0
        job.stop()
        job.started(proc)
        self.assertTrue(job.stopped and proc.poll.called)


class States(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter
            tkinter.Tk().destroy()
        except Exception:
            self.skipTest("no display")
        self.clip = ""
        for p in (mock.patch.object(dy, "check", lambda **k: {"problems": []}),
                  mock.patch.object(dy._Window, "_clipboard", lambda w: self.clip)):
            p.start()
            self.addCleanup(p.stop)

    def open(self, resolve=None):
        w = dy._Window(resolve)
        self.addCleanup(w._close)
        return w

    def test_a_clipboard_link_is_offered_and_never_started(self):
        self.clip = LINK
        with mock.patch.object(dy, "download") as get:
            w = self.open()
            w.root.update()
        self.assertEqual((w.url.get(), w.state), (LINK, "idle"))
        get.assert_not_called()
        w._clear()
        w._offer()
        self.assertEqual(w.url.get(), "")                       # cleared once, not offered again

    def test_paste_replaces_the_field(self):
        w = self.open()
        w.url.set("old words")
        self.clip = "watch " + LINK
        w._paste()
        self.assertEqual(w.url.get(), LINK)

    def test_failed_keeps_the_link(self):
        w = self.open()
        w.url.set(LINK)
        with mock.patch.object(dy._Window, "_thread"):
            w._start()
            self.assertEqual(w.state, "work")
            w._on_failed("yt-dlp failed: ERROR: [youtube] x: Video unavailable")
        self.assertEqual((w.state, w.url.get()), ("failed", LINK))
        w._fit(900)                                             # a resize must not bring the hidden button back
        self.assertEqual((w.b_dir.c.winfo_manager(), w.b_copy.c.winfo_manager()), ("", "grid"))

    def test_late_news_from_a_stopped_download_is_ignored(self):
        w = self.open()
        w.url.set(LINK)
        with mock.patch.object(dy._Window, "_thread"):
            w._start()
            job = w.job
            w._stop()
        job.tell("failed", "x")
        w._poll()
        self.assertEqual((w.state, w.head), ("idle", "Stopped"))

    def test_closes_when_resolve_is_gone(self):
        resolve = mock.Mock()
        resolve.GetProductName.return_value = None
        w = dy._Window(resolve)
        w._watch()
        with self.assertRaises(Exception):
            w.root.winfo_exists()


if __name__ == "__main__":
    unittest.main()
