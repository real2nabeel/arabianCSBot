"""Reading and editing GoldSrc (HLTV) demo files.

A demo is a header, a list of "directory entries" (sections) and, inside each section, a stream of frames. Network
frames carry the raw server messages, which is where the clip_highlights plugin's hidden console lines end up:

  [clips] mark <id> t=<game clock>             one per highlight
  [clips] round <n> t=<game clock>             one per round start
  [clips] kill t=.. k=.. v=.. hs=.. w=.. kt=.. vt=..<TAB>killer<TAB>victim
  [clips] anim t=.. p=<slot> a=<animation> b=<body>   every weapon animation (the game sends these only to the
                                                     weapon's owner, so HLTV wouldn't have them otherwise)
  [clips] weapon t=.. p=<slot> w=<name>              the weapon a player switched to (plugin 1.2 and later)

``scan`` finds the mark/round/kill lines with their demo time, and marks kills of and by bots: the engine's
svc_updateuserinfo for a bot carries "\\*bot\\1", so the scan keeps track of which player slots are bots.
``follow`` writes a copy of a demo that makes HLTV's
camera follow one player in first person during a time window (it appends HLTV director messages to every frame in
the window; the game obeys them because spec_autodirector is on by default), and turns that player's anim lines
into real weapon animation messages, so switching, reloading and knife attacks animate.

  [clips] msg t=.. p=<slot> n=<name> a=<type>:<value>,...   a message the game sent to that player only
                                                            (SetFOV, ScreenFade, ScreenShake, Damage, StatusIcon)

``follow`` rebuilds the followed player's messages byte for byte (AMX Mod X argument types, encoded the way the
engine writes them) using the message numbers from the demo's own svc_newusermsg table, so scope zoom, flashbangs,
grenade shake, the hit indicator and the status icons (buy zone, bomb, kill count) show in the clip, and so do the
plugins' screen flashes sent the same way (the heal on a kill, a rank up, the heal grenade).

HUD text and sounds our plugins send to one player (game server include/clips_fx.inc, Clip Highlights 1.5):

  [clips] hud t=.. p=<slot, 0 = everyone> c=r,g,b x=.. y=.. e=.. f=.. h=.. i=.. o=.. n=<channel><TAB><text>
  [clips] cmd t=.. p=<slot, 0 = everyone><TAB><sound command, e.g. spk "AQS/headshot">
  [clips] dhud t=.. p=<slot, 0 = everyone> c=r,g,b x=.. y=.. e=.. f=.. h=.. i=.. o=..<TAB><text; empty clears>

``follow`` puts the followed player's (and everyone's) back in the way the engine sends them: HUD text as a
TE_TEXTMESSAGE temp entity (the game draws it in its own font: "Healed +15 HP", the damage numbers, the kill
announcer's lines) and sounds as svc_stufftext "spk <file>", which playback runs, so the game plays the server's own
announcer and voice files (the client has them in cstrike_downloads). Director text (show_dhudmessage: Revive
Teammates' "REVIVING <name>") goes back as svc_director DRC_CMD_MESSAGE, which the game draws in its big font.
SendAudio (the revive sounds) is one of the copied messages; the plugin leaves out the radio.

``follow`` also adds a console-only time marker ("[clipsync] <demo seconds>", a TextMsg to the console) every half
second up to the clip's start. CS prints them to its console log while it plays the copy, so the renderer can see
exactly where the playback is instead of guessing from how many frames it has run. It can also put console
commands into the copy at a given demo time (svc_stufftext, which demo playback runs): the renderer uses that to drop
from fast-forward to normal speed just before the moment, at exactly the right point.
"""
import re
import struct

HEADER_LEN = 8 + 4 + 4 + 260 + 260 + 4 + 4   # magic, demo/net protocol, map, game dir, map crc, directory offset
ENTRY_LEN = 92
FRAME_INFO_LEN = 436 + 28                      # demo info + sequence info before a network message

SVC_WEAPONANIM = 35
SVC_DIRECTOR = 51
SVC_STUFFTEXT = 9
SVC_UPDATEUSERINFO = 13
SVC_TEMPENTITY = 23
TE_TEXTMESSAGE = 29
DRC_CMD_EVENT = 2
DRC_CMD_MODE = 3
DRC_CMD_MESSAGE = 6
DHUD_CLEAR = 8          # empty director texts a plugin sends to clear them all (the client keeps 8)
OBS_IN_EYE = 4

_LINE = re.compile(rb"\[clips\] (mark|round|kill) ([^\x00\n]*)")
# svc_updateuserinfo: slot (byte), user id (long), userinfo string ("\name\Chris\...\*bot\1\...").
_USERINFO = re.compile(rb"\x0d([\x00-\x3f])....(\\[^\x00]*\\name\\[^\x00]*|\\name\\[^\x00]*)\x00", re.S)
SCAN_VERSION = 2   # bump when scan's output changes, so cached scans are made again
_ANIM = re.compile(rb"\[clips\] anim t=[0-9.]+ p=(\d+) a=(\d+) b=(\d+)")
_MSG = re.compile(rb"\[clips\] msg t=[0-9.]+ p=(\d+) n=(\w+) a=([-0-9.:,A-Za-z_/]*)")
# x, y in 1/8192ths of the screen and the times in 1/256ths of a second, as the engine sends them.
_HUD = re.compile(rb"\[clips\] hud t=[0-9.]+ p=(\d+) c=(\d+),(\d+),(\d+) x=(-?\d+) y=(-?\d+) e=(\d+) "
                  rb"f=(\d+) h=(\d+) i=(\d+) o=(\d+) n=(\d+)\t([^\x00\n]*)")
_CMD = re.compile(rb"\[clips\] cmd t=[0-9.]+ p=(\d+)\t([^\x00\n]*)")
_DHUD = re.compile(rb"\[clips\] dhud t=[0-9.]+ p=(\d+) c=(\d+),(\d+),(\d+) x=(-?[0-9.]+) y=(-?[0-9.]+) e=(\d+) "
                   rb"f=([0-9.]+) h=([0-9.]+) i=([0-9.]+) o=([0-9.]+)\t([^\x00\n]*)")
# The only commands put back: a sound by its file name (letters, digits, / . _ - and spaces for vox sentences).
_SOUND_CMD = re.compile(r'^(spk|speak|mp3 play)\s+"?([A-Za-z0-9_/. -]+?)"?\s*$', re.I)
# One-player messages the plugin copies to HLTV that playback shows when replayed: scope zoom, flashbang, grenade
# shake, hit indicator, status icons. (The sniper scope's crosshair and the plant/defuse bar don't show; compose
# draws them.)
PERSONAL_MSGS = ("SetFOV", "ScreenFade", "ScreenShake", "Damage", "StatusIcon", "SendAudio")
SYNC_EVERY = 0.5          # demo seconds between time markers up to the moment
SYNC_FINE = 0.1           # and during the moment: the renderer times the kill feed by them (render.record)
# Replayed weapon animations go in this much later than their line. Watching in first person, CS takes the view model
# from the player's weapon and restarts its animation (idle) when that model changes, after the frame's messages: a
# draw animation sent in the same frame as the weapon switch was wiped out before it showed.
ANIM_DELAY = 0.05
# Digits, then at most one dot and digits: the console can put a full stop right after the number ("230.25.").
SYNC_RE = re.compile(r"\[clipsync\] ([0-9]+(?:\.[0-9]+)?)")
HUD_PRINTCONSOLE = 2


class DemoError(Exception):
    pass


def _frames(d, p, end):
    """Yield (frame_start, frame_end, time, msg_offset or None) for one directory entry."""
    while p < end:
        start = p
        ftype, t, _ = struct.unpack_from("<Bfi", d, p)
        p += 9
        msg = None
        if ftype in (0, 1):
            p += FRAME_INFO_LEN
            msg = p
            mlen, = struct.unpack_from("<i", d, p)
            p += 4 + mlen
        elif ftype == 2:
            pass
        elif ftype == 3:
            p += 64
        elif ftype == 4:
            p += 32
        elif ftype == 5:
            yield start, p, t, None
            return
        elif ftype == 6:
            p += 84
        elif ftype == 7:
            p += 8
        elif ftype == 8:
            p += 4
            slen, = struct.unpack_from("<i", d, p)
            p += 4 + slen + 16
        elif ftype == 9:
            blen, = struct.unpack_from("<i", d, p)
            p += 4 + blen
        else:
            raise DemoError(f"unknown frame type {ftype} at byte {start}")
        yield start, p, t, msg


def _entries(d):
    if d[:8] != b"HLDEMO\x00\x00":
        raise DemoError("not a GoldSrc demo")
    diroff, = struct.unpack_from("<i", d, HEADER_LEN - 4)
    if not 0 < diroff < len(d):
        raise DemoError("no directory (the demo was not finished)")
    count, = struct.unpack_from("<i", d, diroff)
    for e in range(count):
        base = diroff + 4 + e * ENTRY_LEN
        offset, length = struct.unpack_from("<ii", d, base + 84)
        yield base, offset, length


def map_name(d):
    return d[16:16 + 260].split(b"\x00", 1)[0].decode("latin1")


def scan(path):
    """All [clips] lines in a demo: {"marks": {id: t}, "rounds": [(n, t)], "kills": [dict]} (t in demo seconds).
    Each kill has "vb"/"kb": 1 when the victim/killer was a bot at the time."""
    d = open(path, "rb").read()
    marks, rounds, kills, seen = {}, [], [], set()
    bots = {}   # entity (slot + 1) -> whether the player in it is a bot
    for _, offset, length in _entries(d):
        for _, _, t, msg in _frames(d, offset, offset + length):
            if msg is None:
                continue
            mlen, = struct.unpack_from("<i", d, msg)
            body = d[msg + 4:msg + 4 + mlen]
            if b"\\name\\" in body:
                for m in _USERINFO.finditer(body):
                    bots[m.group(1)[0] + 1] = b"\\*bot\\1" in m.group(2)
            if b"[clips]" not in body:
                continue
            for m in _LINE.finditer(body):
                if m.group(0) in seen:   # HLTV can repeat a reliable message in a later frame
                    continue
                seen.add(m.group(0))
                kind, text = m.group(1), m.group(2).decode("utf8", "replace")
                if kind == b"mark":
                    marks[text.split()[0]] = round(t, 3)
                elif kind == b"round":
                    rounds.append((int(text.split()[0]), round(t, 3)))
                else:
                    kill = parse_kill(text, t)
                    kill["vb"], kill["kb"] = int(bots.get(kill["v"], False)), int(bots.get(kill["k"], False))
                    kills.append(kill)
    return {"version": SCAN_VERSION, "map": map_name(d), "marks": marks, "rounds": rounds, "kills": kills}


def parse_kill(text, t):
    fields, *names = text.split("\t")
    k = dict(x.split("=", 1) for x in fields.split() if "=" in x)
    return {"t": round(t, 3), "k": int(k.get("k", 0)), "v": int(k.get("v", 0)), "hs": int(k.get("hs", 0)),
            "w": k.get("w", ""), "kt": int(k.get("kt", 0)), "vt": int(k.get("vt", 0)),
            "kn": names[0] if names else "", "vn": names[1] if len(names) > 1 else ""}


def _director(entity):
    event = bytes([DRC_CMD_EVENT]) + struct.pack("<hhi", entity, 0, 0)
    mode = bytes([DRC_CMD_MODE, OBS_IN_EYE])
    return bytes([SVC_DIRECTOR, len(mode)]) + mode + bytes([SVC_DIRECTOR, len(event)]) + event


SVC_NEWUSERMSG = 39


def user_messages(d, names=PERSONAL_MSGS + ("TextMsg",)):
    """{name: (id, size)} from the demo's svc_newusermsg table (size 255 = variable length)."""
    out = {}
    for name in names:
        key = name.encode() + b"\x00"
        pos = d.find(key)
        while pos != -1:
            if pos >= 3 and d[pos - 3] == SVC_NEWUSERMSG:
                out[name] = (d[pos - 2], d[pos - 1])
                break
            pos = d.find(key, pos + 1)
    return out


def encode_args(text):
    """"1:90,3:-2,6:12.5" (AMX Mod X type:value) -> the bytes the engine writes for those arguments."""
    out = bytearray()
    for item in filter(None, text.split(",")):
        kind, _, value = item.partition(":")
        kind = int(kind)
        if kind in (1, 2):                       # byte, char
            out += struct.pack("<B", int(value) & 0xFF)
        elif kind in (3, 8):                     # short, entity
            out += struct.pack("<H", int(value) & 0xFFFF)
        elif kind == 4:                          # long
            out += struct.pack("<I", int(value) & 0xFFFFFFFF)
        elif kind == 5:                          # angle: 1/256ths of a turn
            out += struct.pack("<B", int(float(value) * 256 / 360) & 0xFF)
        elif kind == 6:                          # coord: 1/8ths of a unit
            out += struct.pack("<H", int(float(value) * 8) & 0xFFFF)
        elif kind == 7:                          # string (StatusIcon's sprite name)
            out += value.encode("latin1") + b"\x00"
        else:
            raise ValueError(f"unsupported argument type {kind}")
    return bytes(out)


def _user_message(table, name, args):
    if name not in table:
        return b""
    msg_id, size = table[name]
    payload = encode_args(args)
    if size == 255:
        return bytes([msg_id, len(payload)]) + payload
    return bytes([msg_id]) + payload if len(payload) == size else b""


def console_text(table, text):
    """A TextMsg that prints ``text`` to the console only (nothing on screen), or b"" if the demo has no TextMsg."""
    if "TextMsg" not in table:
        return b""
    msg_id, size = table["TextMsg"]
    payload = bytes([HUD_PRINTCONSOLE]) + text.encode("latin1") + b"\x00"
    return bytes([msg_id, len(payload)]) + payload if size == 255 else b""


def _short(value, signed):
    n = int(value)
    return struct.pack("<h", max(-32768, min(32767, n))) if signed else struct.pack("<H", max(0, min(65535, n)))


def hud_text(m):
    """A [clips] hud line's match -> the TE_TEXTMESSAGE the engine sends for it, as AMX Mod X's set_hudmessage does
    (alpha 0, effect colour 255 255 250: checked against a HUD message sent to everyone in a real demo)."""
    r, g, b = (int(m.group(i)) & 0xFF for i in (2, 3, 4))
    x, y, effect = m.group(5), m.group(6), int(m.group(7)) & 0xFF
    fx, hold, fade_in, fade_out, channel = m.group(8), m.group(9), m.group(10), m.group(11), int(m.group(12))
    text = m.group(13).replace(b"\\n", b"\n")[:500]
    out = bytes([SVC_TEMPENTITY, TE_TEXTMESSAGE, channel & 0xFF]) + _short(x, True) + _short(y, True)
    out += bytes([effect, r, g, b, 0, 255, 255, 250, 0])
    out += _short(fade_in, False) + _short(fade_out, False) + _short(hold, False)
    if effect == 2:
        out += _short(fx, False)
    return out + text + b"\x00"


def dhud_text(m):
    """A [clips] dhud line's match -> the svc_director DRC_CMD_MESSAGE AMX Mod X's show_dhudmessage sends (the big
    director text), or DHUD_CLEAR empty ones for an empty text, as plugins clear it."""
    r, g, b = (int(m.group(i)) & 0xFF for i in (2, 3, 4))
    text = m.group(12).replace(b"\\n", b"\n")[:200]
    floats = struct.pack("<6f", *(float(m.group(i)) for i in (5, 6, 10, 11, 9, 8)))   # x, y, fade in/out, hold, fx
    body = bytes([DRC_CMD_MESSAGE, int(m.group(7)) & 0xFF]) + struct.pack("<I", b | g << 8 | r << 16) + floats
    one = lambda t: bytes([SVC_DIRECTOR, len(body) + len(t) + 1]) + body + t + b"\x00"
    return one(text) if text else one(b"") * DHUD_CLEAR


def sound_command(text):
    """A [clips] cmd line's command -> the svc_stufftext that plays it, or b"" for anything but a sound file."""
    m = _SOUND_CMD.match(text.decode("latin1"))
    if not m or ".." in m.group(2):
        return b""
    verb = "mp3 play" if m.group(1).lower() == "mp3 play" else "spk"
    return bytes([SVC_STUFFTEXT]) + f'{verb} "{m.group(2).strip()}"\n'.encode("latin1") + b"\x00"


_WEAPON = re.compile(rb"\[clips\] weapon t=[0-9.]+ p=(\d+) w=(\w+)")
_FOV = re.compile(rb"\[clips\] msg t=[0-9.]+ p=(\d+) n=SetFOV a=1:(\d+)")
_BAR = re.compile(rb"\[clips\] msg t=[0-9.]+ p=(\d+) n=(BarTime2?) a=3:(-?\d+)(?:,3:(-?\d+))?")


def overlays(src, entity, t0, t1):
    """What compose draws itself for ``entity`` from t0 to t1, because playback doesn't show it when replayed, from
    the plugin's lines: {"zooms": [(demo time, fov)] (0 or 90: not zoomed; for the sniper scope's crosshair),
    "bars": [(demo time, seconds, percent already done)] (bomb plant/defuse bar; 0 seconds: taken away),
    "weapons": [(demo time, weapon)] (what the player switched to, starting with the one held at t0; empty for demos
    from before the plugin sent these), "anims": [(demo time, animation)] (the player's weapon animations)}."""
    d = open(src, "rb").read()
    zooms, bars, weapons, anims, seen = [], [], [], [], set()
    for _, offset, length in _entries(d):
        for _, _, t, msg in _frames(d, offset, offset + length):
            if msg is None or t > t1:
                continue
            mlen, = struct.unpack_from("<i", d, msg)
            body = d[msg + 4:msg + 4 + mlen]
            if b"[clips] weapon" in body:
                for m in _WEAPON.finditer(body):
                    if int(m.group(1)) == entity and m.group(0) not in seen:
                        seen.add(m.group(0))
                        if t < t0:      # before the window only the latest counts: what's held when it starts
                            weapons = [(round(t0, 3), m.group(2).decode())]
                        else:
                            weapons.append((round(t, 3), m.group(2).decode()))
            if t < t0:
                continue
            if b"n=SetFOV" in body:
                for m in _FOV.finditer(body):
                    if int(m.group(1)) == entity and m.group(0) not in seen:   # HLTV can repeat a line
                        seen.add(m.group(0))
                        zooms.append((round(t, 3), int(m.group(2))))
            if b"n=BarTime" in body:
                for m in _BAR.finditer(body):
                    if int(m.group(1)) == entity and m.group(0) not in seen:
                        seen.add(m.group(0))
                        pct = int(m.group(4) or 0) if m.group(2) == b"BarTime2" else 0
                        bars.append((round(t, 3), int(m.group(3)), pct))
            if b"[clips] anim" in body:
                for m in _ANIM.finditer(body):
                    if int(m.group(1)) == entity and m.group(0) not in seen:
                        seen.add(m.group(0))
                        anims.append((round(t, 3), int(m.group(2))))
    return {"zooms": zooms, "bars": bars, "weapons": weapons, "anims": anims}


def follow(src, dst, entity, t0, t1, sync_until=None, commands=None, sync_end=None):
    """Copy ``src`` to ``dst`` with the camera following ``entity`` in first person from t0 to t1 (demo seconds),
    with a time marker every SYNC_EVERY seconds before ``sync_until`` (then every SYNC_FINE seconds up to
    ``sync_end``, if given), and ``commands`` = (t, "cmd;cmd"), or a list of them, run by the game when playback
    reaches demo time t (see the module notes). Returns the number of frames changed."""
    if commands and isinstance(commands[0], (int, float)):
        commands = [commands]
    commands = sorted(commands or [])
    d = open(src, "rb").read()
    diroff, = struct.unpack_from("<i", d, HEADER_LEN - 4)
    extra = _director(entity)
    table = user_messages(d)
    out = bytearray(d[:HEADER_LEN])
    entries, changed, seen = [], 0, set()
    next_sync = 0.0
    pending = []   # (demo time due, weapon animation message)
    # Markers only after the game has learnt the TextMsg number (an unknown user message would stop the demo).
    key = b"TextMsg\x00"
    registered = d.find(key)
    while registered != -1 and not (registered >= 3 and d[registered - 3] == SVC_NEWUSERMSG):
        registered = d.find(key, registered + 1)
    for base, offset, length in _entries(d):
        entry = bytearray(d[base:base + ENTRY_LEN])
        new_offset = len(out)
        for fs, fe, t, msg in _frames(d, offset, offset + length):
            add = b""
            while msg is not None and commands and t >= commands[0][0]:
                add += bytes([SVC_STUFFTEXT]) + commands.pop(0)[1].encode("latin1") + b"\n\x00"
            if (msg is not None and sync_until is not None and next_sync <= t < max(sync_until, sync_end or 0)
                    and registered != -1 and fs > registered):
                add += console_text(table, f"[clipsync] {t:.2f}")
                next_sync = t + (SYNC_EVERY if t < sync_until else SYNC_FINE)
            if msg is not None and t0 <= t <= t1:
                mlen, = struct.unpack_from("<i", d, msg)
                add += extra
                body = d[msg + 4:msg + 4 + mlen]
                if b"[clips] anim" in body:
                    for m in _ANIM.finditer(body):
                        if int(m.group(1)) == entity and m.group(0) not in seen:   # HLTV can repeat a line
                            seen.add(m.group(0))
                            pending.append((t + ANIM_DELAY,
                                            bytes([SVC_WEAPONANIM, int(m.group(2)) & 0xFF, int(m.group(3)) & 0xFF])))
                while pending and pending[0][0] <= t:
                    add += pending.pop(0)[1]
                if b"[clips] msg" in body:
                    for m in _MSG.finditer(body):
                        if int(m.group(1)) == entity and m.group(0) not in seen:
                            seen.add(m.group(0))
                            add += _user_message(table, m.group(2).decode(), m.group(3).decode())
                if b"[clips] hud" in body:
                    for m in _HUD.finditer(body):
                        if int(m.group(1)) in (entity, 0) and m.group(0) not in seen:
                            seen.add(m.group(0))
                            add += hud_text(m)
                if b"[clips] dhud" in body:
                    for m in _DHUD.finditer(body):
                        if int(m.group(1)) in (entity, 0) and m.group(0) not in seen:
                            seen.add(m.group(0))
                            add += dhud_text(m)
                if b"[clips] cmd" in body:
                    for m in _CMD.finditer(body):
                        if int(m.group(1)) in (entity, 0) and m.group(0) not in seen:
                            seen.add(m.group(0))
                            add += sound_command(m.group(2))
            if add:
                mlen, = struct.unpack_from("<i", d, msg)
                out += d[fs:msg] + struct.pack("<i", mlen + len(add)) + d[msg + 4:fe] + add
                changed += 1
            else:
                out += d[fs:fe]
        struct.pack_into("<ii", entry, 84, new_offset, len(out) - new_offset)
        entries.append(entry)
    struct.pack_into("<i", out, HEADER_LEN - 4, len(out))
    out += struct.pack("<i", len(entries)) + b"".join(entries)
    open(dst, "wb").write(out)
    return changed
