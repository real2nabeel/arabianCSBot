import os
import shutil
import subprocess
import tempfile
import unittest

from clips import brighten


class TestStrength(unittest.TestCase):
    def test_only_dark_clips_are_lifted(self):
        self.assertEqual(brighten.strength(11), 1.0)
        self.assertEqual(brighten.strength(brighten.NORMAL), 0.0)
        self.assertEqual(brighten.strength(120), 0.0)
        self.assertEqual(brighten.strength(None), 0.0)
        self.assertTrue(0 < brighten.strength(38) < 1)

    def test_curve(self):
        self.assertEqual(brighten.curve(0), "")
        self.assertEqual(brighten.curve(1), "curves=all='0/0.000 0.055/0.145 0.18/0.350 0.45/0.610 1/1.000',format=yuv420p")


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class TestLight(unittest.TestCase):
    def video(self, *parts):
        """A video of (colour, seconds) parts."""
        path = os.path.join(self.tmp.name, "v.mp4")
        inputs = [x for c, s in parts for x in ("-f", "lavfi", "-i", f"color=c={c}:s=1920x1080:r=30:d={s}")]
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", f"concat=n={len(parts)}", "-c:v", "libx264",
                        "-preset", "ultrafast", "-pix_fmt", "yuv420p", path], check=True)
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_reads_the_light_before_the_kill(self):
        v = self.video(("0x101010", 2), ("0x909090", 2))        # dark, then bright
        self.assertLess(brighten.light(v, [1.9], "1920:936:0:0"), brighten.DARK)
        self.assertGreater(brighten.light(v, [3.5], "1920:936:0:0"), brighten.NORMAL)

    def test_blue_tint_is_not_counted(self):
        v = self.video(("0x909090", 1), ("0x080840", 1))
        self.assertGreater(brighten.light(v, [0.9, 1.9], "1920:936:0:0"), brighten.NORMAL)
        self.assertIsNone(brighten.light(v, [], "1920:936:0:0"))


if __name__ == "__main__":
    unittest.main()
