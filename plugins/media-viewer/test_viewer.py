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
            self.assertEqual(got, [os.path.join(d, "out/b.gif"), os.path.join(d, "a.png")])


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
