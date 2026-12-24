"""Recording one moment of a demo, with sound, using Steam's CS 1.6 on the GPU X server.

The moment is played twice (record):
  1. Sound: at normal speed in a small window (so drawing never slows the game down), ffmpeg records a PulseAudio
     null sink.
  2. Picture: CS's own `startmovie` with host_framerate 1/60 writes every frame to a file, however long each takes to
     draw. Recording the screen instead lost more than half of the frames in thick smoke: the UHD 630 can't draw it at
     60 frames a second.
`startmovie` writes bare BMPs, 6.2 MB each (370 MB for a second of clip). They go to SCRATCH, which is in memory, and
are compressed and deleted while CS writes them (_FrameEncoder), so they never wear the SSD. When they come faster than
they are compressed, the game is paused (SIGSTOP) until the encoder has caught up.

Before the moment, the demo is fast-forwarded with a large host_framerate step. How far a fast-forward frame gets
depends on the demo (a frame of an update-rate-100 demo covered about a quarter of the 0.25 s asked for), so the frames
aren't counted, and the game can't be steered while it plays (it doesn't re-read a config it has already run). Instead
the demo copy (demo.follow) carries:
  - commands at SLOW_LEAD seconds before the moment: normal speed (or 1/60 s a frame), and the settings `playdemo`
    resets (volume, the kill feed time), ending with "echo ==SLOW==";
  - for the picture, commands that start and stop the movie at the moment's first and last demo second;
  - console-only time markers.
CS prints them to qconsole.log. In the picture every frame is exactly 1/60 s of the demo. The sound is lined up with it
like film with a clapperboard: the demo copy plays a short chirp (CLAP_SOUND) at two demo times just outside the
moment, which are then found in the recording (sound_offset). The markers only tell roughly where to look: they reach
the console up to 0.4 s late, and the sound has a delay of its own on its way to the recording.

Steam lets one account run one game at a time: if the owner is playing elsewhere, Steam asks (inside its main
window) whether to disconnect that session, and logs "KickingOtherSession". The dialog is never answered: Steam is
shut down, which cancels the launch, and SteamBusy is raised so the nightly job can try again later.
"""
import array
import math
import operator
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
import wave

from clips import compose, demo

HL = os.path.expanduser(os.environ.get("CLIPS_HL_DIR", "~/.steam/debian-installation/steamapps/common/Half-Life"))
DISPLAY = os.environ.get("CLIPS_DISPLAY", ":98")
SINK = os.environ.get("CLIPS_SINK", "clips")
VOLUME = os.environ.get("CLIPS_VOLUME", "0.5")
# Picture brightness, as in the game's video options. CS builds a map's lighting when it loads, so these are set
# before playdemo. Defaults are Nabeel's own settings (about 90% on the sliders); the game's own are 0 and 2.2,
# which made clips darker than the game looks to players.
BRIGHTNESS = os.environ.get("CLIPS_BRIGHTNESS", "1.77")
GAMMA = os.environ.get("CLIPS_GAMMA", "2.76")
STEP = 0.25            # host_framerate while fast-forwarding (asked-for demo seconds per frame)
SLOW_LEAD = 15.0       # switch to normal speed this many demo seconds before the moment
# CS writes its console to disk in bursts, so the first marker seen near the moment can already be a little past
# it. Up to this many seconds late, recording starts at once (the clip loses that much of its lead-in).
MAX_LATE = 3.0
FPS = 60
SOUND_COMMANDS = f"host_framerate 0;stopsound;volume {VOLUME};hud_deathnotice_time 0;cl_showfps 0;echo ==SLOW=="
PICTURE_COMMANDS = f"host_framerate {1 / FPS:.7f};stopsound;hud_deathnotice_time 0;cl_showfps 0;echo ==SLOW=="
SOUND_LEAD = 5.0       # start recording the sound this long before the moment (MAX_LATE and the first clap fit in it)
CLAPS = (-1.0, 0.5)    # the claps: this long after the moment's start, and after its end (both are cut off)
CLAP_SOUND = "clips_clap.wav"
CLAP_SECONDS, CLAP_HZ, CLAP_RATE = 0.25, (600, 3000), 8000   # a rising chirp; searched for at CLAP_RATE samples/s
CLAP_SEARCH = 0.8      # seconds around the place the markers give
CLAP_MATCH = 0.25      # how alike the sound must be (1 = the chirp and nothing else)
MOVIE_TAIL = 0.2       # film this much past the end, so the last frame is never missing
DEMO_NAME = "clipsrender"
# Working files (the demo copy, frames, the recording) go in memory. CS finds them through links in its own folder.
SCRATCH = os.environ.get("CLIPS_SCRATCH_DIR", "/dev/shm/clips")
FRAMES_LINK = "clipframes"
MAX_WAITING = 300      # frames waiting to be compressed (1.9 GB) before the game is paused; fewer if memory is short
FRAME_SIZE = 1920 * 1080 * 3
MOVIE_STALL = 15.0     # seconds without a new frame: the movie has ended (or CS has)
# The game draws no crosshair while a sniper rifle is out (zoomed or not), but in demo playback it doesn't know what
# the followed player holds, so it always drew one and no-scopes looked easy. The demo copy switches it off and on.
# `crosshair 0` doesn't reach the crosshair drawn while spectating (tested), but it is drawn additively
# (cl_crosshair_translucent 1), so a black one is invisible.
SNIPERS = ("awp", "scout", "g3sg1", "sg550")
CROSSHAIR_COLOR = os.environ.get("CLIPS_CROSSHAIR_COLOR", "50 250 50")   # Nabeel's own colour
CROSSHAIR_OFF = 'cl_crosshair_color "0 0 0"'
CROSSHAIR_ON = f'cl_crosshair_color "{CROSSHAIR_COLOR}"'
# Demos from before the plugin named weapons are read from the player's weapon animations instead. Shots animate on
# the player's own screen, so the lines are draws, reloads and idles; an AWP only sends idle (0), reload (4) and draw
# (5). Any other animation means another weapon is out. A 5 is the AWP's draw, or the Deagle's or M4A1's: it is the
# AWP when the next thing seen is an AWP kill or a zoom; two within QUICK seconds are a quick switch, away and back.
SNIPER_NEUTRAL = (0, 4)
SNIPER_DRAW = 5
QUICK = 1.0
GUESS_BEFORE = 2.5     # a sniper kill or zoom with no draw seen before it: it came out this long before at most


def _from_animations(zooms, kills, entity, t0, t1, anims):
    """(time, sniper out?) changes for a demo without weapon lines."""
    within = lambda t: t0 <= t <= t1   # noqa: E731
    ev = sorted([(k["t"], "sniper" if k["w"] in SNIPERS else "other") for k in kills
                 if k["k"] == entity and within(k["t"])]
                + [(t, "sniper") for t, fov in zooms if 0 < fov < 90 and within(t)]
                + [(t, "draw" if a == SNIPER_DRAW else "other") for t, a in anims
                   if a not in SNIPER_NEUTRAL and within(t)])
    state = next((kind for _, kind in ev if kind != "draw"), "other") == "sniper"   # what the window opens with
    changes, before = [(t0, state)], {}
    for i, (t, kind) in enumerate(ev):
        prev = ev[i - 1] if i else None
        nxt = ev[i + 1] if i + 1 < len(ev) else None
        if kind == "sniper":
            new = True
            if not state:   # it came out without a draw we could read: shortly before
                t = max(prev[0] if prev else t0, t - GUESS_BEFORE)
        elif kind == "other":
            new = False
        elif nxt and nxt[1] == "sniper":
            new = True
        elif nxt and nxt[1] == "draw" and nxt[0] - t <= QUICK:
            new = not state                     # away...
        elif prev and prev[1] == "draw" and t - prev[0] <= QUICK:
            new = before[i - 1]                 # ...and straight back
        else:
            new = False
        before[i] = state
        if new != state:
            changes.append((t, new))
            state = new
    return changes


def sniper_spans(weapons, zooms, kills, entity, t0=float("-inf"), t1=float("inf"), anims=()):
    """(from, to) demo times when ``entity`` has a sniper rifle out between t0 and t1; ``to`` is None for "to the
    end". From demo.overlays' weapons, or for older demos its anims (see above) with the player's kills and zooms."""
    if weapons:
        changes = [(t, w in SNIPERS) for t, w in sorted(weapons)]
    else:
        changes = _from_animations(zooms, kills, entity, t0, t1, anims)
    spans = []
    for t, out in changes:
        if out and (not spans or spans[-1][1] is not None):
            spans.append((t, None))
        elif not out and spans and spans[-1][1] is None:
            spans[-1] = (spans[-1][0], t)
    return [s for s in spans if s[1] is None or s[1] > s[0]]


def crosshair_commands(spans):
    """demo.follow commands that hide the crosshair during ``spans``."""
    out = []
    for a, b in spans:
        out.append((a, CROSSHAIR_OFF))
        if b is not None:
            out.append((b, CROSSHAIR_ON))
    return out


# Debian puts Steam in /usr/games, which cron's minimal PATH leaves out.
STEAM = os.environ.get("CLIPS_STEAM") or shutil.which("steam") or "/usr/games/steam"


class SteamBusy(Exception):
    """Steam refused to start CS because the account is playing on another computer."""


class RenderError(Exception):
    pass


def _env():
    return {**os.environ, "DISPLAY": DISPLAY, "PULSE_SINK": SINK}


def _run(*cmd, check=False, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, env=_env(), check=check, **kw)


def ensure_audio():
    """A null sink called SINK as the default output, kept awake so its monitor never stalls."""
    if _run("pactl", "info").returncode != 0:
        _run("pulseaudio", "--start", "--exit-idle-time=-1")
        time.sleep(1)
    if SINK not in _run("pactl", "list", "short", "sinks").stdout:
        _run("pactl", "load-module", "module-null-sink", f"sink_name={SINK}", f"sink_properties=device.description={SINK}")
    _run("pactl", "set-default-sink", SINK)
    if "module-suspend-on-idle" in _run("pactl", "list", "short", "modules").stdout:
        _run("pactl", "unload-module", "module-suspend-on-idle")
    # Pin the sound server so Steam, CS (started via tmux, which can carry another environment) and ffmpeg all
    # use the same one; otherwise CS can play into one server while ffmpeg records silence from another.
    for line in _run("pactl", "info").stdout.splitlines():
        if line.startswith("Server String:"):
            server = line.split(":", 1)[1].strip()
            os.environ["PULSE_SERVER"] = server if ":" in server else f"unix:{server}"


def ensure_display():
    if _run("xrandr").returncode != 0:
        raise RenderError(f"no X server on {DISPLAY}; start clips-display.service (see clips/README.md)")


def steam_running():
    return _run("pgrep", "-x", "steam").returncode == 0


def go_invisible():
    """Friends see the account offline while clips render, not playing CS in the night."""
    try:
        _run(STEAM, "steam://friends/status/invisible", timeout=30)
    except subprocess.TimeoutExpired:
        pass


def start_steam(wait=90):
    if not steam_running():
        _run("tmux", "kill-session", "-t", "steam")
        log = os.path.expanduser("~/clips/steam.log")
        _run("tmux", "new-session", "-d", "-s", "steam", f"export DISPLAY={DISPLAY} PULSE_SINK={SINK} PULSE_SERVER='{os.environ.get('PULSE_SERVER', '')}'; "
             f"{STEAM} > {log} 2>&1")
        time.sleep(wait)
    go_invisible()


def stop_steam():
    if steam_running():
        _run(STEAM, "-shutdown")
        time.sleep(15)
    _run("tmux", "kill-session", "-t", "steam")


def _write(name, lines):
    path = os.path.join(HL, "cstrike", name)
    with open(path + ".tmp", "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(path + ".tmp", path)   # the game may exec it at any moment


def write_config():
    """clipfind.cfg: play DEMO_NAME fast-forwarding; the demo itself switches speed and films
    (see record), through the movie aliases."""
    _write("clipfind.cfg", [f'alias clipmovie "startmovie {FRAMES_LINK}/f {FPS};echo ==MOVIE=="',
                            'alias clipmovieend "endmovie;echo ==MOVIEEND=="',
                            f"volume {VOLUME}", "cl_showfps 0", "fps_max 100", "fastsprites 1",
                            "cl_crosshair_translucent 1", CROSSHAIR_ON,
                            f"brightness {BRIGHTNESS}", f"gamma {GAMMA}",
                            f"host_framerate {STEP}", f"playdemo {DEMO_NAME}"])


# Console lines meaning the demo didn't load (e.g. a model the server uses that this CS doesn't have).
FAILURE_MARKS = ("cannot continue without", "disconnecting", "couldn't open", "bad demo")
# Warnings that contain a failure mark but don't stop playback (a map's overview image is optional).
HARMLESS_MARKS = ("overviews/",)

STEAM_LOG = os.path.expanduser(os.environ.get("CLIPS_STEAM_LOG", "~/.steam/debian-installation/logs/console_log.txt"))
BUSY_MARK = "KickingOtherSession"   # Steam logs this while it asks whether to kick the owner's other session


def _log_size():
    try:
        return os.path.getsize(STEAM_LOG)
    except OSError:
        return 0


def _steam_busy_since(offset):
    """True if Steam logged, after ``offset`` bytes, that it is asking to kick the account's other session."""
    try:
        with open(STEAM_LOG, "rb") as fh:
            fh.seek(offset)
            return BUSY_MARK.encode() in fh.read()
    except OSError:
        return False


class _Console:
    """Reads what CS appends to qconsole.log."""

    def __init__(self, path):
        self.path, self.pos = path, 0

    def new_text(self):
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.pos)
                data = fh.read()
        except OSError:
            return ""
        self.pos += len(data)
        return data.decode("latin1")


MISSING_RE = re.compile(r"Cannot continue without \w+ ([^\s,]+)")


def start_wait(at, start):
    """Seconds to wait before recording, with playback at demo time ``at`` and the moment at ``start``: the time
    still to go, or 0 when playback is already up to MAX_LATE seconds past it. Later than that is an error."""
    if at - start > MAX_LATE:
        raise RenderError(f"playback overshot the moment (at {at:.1f} s, moment at {start:.1f} s)")
    return max(0.0, start - at)


def missing_file(error):
    """The game file a failed render needs (e.g. "sprites/x.spr" from "Cannot continue without model
    sprites/x.spr, disconnecting."), or None."""
    m = MISSING_RE.search(str(error))
    rel = m.group(1).replace("\\", "/") if m else None
    return rel if rel and ".." not in rel.split("/") and not rel.startswith("/") else None


# The spectator interface (resource/UI/*.res in this CS only): a see-through bar over the top 144 px of the picture
# with the team scores, one over the bottom 144 px with the player's name. With every control hidden and sized 0 the
# top bar is gone, so compose keeps the top of the picture; the bottom band is drawn by the game's code and stays.
SPECTATOR_UI = ("Spectator.res", "BottomSpectator.res")
HIDDEN_MARK = "// clips: spectator interface hidden (clips/render.py)"


def hidden_ui(text):
    """A .res layout with every control made invisible and 0 tall."""
    text = re.sub(r'("visible"\s+)"1"', r'\1"0"', text)
    text = re.sub(r'("tall"\s+)"\d+"', r'\1"0"', text)
    return text.rstrip() + "\n" + HIDDEN_MARK + "\n"


def hide_spectator_bar():
    """Hide the spectator interface in this CS's layout files, before each recording (a game update puts the
    originals back; they are kept as *.orig). True if the top bar is hidden."""
    ok = True
    for name in SPECTATOR_UI:
        path = os.path.join(HL, "cstrike", "resource", "UI", name)
        try:
            text = open(path, encoding="latin1").read()
            if HIDDEN_MARK not in text:
                with open(path + ".orig", "w", encoding="latin1") as fh:
                    fh.write(text)
                with open(path + ".tmp", "w", encoding="latin1") as fh:
                    fh.write(hidden_ui(text))
                os.replace(path + ".tmp", path)
        except OSError:
            ok = ok and name != "Spectator.res"
    return ok


def first_sample_clock(ffmpeg_log):
    """The clock time of the sound recording's first sample, from ffmpeg's "Input #0, pulse ... start: <s>" line
    (wall-clock or monotonic seconds, depending on the ffmpeg version), or None."""
    m = re.search(r"Input #0, pulse.*?start: ([0-9.]+)", ffmpeg_log, re.S)
    return float(m.group(1)) if m else None


def sync_points(seen, first):
    """(recording time, demo time) for each marker in ``seen`` = [(wall clock, monotonic clock, demo time)], measured
    from the first sample's clock ``first``: wall-clock if it looks like a date, monotonic otherwise."""
    use = 0 if first > 1e9 else 1
    return [(round(m[use] - first, 3), m[2]) for m in seen]


def clap_samples(rate):
    """The clap at ``rate`` samples a second, -1 to 1."""
    (f0, f1), n = CLAP_HZ, int(CLAP_SECONDS * rate)
    return [math.sin(2 * math.pi * (f0 + (f1 - f0) * i / n / 2) * i / rate) * math.sin(math.pi * i / n)
            for i in range(n)]


def write_clap():
    """The clap as a sound file for CS."""
    folder = os.path.join(HL, "cstrike", "sound")
    os.makedirs(folder, exist_ok=True)
    with wave.open(os.path.join(folder, CLAP_SOUND), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(array.array("h", (int(30000 * x) for x in clap_samples(22050))).tobytes())


def find_clap(path, around):
    """(time, match 0-1) of the clap in the 16-bit recording ``path``, searched CLAP_SEARCH seconds around ``around``."""
    with wave.open(path, "rb") as w:
        rate, channels = w.getframerate(), w.getnchannels()
        first = max(0, min(int((around - CLAP_SEARCH) * rate), w.getnframes()))
        w.setpos(first)
        data = array.array("h", w.readframes(int((2 * CLAP_SEARCH + CLAP_SECONDS) * rate)))
    step = rate // CLAP_RATE * channels     # average whole groups of samples down to CLAP_RATE, one channel
    sound = [sum(data[i:i + step]) / step for i in range(0, len(data) - step + 1, step)]
    clap = clap_samples(CLAP_RATE)
    n, size, best = len(clap), math.sqrt(sum(x * x for x in clap)), (0.0, 0)
    for i in range(len(sound) - n + 1):
        part = sound[i:i + n]
        power = math.sqrt(sum(map(operator.mul, part, part)))
        if power > n:     # not silence
            best = max(best, (abs(sum(map(operator.mul, part, clap))) / (power * size), i))
    return first / rate + best[1] / CLAP_RATE, best[0]


def sound_offset(path, sync, claps):
    """(offset, drift) of the sound recording ``path``: recording time minus demo time, and how much that changed from
    the first clap to the last (None if no clap was found: then the offset is the markers', up to 0.1 s off).
    ``claps``: their demo times; ``sync``: sync_points' markers."""
    rough = statistics.median(v - d for v, d in compose.steady(sync))
    found = [(at - t, match) for t in claps for at, match in [find_clap(path, t + rough)]]
    offsets = [offset for offset, match in found if match >= CLAP_MATCH]
    if not offsets:
        return rough, None
    return sum(offsets) / len(offsets), offsets[-1] - offsets[0]


def _memory_free():
    """Bytes that can still go into SCRATCH without filling it or the machine's memory."""
    free = shutil.disk_usage(SCRATCH).free
    try:
        with open("/proc/meminfo") as fh:
            free = min(free, next(int(line.split()[1]) * 1024 for line in fh if line.startswith("MemAvailable")))
    except (OSError, StopIteration):
        pass
    return free


def waiting_limit(free, frame_size):
    """How many frames may wait for the encoder: at most MAX_WAITING, and at most 40% of the ``free`` bytes."""
    return max(10, min(MAX_WAITING, int(free * 0.4 / frame_size)))


def clear_scratch():
    """Remove SCRATCH and CS's links into it."""
    for name in (DEMO_NAME + ".dem", FRAMES_LINK):
        link = os.path.join(HL, "cstrike", name)
        if os.path.islink(link):
            os.remove(link)
    shutil.rmtree(SCRATCH, ignore_errors=True)


def _prepare_scratch():
    """An empty SCRATCH, with CS's demo and frame folder linked to it."""
    clear_scratch()
    frames = os.path.join(SCRATCH, "frames")
    os.makedirs(frames)
    demo_path = os.path.join(SCRATCH, DEMO_NAME + ".dem")
    for name, target in ((DEMO_NAME + ".dem", demo_path), (FRAMES_LINK, frames)):
        link = os.path.join(HL, "cstrike", name)
        if os.path.lexists(link):
            os.remove(link)   # a link, or the demo copy older versions left here
        os.symlink(target, link)
    return demo_path, frames


class _Playback:
    """CS playing the demo copy: started, watched through its console, stopped."""

    def __init__(self, width, height, start, timeout):
        self.start, self.timeout = start, timeout
        write_config()
        path = os.path.join(HL, "qconsole.log")
        if os.path.exists(path):
            os.remove(path)
        self.stop()
        self.steam_log = _log_size()
        self.began = time.time()
        subprocess.Popen([STEAM, "-applaunch", "10", "-windowed", "-noborder", "-w", str(width), "-h", str(height),
                          "-novid", "-nojoy", "-condebug", "+exec", "clipfind.cfg"],
                         env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.console, self.tail, self.slow = _Console(path), "", False

    def stop(self):
        _run("pkill", "-x", "hl_linux")
        self.pause(False)   # a paused game only ends once it runs again

    def pause(self, on):
        _run("pkill", "-STOP" if on else "-CONT", "-x", "hl_linux")

    def lines(self):
        """The console's new complete lines."""
        lines = (self.tail + self.console.new_text()).split("\n")
        self.tail = lines.pop()   # an unfinished last line is read again next time
        return lines

    def approach(self):
        """New console lines on the way to the moment. Raises when it can't be reached."""
        lines = self.lines()
        failed = next((line.strip() for line in lines if any(m in line.lower() for m in FAILURE_MARKS)
                       and not any(h in line.lower() for h in HARMLESS_MARKS)), None)
        if failed:
            # The config keeps running after playdemo fails, so without this the error screen gets recorded.
            raise RenderError(f"CS couldn't play the demo: {failed}")
        self.slow = self.slow or any("==SLOW==" in line for line in lines)
        marks = markers(lines)
        if marks and not self.slow and marks[-1] > self.start - SLOW_LEAD + 3:
            raise RenderError(f"the demo's switch to normal speed didn't run (playback at {marks[-1]:.1f} s)")
        if _steam_busy_since(self.steam_log):
            # Steam is showing "already playing on another computer". Never answer it: shutting Steam down
            # cancels the launch and leaves the owner's game alone.
            stop_steam()
            raise SteamBusy("Steam says the account is in a game on another computer")
        if time.time() - self.began > self.timeout:
            raise RenderError(f"CS did not reach the moment within {self.timeout} s")
        return lines


def markers(lines):
    """The demo times in the console's "[clipsync]" markers."""
    return [float(m) for line in lines for m in demo.SYNC_RE.findall(line)]


def _record_sound(start, length, claps, out, timeout):
    """Record the sound from about SOUND_LEAD seconds before ``start``. Returns sound_offset's (offset, drift)."""
    game = _Playback(640, 480, start, timeout)
    try:
        begin = start - SOUND_LEAD
        while True:
            marks = markers(game.approach())
            if game.slow and marks and marks[-1] >= begin - 2 * demo.SYNC_EVERY:
                time.sleep(start_wait(marks[-1], begin))   # normal speed now: demo seconds are real seconds
                break
            time.sleep(0.05)
        ff = subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "info", "-hide_banner", "-nostats", "-y",
                               "-thread_queue_size", "1024", "-f", "pulse", "-i", f"{SINK}.monitor",
                               "-t", f"{SOUND_LEAD + length + 1:.2f}", "-c:a", "pcm_s16le", out],
                              env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, errors="replace")
        errors, seen = [], []
        reader = threading.Thread(target=lambda: errors.append(ff.stderr.read()), daemon=True)
        reader.start()
        while ff.poll() is None:
            lines = game.lines()
            wall, mono = time.time(), time.monotonic()
            seen += [(wall, mono, at) for at in markers(lines)]
            time.sleep(0.02)
        reader.join(5)
    finally:
        game.stop()
    log = "".join(errors)
    if ff.returncode != 0 or not os.path.exists(out):
        raise RenderError(f"ffmpeg failed: {log.strip()[-300:]}")
    first = first_sample_clock(log)
    if first is None or not seen:
        raise RenderError("the sound can't be lined up with the picture (no time markers)")
    return sound_offset(out, sync_points(seen, first), claps)


class _FrameEncoder(threading.Thread):
    """Compresses f00001.bmp, f00002.bmp, ... from ``folder`` into ``out`` and deletes each one, while CS writes them.
    A frame is complete once the next one exists, or once ``ended`` is set."""

    def __init__(self, folder, out):
        super().__init__(daemon=True)
        self.folder, self.out, self.count, self.error, self.ended = folder, out, 0, None, threading.Event()

    def _path(self, n):
        return os.path.join(self.folder, f"f{n:05d}.bmp")

    def run(self):
        try:
            with tempfile.TemporaryFile() as log:
                ff = subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "image2pipe",
                                       "-c:v", "bmp", "-framerate", str(FPS), "-i", "-", "-c:v", "libx264rgb",
                                       "-preset", "ultrafast", "-crf", "14", self.out],
                                      stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
                try:
                    self._feed(ff.stdin)
                finally:
                    try:
                        ff.stdin.close()
                    finally:
                        code = ff.wait()
                if code != 0:
                    raise OSError(f"ffmpeg stopped with code {code}")
        except Exception as e:
            self.error = e

    def _feed(self, pipe):
        while True:
            ended = self.ended.is_set()   # read before looking: every frame is on disk once it is set
            path = self._path(self.count + 1)
            if os.path.exists(self._path(self.count + 2)) or (ended and os.path.exists(path)):
                with open(path, "rb") as fh:
                    shutil.copyfileobj(fh, pipe, 1 << 20)
                os.remove(path)
                self.count += 1
            elif ended:
                return
            else:
                time.sleep(0.01)


def _record_picture(start, length, frames, out, timeout):
    """Film ``length`` seconds from demo time ``start`` into ``out``, FPS frames for each demo second."""
    game = _Playback(1920, 1080, start, timeout)
    encoder, paused = _FrameEncoder(frames, out), False
    try:
        while not os.listdir(frames):
            game.approach()
            time.sleep(0.05)
        encoder.start()
        made, changed = 0, time.time()
        while encoder.is_alive():
            waiting = len(os.listdir(frames))
            if encoder.count + waiting != made or paused:
                made, changed = encoder.count + waiting, time.time()
            if any("==MOVIEEND==" in line for line in game.lines()) or time.time() - changed > MOVIE_STALL:
                break
            limit = waiting_limit(_memory_free(), FRAME_SIZE)
            if waiting > limit and not paused or paused and waiting < limit / 2:
                paused = not paused
                game.pause(paused)
            time.sleep(0.02)
    finally:
        game.stop()
        time.sleep(1)   # the last frame's file is written
        encoder.ended.set()
        if encoder.ident:
            encoder.join()
    if encoder.error:
        raise RenderError(f"couldn't compress the frames: {encoder.error}")
    if encoder.count < round(length * FPS):
        raise RenderError(f"CS filmed {encoder.count} of {round(length * FPS)} frames")


def record(make_demo, start, length, out_mkv, start_timeout=400):
    """Record ``length`` seconds from demo time ``start`` into ``out_mkv`` (1080p60 + sound).
    ``make_demo(path, commands, sync_until, sync_end)`` writes the demo copy to play (demo.follow).
    Returns (seconds taken, the sound's drift in seconds or None: see sound_offset)."""
    began = time.time()
    demo_path, frames = _prepare_scratch()
    sound, picture = os.path.join(SCRATCH, "sound.wav"), os.path.join(SCRATCH, "picture.mkv")
    end = start + length
    write_clap()
    claps = (start + CLAPS[0], end + CLAPS[1])
    make_demo(demo_path, [(start - SLOW_LEAD, SOUND_COMMANDS)] + [(t, f"play {CLAP_SOUND}") for t in claps],
              start - SOUND_LEAD, end + 1)
    offset, drift = _record_sound(start, length, claps, sound, start_timeout)
    make_demo(demo_path, [(start - SLOW_LEAD, PICTURE_COMMANDS), (start, "clipmovie"),
                          (end + MOVIE_TAIL, "clipmovieend")], start, None)
    _record_picture(start, length, frames, picture, start_timeout)
    os.remove(demo_path)
    at = start + offset
    if at < 0:
        raise RenderError(f"the sound recording started {-at:.1f} s late")
    done = _run("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", picture, "-i", sound, "-map", "0:v",
                "-map", "1:a", "-c:v", "copy", "-af", f"atrim=start={at:.3f},asetpts=PTS-STARTPTS",
                "-c:a", "pcm_s16le", "-t", f"{length:.3f}", out_mkv)
    if done.returncode != 0:
        raise RenderError(f"ffmpeg failed: {done.stderr.strip()[-300:]}")
    os.remove(picture)
    os.remove(sound)
    return time.time() - began, drift
