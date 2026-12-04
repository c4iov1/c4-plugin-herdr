#!/usr/bin/env python3
"""Unit tests for media path discovery. Run: python3 test_viewer.py"""
import os
import tempfile
import unittest

import viewer


class ExtractPaths(unittest.TestCase):
    def test_claude_code_image_line(self):
        text = "  [image] output/khai-concepts/106/vistas-01/vistas.png (1.5MB)"
        self.assertEqual(viewer.extract_paths(text), ["output/khai-concepts/106/vistas-01/vistas.png"])

    def test_various_forms(self):
        text = (
            "Saved to /tmp/a b/x.GIF? no. Saved `/tmp/a b/y.gif`.\n"
            "see ./out/clip.mp4, and file:///Users/me/pic.jpeg: done\n"
            "url https://example.com/z.png and (docs/shot.webp)\n"
        )
        got = viewer.extract_paths(text)
        self.assertIn("/tmp/a b/y.gif", got)
        self.assertIn("./out/clip.mp4", got)
        self.assertIn("/Users/me/pic.jpeg", got)
        self.assertIn("docs/shot.webp", got)

    def test_ignores_non_media(self):
        self.assertEqual(viewer.extract_paths("edit src/main.py and README.md"), [])


class FindMedia(unittest.TestCase):
    def test_resolves_relative_and_orders_by_last_mention(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "out"))
            for name in ("a.png", "out/b.gif"):
                open(os.path.join(d, name), "wb").close()
            text = "a.png\nout/b.gif\nmissing.png\na.png\n"
            got = viewer.find_media(text, [d])
            self.assertEqual(got, [(os.path.join(d, "out/b.gif"), False),
                                   (os.path.join(d, "a.png"), False)])

    def test_shown_media_beats_cited_paths(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("shown.png", "cited.gif", "old.png"):
                open(os.path.join(d, name), "wb").close()
            text = ("  [image] old.png (1MB)\n"
                    "  [image] shown.png (2MB)\n"
                    "used cited.gif as reference\n")
            got = viewer.find_media(text, [d])
            # last item is what opens first: the newest "[image]" line, not the later prose
            self.assertEqual([os.path.basename(p) for p, _ in got], ["cited.gif", "old.png", "shown.png"])
            self.assertEqual([sh for _, sh in got], [False, True, True])

    def test_marker_must_precede_path(self):
        self.assertEqual(viewer.extract_mentions("a.png then [image] b.png"),
                         [("a.png", False), ("b.png", True)])


class LastReply(unittest.TestCase):
    RULE = "─" * 40

    def test_takes_text_after_last_prompt_and_drops_input_box(self):
        text = "\n".join([
            "❯ first question", "⏺ old answer", "  › [image] old.png (1KB)",
            "❯ second question", "⏺ Bash(python3 gen.py)", "  › [image] new.png (2KB)", "⏺ done",
            self.RULE, "❯ half typed a.png", self.RULE, "  status line",
        ])
        reply = viewer.last_reply(text)
        self.assertIn("new.png", reply)
        self.assertNotIn("old.png", reply)
        self.assertNotIn("half typed", reply)

    def test_no_prompt_marker(self):
        self.assertIsNone(viewer.last_reply("plain shell output\nfoo.png\n"))


class ReadKeys(unittest.TestCase):
    def feed(self, data):
        r, w = os.pipe()
        os.write(w, data)
        os.close(w)
        saved = os.dup(0)
        os.dup2(r, 0)
        try:
            return viewer.read_keys(0.1)
        finally:
            os.dup2(saved, 0)
            os.close(r)

    def test_terminal_replies_are_not_escape(self):
        # DA1 reply (sent after chafa probes) and a kitty graphics ack must not close the viewer
        self.assertEqual(self.feed(b"\x1b[?62;22c\x1b_Gi=1;OK\x1b\\"), [])

    def test_keys(self):
        self.assertEqual(self.feed(b" \x1b[C\x1b[27u\x1b"), ["space", "right", "esc", "esc"])


if __name__ == "__main__":
    unittest.main()
