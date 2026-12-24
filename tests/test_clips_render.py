import array
import os
import random
import shutil
import subprocess
import tempfile
import time
import unittest
import wave
from unittest import mock

from PIL import Image

from clips import render


class TestFirstSampleClock(unittest.TestCase):
    LOG = ("Input #0, pulse, from 'clips.monitor':\n  Duration: N/A, start: 1763485123.456789, bitrate: 1536 kb/s\n"
           "  Stream #0:0: Audio: pcm_s16le, 48000 Hz, stereo, s16, 1536 kb/s\n")

    def test_reads_the_sound_input(self):
        self.assertEqual(render.first_sample_clock(self.LOG), 1763485123.456789)

    def test_none_without_it(self):
        self.assertIsNone(render.first_sample_clock("Output #0, wav, to 'sound.wav':"))


class TestSyncPoints(unittest.TestCase):
    SEEN = [(1763485124.0, 5000.0, 2922.6), (1763485125.0, 5001.0, 2923.1)]   # (wall, monotonic, demo time)

    def test_wall_clock_start(self):
        self.assertEqual(render.sync_points(self.SEEN, 1763485123.5), [(0.5, 2922.6), (1.5, 2923.1)])

    def test_monotonic_start(self):
        self.assertEqual(render.sync_points(self.SEEN, 4999.75), [(0.25, 2922.6), (1.25, 2923.1)])


class TestSoundOffset(unittest.TestCase):
    """Claps at demo times 100 and 103, in a noisy stereo recording that started at demo time 98.5."""

    def record(self, path, claps):
        noise, rate = random.Random(1), 48000
        sound = [noise.gauss(0, 3000) for _ in range(6 * rate)]
        for at in claps:
            for i, x in enumerate(render.clap_samples(rate)):
                sound[int(at * rate) + i] += 9000 * x
        with wave.open(path, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(array.array("h", (max(-32768, min(32767, int(x))) for x in sound for _ in "lr")).tobytes())

    def offset(self, claps):
        sync = [(i / 10 + 0.25 * (i % 3), 98.6 + i / 10) for i in range(50)]   # markers: roughly right, some late
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sound.wav")
            self.record(path, claps)
            return render.sound_offset(path, sync, (100.0, 103.0))

    def test_lines_up_on_the_claps(self):
        offset, drift = self.offset([1.5, 4.5])
        self.assertAlmostEqual(offset, -98.5, delta=0.002)
        self.assertAlmostEqual(drift, 0.0, delta=0.002)

    def test_drift(self):
        self.assertAlmostEqual(self.offset([1.5, 4.7])[1], 0.2, delta=0.002)

    def test_one_clap_is_enough_none_leaves_the_markers(self):
        self.assertAlmostEqual(self.offset([4.5])[0], -98.5, delta=0.002)
        offset, drift = self.offset([])
        self.assertAlmostEqual(offset, -98.6, delta=0.01)
        self.assertIsNone(drift)


class TestWaitingLimit(unittest.TestCase):
    def test_follows_the_free_memory(self):
        self.assertEqual(render.waiting_limit(12e9, 6.2e6), render.MAX_WAITING)
        self.assertEqual(render.waiting_limit(3.1e9, 6.2e6), 200)
        self.assertEqual(render.waiting_limit(0, 6.2e6), 10)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class TestFrameEncoder(unittest.TestCase):
    def test_encodes_every_frame_and_deletes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames, out = os.path.join(tmp, "frames"), os.path.join(tmp, "out.mkv")
            os.makedirs(frames)
            encoder = render._FrameEncoder(frames, out)
            encoder.start()
            for i in range(1, 31):
                Image.new("RGB", (64, 48), (i * 8, 0, 0)).save(os.path.join(frames, f"f{i:05d}.bmp"))
            deadline = time.time() + 20
            while encoder.count < 29 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(os.listdir(frames), ["f00030.bmp"])   # may still be being written
            encoder.ended.set()
            encoder.join(20)
            self.assertIsNone(encoder.error)
            self.assertEqual((encoder.count, os.listdir(frames)), (30, []))
            n = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                                         "stream=nb_read_frames,r_frame_rate", "-of", "csv=p=0", out], text=True)
            self.assertEqual(n.strip(), "60/1,30")


class TestScratch(unittest.TestCase):
    def test_links_replace_the_old_demo_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            hl, scratch = os.path.join(tmp, "hl"), os.path.join(tmp, "scratch")
            os.makedirs(os.path.join(hl, "cstrike"))
            old = os.path.join(hl, "cstrike", render.DEMO_NAME + ".dem")
            open(old, "w").close()
            with mock.patch.object(render, "HL", hl), mock.patch.object(render, "SCRATCH", scratch):
                try:
                    render._prepare_scratch()
                except OSError as e:
                    self.skipTest(f"no links here: {e}")
                demo_path, frames = render._prepare_scratch()   # again, over its own links
                self.assertTrue(os.path.islink(old))
                open(os.path.join(hl, "cstrike", render.FRAMES_LINK, "f00001.bmp"), "w").close()
                self.assertEqual(os.listdir(frames), ["f00001.bmp"])
                self.assertEqual(os.path.dirname(demo_path), scratch)
                render.clear_scratch()
                self.assertFalse(os.path.exists(scratch))
                self.assertEqual(os.listdir(os.path.join(hl, "cstrike")), [])


class TestMissingFile(unittest.TestCase):
    def test_model(self):
        err = render.RenderError("CS couldn't play the demo: Cannot continue without model "
                                 "sprites/arabian_servers_sign.spr, disconnecting.")
        self.assertEqual(render.missing_file(err), "sprites/arabian_servers_sign.spr")

    def test_other_errors_and_unsafe_paths(self):
        self.assertIsNone(render.missing_file(render.RenderError("CS did not reach the moment within 400 s")))
        self.assertIsNone(render.missing_file("Cannot continue without model ../../etc/passwd, disconnecting."))
        self.assertIsNone(render.missing_file("Cannot continue without model /etc/passwd, disconnecting."))


class TestHideSpectatorBar(unittest.TestCase):
    RES = ('"Resource/UI/SpectatorGUI.res"\n{\n\t"TopBar"\n\t{\n\t\t"visible"\t\t"1"\n\t\t"tall"\t\t\t"66"\n'
           '\t\t"enabled"\t\t"0"\n\t}\n}\n')

    def test_hidden_ui(self):
        out = render.hidden_ui(self.RES)
        self.assertIn('"visible"\t\t"0"', out)
        self.assertIn('"tall"\t\t\t"0"', out)
        self.assertIn('"enabled"\t\t"0"', out)
        self.assertTrue(out.rstrip().endswith(render.HIDDEN_MARK))

    def test_patches_once_and_keeps_the_original(self):
        with tempfile.TemporaryDirectory() as hl:
            ui = os.path.join(hl, "cstrike", "resource", "UI")
            os.makedirs(ui)
            for name in render.SPECTATOR_UI:
                with open(os.path.join(ui, name), "w", encoding="latin1") as fh:
                    fh.write(self.RES)
            with mock.patch.object(render, "HL", hl):
                self.assertTrue(render.hide_spectator_bar())
                first = open(os.path.join(ui, "Spectator.res"), encoding="latin1").read()
                self.assertTrue(render.hide_spectator_bar())      # already hidden: unchanged
                self.assertEqual(open(os.path.join(ui, "Spectator.res"), encoding="latin1").read(), first)
                self.assertEqual(open(os.path.join(ui, "Spectator.res.orig"), encoding="latin1").read(), self.RES)
                os.remove(os.path.join(ui, "Spectator.res"))
                self.assertFalse(render.hide_spectator_bar())     # no layout file: the bar can't be hidden


class TestStartWait(unittest.TestCase):
    def test_waits_until_the_moment(self):
        self.assertAlmostEqual(render.start_wait(495.0, 495.8), 0.8)

    def test_a_little_late_starts_at_once(self):
        self.assertEqual(render.start_wait(496.2, 495.8), 0.0)
        self.assertEqual(render.start_wait(183.1, 181.3), 0.0)

    def test_too_late_is_an_error(self):
        with self.assertRaises(render.RenderError):
            render.start_wait(500.0, 495.8)


class TestWriteConfig(unittest.TestCase):
    def test_brightness_is_set_before_the_demo_loads(self):
        with tempfile.TemporaryDirectory() as hl:
            os.makedirs(os.path.join(hl, "cstrike"))
            with mock.patch.object(render, "HL", hl), mock.patch.object(render, "BRIGHTNESS", "1.5"), \
                    mock.patch.object(render, "GAMMA", "2.6"):
                render.write_config()
            with open(os.path.join(hl, "cstrike", "clipfind.cfg")) as fh:
                lines = fh.read().splitlines()
        self.assertIn("brightness 1.5", lines)
        self.assertIn("gamma 2.6", lines)
        self.assertLess(lines.index("gamma 2.6"), lines.index("playdemo " + render.DEMO_NAME))
        self.assertTrue(lines[0].startswith("alias clipmovie "))   # the demo runs it
        self.assertIn(render.CROSSHAIR_ON, lines)   # a render never starts with the last one's crosshair hidden
        self.assertIn("cl_crosshair_translucent 1", lines)


def kill(t, w, k=5):
    return {"t": t, "k": k, "w": w}


class TestSniperCrosshair(unittest.TestCase):
    def test_from_weapon_lines(self):
        weapons = [(10.0, "awp"), (14.0, "deagle"), (20.0, "scout"), (21.0, "scout")]
        self.assertEqual(render.sniper_spans(weapons, [], [], 5), [(10.0, 14.0), (20.0, None)])
        self.assertEqual(render.sniper_spans([(3.0, "ak47")], [], [kill(4, "awp")], 5), [])   # lines win
        self.assertEqual(render.crosshair_commands([(10.0, 14.0), (20.0, None)]),
                         [(10.0, 'cl_crosshair_color "0 0 0"'), (14.0, 'cl_crosshair_color "50 250 50"'),
                          (20.0, 'cl_crosshair_color "0 0 0"')])

    def test_older_demo_quick_switch_to_the_deagle(self):
        # A real clip (times from its start): two quick 5s before it (AWP out), three AWP kills, then a quick switch:
        # Deagle out at 8.37, AWP back at 8.74.
        anims = [(-10.73, 5), (-10.73, 3), (-10.31, 2), (-9.97, 5), (-9.67, 3), (-8.2, 0), (-7.74, 5), (-6.23, 0),
                 (-4.82, 5), (-3.23, 0), (-1.55, 5), (-1.36, 5), (0.16, 0), (6.58, 0), (8.37, 5), (8.74, 5),
                 (10.22, 0)]
        kills = [kill(3.0, "awp"), kill(4.59, "awp"), kill(8.33, "awp")]
        self.assertEqual(render.sniper_spans([], [], kills, 5, -12, 12.8, anims), [(-1.55, 8.37), (8.74, None)])

    def test_older_demo_other_weapons(self):
        anims = [(1.0, 2),                 # AK-47 draw
                 (5.0, 5), (9.0, 5),       # AWP draw (a kill follows), then a 5 with no AWP after it: the Deagle
                 (20.0, 5), (20.5, 4)]     # a 5 then a reload, then a zoom: the AWP
        kills = [kill(7.0, "awp")]
        self.assertEqual(render.sniper_spans([], [(22.0, 40)], kills, 5, 0, 30, anims), [(5.0, 9.0), (20.0, None)])

    def test_older_demo_without_animations(self):
        kills = [kill(10.0, "awp"), kill(20.0, "ak47"), kill(30.0, "awp")]
        # Opens with the AWP; the AK kill ends it; the next AWP kill came out at most GUESS_BEFORE earlier.
        self.assertEqual(render.sniper_spans([], [], kills, 5, 0, 60),
                         [(0, 20.0), (30.0 - render.GUESS_BEFORE, None)])
        self.assertEqual(render.sniper_spans([], [], [kill(10.0, "ak47")], 5, 0, 60), [])


if __name__ == "__main__":
    unittest.main()
