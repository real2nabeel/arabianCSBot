import unittest

from clips import demo


class TestEncode(unittest.TestCase):
    def test_types(self):
        # byte, short, long, angle (1/256 turn), coord (1/8 unit), entity
        self.assertEqual(demo.encode_args("1:40"), bytes([40]))
        self.assertEqual(demo.encode_args("3:4096"), bytes([0x00, 0x10]))
        self.assertEqual(demo.encode_args("3:-1"), bytes([0xFF, 0xFF]))
        self.assertEqual(demo.encode_args("4:4098"), bytes([0x02, 0x10, 0, 0]))
        self.assertEqual(demo.encode_args("5:90.0"), bytes([64]))
        self.assertEqual(demo.encode_args("6:-12.5"), bytes([0x9C, 0xFF]))
        self.assertEqual(demo.encode_args("8:5"), bytes([5, 0]))
        self.assertEqual(demo.encode_args(""), b"")

    def test_unknown_type(self):
        with self.assertRaises(ValueError):
            demo.encode_args("9:1")

    def test_string(self):
        # StatusIcon: show, sprite name, colour
        self.assertEqual(demo.encode_args("1:1,7:number_3,1:150,1:225,1:0"),
                         bytes([1]) + b"number_3\x00" + bytes([150, 225, 0]))


class TestUserMessage(unittest.TestCase):
    TABLE = {"SetFOV": (95, 1), "ScreenFade": (98, 10), "Varying": (60, 255)}

    def test_fixed_size(self):
        fade = "3:4096,3:512,3:0,1:255,1:255,1:255,1:255"
        self.assertEqual(demo._user_message(self.TABLE, "ScreenFade", fade),
                         bytes([98, 0x00, 0x10, 0x00, 0x02, 0, 0, 255, 255, 255, 255]))
        self.assertEqual(demo._user_message(self.TABLE, "SetFOV", "1:10"), bytes([95, 10]))

    def test_wrong_size_or_unknown_is_dropped(self):
        self.assertEqual(demo._user_message(self.TABLE, "SetFOV", "1:10,1:5"), b"")
        self.assertEqual(demo._user_message(self.TABLE, "Nope", "1:1"), b"")

    def test_variable_size_gets_a_length(self):
        self.assertEqual(demo._user_message(self.TABLE, "Varying", "1:7,1:8"), bytes([60, 2, 7, 8]))

    def test_table_from_demo_bytes(self):
        data = b"xx" + bytes([39, 95, 1]) + b"SetFOV\x00" + b"\x00" * 9 + bytes([39, 71, 12]) + b"Damage\x00"
        self.assertEqual(demo.user_messages(data), {"SetFOV": (95, 1), "Damage": (71, 12)})


def _demo_bytes(times, table_msg, extra=None):
    """A minimal demo: one directory entry holding a network frame at each time, then the end frame."""
    import struct
    frames = b""
    for i, t in enumerate(times):
        msg = (table_msg if i == 0 else b"") + (extra or {}).get(i, b"") + b"\x01"   # svc_nop
        frames += struct.pack("<Bfi", 1, t, i) + b"\x00" * demo.FRAME_INFO_LEN + struct.pack("<i", len(msg)) + msg
    frames += struct.pack("<Bfi", 5, times[-1], len(times))
    offset = demo.HEADER_LEN
    diroff = offset + len(frames)
    header = bytearray(b"HLDEMO\x00\x00" + b"\x00" * (demo.HEADER_LEN - 8))
    struct.pack_into("<i", header, demo.HEADER_LEN - 4, diroff)
    entry = bytearray(demo.ENTRY_LEN)
    struct.pack_into("<ii", entry, 84, offset, len(frames))
    return bytes(header) + frames + struct.pack("<i", 1) + bytes(entry)


class TestBots(unittest.TestCase):
    @staticmethod
    def userinfo(slot, name, bot):
        info = f"\\name\\{name}\\topcolor\\1" + ("\\*bot\\1" if bot else "\\*sid\\7656") + "\\model\\sas"
        return bytes([demo.SVC_UPDATEUSERINFO, slot]) + b"\x01\x02\x03\x04" + info.encode() + b"\x00"

    def test_kills_of_bots_are_marked(self):
        import os
        import tempfile
        times = [i * 0.5 for i in range(8)]
        kill = "\x08[clips] kill t=1.00 k={k} v={v} hs=0 w=ak47 kt=1 vt=2\t{kn}\t{vn}\x00"
        lines = {0: self.userinfo(2, "Chris", True) + self.userinfo(3, "Melo", False) + self.userinfo(4, "Ho!", False),
                 2: kill.format(k=4, v=3, kn="Melo", vn="Chris").encode(),
                 3: kill.format(k=3, v=4, kn="Chris", vn="Melo").encode(),
                 4: self.userinfo(2, "Damo", False),                 # a player took the bot's slot
                 5: kill.format(k=4, v=3, kn="Melo", vn="Damo").encode()}
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.dem")
            open(src, "wb").write(_demo_bytes(times, b"", extra=lines))
            got = demo.scan(src)
        self.assertEqual([(k["vn"], k["vb"], k["kb"]) for k in got["kills"]],
                         [("Chris", 1, 0), ("Melo", 0, 1), ("Damo", 0, 0)])
        self.assertEqual(got["version"], demo.SCAN_VERSION)


class TestSyncMarkers(unittest.TestCase):
    TEXTMSG = bytes([39, 77, 255]) + b"TextMsg\x00"

    def test_console_text(self):
        table = {"TextMsg": (77, 255)}
        self.assertEqual(demo.console_text(table, "hi"), bytes([77, 4, 2]) + b"hi\x00")
        self.assertEqual(demo.console_text({}, "hi"), b"")

    def test_follow_adds_markers_until_the_moment(self):
        import os
        import re
        import tempfile
        times = [i * 0.25 for i in range(13)]   # 0 .. 3 s
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes(times, self.TEXTMSG))
            demo.follow(src, dst, entity=3, t0=10, t1=11, sync_until=2.0)
            out = open(dst, "rb").read()
            marks = [float(x) for x in re.findall(rb"\[clipsync\] ([0-9.]+)", out)]
            # none in the frame that registers TextMsg, then every half second until the moment
            self.assertEqual(marks, [0.25, 0.75, 1.25, 1.75])
            self.assertEqual(demo.SYNC_RE.findall("x[clipsync] 1.50y"), ["1.50"])
            self.assertEqual(demo.SYNC_RE.findall("[clipsync] 230.25.\n[clipsync] 7"), ["230.25", "7"])
            # with sync_end: every SYNC_FINE (0.1 s, here every frame of 0.25 s) from the moment on, until sync_end
            demo.follow(src, dst, entity=3, t0=10, t1=11, sync_until=2.0, sync_end=2.8)
            out = open(dst, "rb").read()
            marks = [float(x) for x in re.findall(rb"\[clipsync\] ([0-9.]+)", out)]
            self.assertEqual(marks, [0.25, 0.75, 1.25, 1.75, 2.25, 2.5, 2.75])
            demo.follow(src, dst, entity=3, t0=10, t1=11, commands=(1.0, "host_framerate 0;echo ==SLOW=="))
            out = open(dst, "rb").read()
            self.assertEqual(out.count(b"\x09host_framerate 0;echo ==SLOW==\n\x00"), 1)
            # still a readable demo with the same frames
            self.assertEqual([round(t, 2) for _, _, t, m in demo._frames(out, demo.HEADER_LEN, len(out)) if m],
                             times)


class TestAnimDelay(unittest.TestCase):
    def test_animation_goes_in_a_later_frame(self):
        import os
        import tempfile
        times = [i * 0.02 for i in range(20)]          # a frame every 20 ms
        line = b"\x08[clips] anim t=5.00 p=3 a=5 b=0\x00"   # in the frame at 0.10 s
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes(times, b"", extra={5: line}))
            demo.follow(src, dst, entity=3, t0=0, t1=1)
            out = open(dst, "rb").read()
            frames = [(round(t, 2), out[m:fe]) for _, fe, t, m in demo._frames(out, demo.HEADER_LEN, len(out)) if m]
            with_anim = [t for t, body in frames if bytes([demo.SVC_WEAPONANIM, 5, 0]) in body]
            self.assertEqual(with_anim, [0.16])   # 0.10 + ANIM_DELAY, the first frame at or after 0.15


class TestOverlays(unittest.TestCase):
    def test_zooms_and_bars_of_the_followed_player(self):
        import os
        import tempfile
        times = [i * 0.1 for i in range(20)]
        lines = {3: b"\x08[clips] msg t=1.00 p=3 n=SetFOV a=1:40\x00",
                 4: b"\x08[clips] msg t=1.00 p=3 n=SetFOV a=1:40\x00",          # HLTV repeating a line
                 5: b"\x08[clips] msg t=1.10 p=4 n=SetFOV a=1:10\x00",          # another player
                 8: b"\x08[clips] msg t=1.20 p=3 n=BarTime a=3:5\x00",
                 12: b"\x08[clips] msg t=1.30 p=3 n=BarTime2 a=3:10,3:40\x00",
                 15: b"\x08[clips] msg t=1.40 p=3 n=SetFOV a=1:90\x00"}
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.dem")
            open(src, "wb").write(_demo_bytes(times, b"", extra=lines))
            got = demo.overlays(src, entity=3, t0=0, t1=5)
        self.assertEqual(got["zooms"], [(0.3, 40), (1.5, 90)])
        self.assertEqual(got["bars"], [(0.8, 5, 0), (1.2, 10, 40)])
        self.assertEqual(got["weapons"], [])

    def test_weapons_start_with_the_one_held(self):
        import os
        import tempfile
        times = [i * 0.1 for i in range(20)]
        lines = {1: b"\x08[clips] weapon t=1.00 p=3 w=ak47\x00",
                 2: b"\x08[clips] weapon t=1.10 p=3 w=awp\x00",       # before the window: held when it starts
                 6: b"\x08[clips] weapon t=1.50 p=4 w=knife\x00",     # another player
                 9: b"\x08[clips] weapon t=1.80 p=3 w=deagle\x00"}
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.dem")
            open(src, "wb").write(_demo_bytes(times, b"", extra=lines))
            got = demo.overlays(src, entity=3, t0=0.5, t1=5)
        self.assertEqual(got["weapons"], [(0.5, "awp"), (0.9, "deagle")])


class TestCommands(unittest.TestCase):
    def test_several_commands_go_in_at_their_times(self):
        import os
        import tempfile
        times = [i * 0.5 for i in range(8)]
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes(times, b""))
            demo.follow(src, dst, entity=3, t0=10, t1=11,
                        commands=[(2.0, "crosshair 1"), (0.9, "crosshair 0"), (0.1, "echo a")])
            out = open(dst, "rb").read()
        frames = [(round(t, 2), out[m:m + 200]) for _, _, t, m in demo._frames(out, demo.HEADER_LEN, len(out)) if m]
        at = {cmd: next(t for t, body in frames if b"\x09" + cmd + b"\n\x00" in body)
              for cmd in (b"echo a", b"crosshair 0", b"crosshair 1")}
        self.assertEqual(at, {b"echo a": 0.5, b"crosshair 0": 1.0, b"crosshair 1": 2.0})

    def test_a_list_of_one_command(self):
        import os
        import tempfile
        times = [i * 0.5 for i in range(8)]
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes(times, b""))
            demo.follow(src, dst, entity=3, t0=10, t1=11, commands=[(1.0, "echo a")])
            out = open(dst, "rb").read()
        self.assertEqual(out.count(b"\x09echo a\n\x00"), 1)


class TestHudAndSounds(unittest.TestCase):
    def test_hud_text_matches_the_engine(self):
        # A HUD message to everyone from a real demo (miscstats' last man: channel 3, effect 0):
        real = bytes.fromhex("17 1d 03 00 e0 28 0c 00 00 ff ff 00 ff ff fa 00 80 00 26 00 00 06") + b"A vs. 6 CTS\x00"
        line = b"[clips] hud t=12.00 p=0 c=0,255,255 x=-8192 y=3112 e=0 f=1536 h=1536 i=128 o=38 n=3\tA vs. 6 CTS"
        self.assertEqual(demo.hud_text(demo._HUD.search(line)), real)

    def test_hud_text_effect_2_and_line_breaks(self):
        line = b"[clips] hud t=1.00 p=4 c=1,2,3 x=409 y=4096 e=2 f=5 h=1536 i=2 o=25 n=1\tone\\ntwo"
        out = demo.hud_text(demo._HUD.search(line))
        self.assertEqual(out[:3], bytes([23, 29, 1]))
        self.assertTrue(out.endswith(bytes([5, 0]) + b"one\ntwo\x00"))   # fx time 5/256 s, then the text

    def test_sound_commands(self):
        self.assertEqual(demo.sound_command(b'SPK "AQS/headshot"'), b'\x09spk "AQS/headshot"\n\x00')
        self.assertEqual(demo.sound_command(b"spk misc/oneandonly"), b'\x09spk "misc/oneandonly"\n\x00')
        self.assertEqual(demo.sound_command(b'spk "vox/twenty seconds until explosion"'),
                         b'\x09spk "vox/twenty seconds until explosion"\n\x00')
        self.assertEqual(demo.sound_command(b'mp3 play "sound/AQS/x.mp3"'), b'\x09mp3 play "sound/AQS/x.mp3"\n\x00')
        for bad in (b'spk "a";quit', b"quit", b'spk "../../x"', b"bind mouse1 kill", b'spk ""'):
            self.assertEqual(demo.sound_command(bad), b"", bad)

    def test_follow_puts_back_the_followed_players_and_everyones(self):
        import os
        import tempfile
        times = [i * 0.1 for i in range(10)]
        hud = "\x08[clips] hud t={t} p={p} c=0,255,0 x=-8192 y=1228 e=0 f=256 h=256 i=25 o=25 n=2\t{text}\x00"
        cmd = '\x08[clips] cmd t={t} p={p}\tspk "AQS/{s}"\x00'
        lines = {2: (hud.format(t=1, p=3, text="Healed +15 HP") + hud.format(t=1, p=4, text="Healed +40 HP")).encode(),
                 3: (cmd.format(t=2, p=3, s="headshot") + cmd.format(t=2, p=5, s="humiliation")
                     + cmd.format(t=3, p=0, s="triplekill")).encode(),
                 4: cmd.format(t=2, p=3, s="headshot").encode()}   # HLTV repeating a line: put back once
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes(times, b"", extra=lines))
            demo.follow(src, dst, entity=3, t0=0, t1=1)
            out = open(dst, "rb").read()
        self.assertEqual(out.count(b"Healed +15 HP\x00"), 2)   # the line and the HUD message
        self.assertEqual(out.count(b"Healed +40 HP\x00"), 1)   # someone else's: only the line
        self.assertEqual(out.count(b'\x09spk "AQS/headshot"\n\x00'), 1)
        self.assertEqual(out.count(b'\x09spk "AQS/triplekill"\n\x00'), 1)
        self.assertEqual(out.count(b'\x09spk "AQS/humiliation"\n\x00'), 0)

    def test_status_icon_goes_back_in(self):
        import os
        import tempfile
        table = bytes([39, 107, 255]) + b"StatusIcon\x00"
        line = b"\x08[clips] msg t=1.00 p=3 n=StatusIcon a=1:1,7:number_2,1:50,1:225,1:0\x00"
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes([0.0, 0.1, 0.2], table, extra={1: line}))
            demo.follow(src, dst, entity=3, t0=0, t1=1)
            out = open(dst, "rb").read()
        self.assertIn(bytes([107, 13, 1]) + b"number_2\x00" + bytes([50, 225, 0]), out)


    def test_dhud_text_matches_amxx(self):
        # AMX Mod X's UTIL_DHudMessage: length, DRC_CMD_MESSAGE, effect, colour as b | g << 8 | r << 16, then the floats
        # x, y, fade in, fade out, hold, fx time and the text.
        import struct
        line = (b"[clips] dhud t=5.00 p=3 c=0,255,0 x=-1.0000 y=0.8000 e=0 f=6.00 h=3.00 i=0.10 o=0.20"
                b"\tREVIVING Bob")
        want = (bytes([51, 31 + 12, 6, 0]) + struct.pack("<I", 0x00FF00)
                + struct.pack("<6f", -1.0, 0.8, 0.1, 0.2, 3.0, 6.0) + b"REVIVING Bob\x00")
        self.assertEqual(demo.dhud_text(demo._DHUD.search(line)), want)

    def test_empty_dhud_clears_all(self):
        line = b"[clips] dhud t=5.00 p=3 c=0,0,0 x=-1.0000 y=-1.0000 e=0 f=0.00 h=0.00 i=0.00 o=0.00\t"
        out = demo.dhud_text(demo._DHUD.search(line))
        self.assertEqual(len(out), 8 * 33)
        self.assertEqual(out[:4], bytes([51, 31, 6, 0]))

    def test_send_audio_and_dhud_go_back_in(self):
        import os
        import tempfile
        table = bytes([39, 100, 255]) + b"SendAudio\x00"
        lines = {1: b"\x08[clips] msg t=1.00 p=3 n=SendAudio a=1:3,7:rt/revive_start.wav,3:100\x00",
                 2: (b"\x08[clips] dhud t=1.00 p=3 c=0,255,0 x=-1.0000 y=0.8000 e=0 f=6.00 h=3.00 i=0.10 o=0.20"
                     b"\tREVIVING Bob\x00"
                     b"\x08[clips] dhud t=1.00 p=4 c=0,255,0 x=-1.0000 y=0.8000 e=0 f=6.00 h=3.00 i=0.10 o=0.20"
                     b"\tBob IS REVIVING YOU\x00")}
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "a.dem"), os.path.join(tmp, "b.dem")
            open(src, "wb").write(_demo_bytes([0.0, 0.1, 0.2], table, extra=lines))
            demo.follow(src, dst, entity=3, t0=0, t1=1)
            out = open(dst, "rb").read()
        self.assertIn(bytes([100, 23, 3]) + b"rt/revive_start.wav\x00" + bytes([100, 0]), out)
        self.assertIn(bytes([51, 31 + 12, 6, 0]), out)
        self.assertEqual(out.count(b"REVIVING Bob\x00"), 2)          # the line and the director text
        self.assertEqual(out.count(b"Bob IS REVIVING YOU\x00"), 1)   # someone else's: only the line


if __name__ == "__main__":
    unittest.main()
