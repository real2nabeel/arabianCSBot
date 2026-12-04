"""Recording one moment of a demo, with sound, using Steam's CS 1.6 on the GPU X server.

CS's own `startmovie` writes frames without sound, so the moment is played at normal speed and ffmpeg records the
screen (x11grab) and a PulseAudio null sink together. Before that, the demo is fast-forwarded with a large
host_framerate step.

How far a fast-forward frame gets depends on the demo (a frame of an update-rate-100 demo covered about a quarter
of the 0.25 s asked for), so the frames aren't counted, and the game can't be steered while it plays (it doesn't
re-read a config it has already run). Instead the demo copy (demo.follow) carries:
  - SLOW_COMMANDS at SLOW_LEAD seconds before the moment: normal speed, and the settings `playdemo` resets (volume,
    the kill feed time), ending with "echo ==SLOW==";
  - a console-only time marker every half second up to the moment.
CS prints both to qconsole.log. The renderer checks that ==SLOW== came, then starts recording when a marker says the
moment is due (at normal speed a demo second is a real second).

Playback doesn't keep exact time, though: ffmpeg starts a fraction of a second after it is asked to, and in thick smoke
the game falls behind and then catches up (measured: up to 3 s behind). So the markers go on through the moment,
every demo.SYNC_FINE seconds, and record() notes when each one shows while ffmpeg runs. With the clock time of
ffmpeg's first frame (from its own log), that gives (video time, demo time) pairs: compose places each kill of the
kill feed on the frame where it happens.

Keeping the first seconds smooth: the UHD 630 draws CS and ffmpeg compresses on the same 4-core machine, and a thick
smoke used to drop the recording to about 13 distinct frames a second. Two settings help (measured on a 1v5 clutch in
smoke, first 7 s: 201 distinct frames before, 266 with both):
  - fastsprites 1 draws smoke sprites more cheaply; they look the same in the clips;
  - the screen is recorded in its own RGB format (libx264rgb), so ffmpeg skips the colour conversion while recording,
    which halved its processor use; compose converts afterwards, where speed doesn't matter.

Steam lets one account run one game at a time: if the owner is playing elsewhere, Steam asks (inside its main
window) whether to disconnect that session, and logs "KickingOtherSession". The dialog is never answered: Steam is
shut down, which cancels the launch, and SteamBusy is raised so the nightly job can try again later.
"""
import os
import re
import shutil
import subprocess
import threading
import time

from clips import demo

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
SLOW_COMMANDS = f"host_framerate 0;stopsound;volume {VOLUME};hud_deathnotice_time 0;cl_showfps 0;echo ==SLOW=="
DEMO_NAME = "clipsrender"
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
    """clipfind.cfg: play DEMO_NAME fast-forwarding; the demo itself switches to normal speed (SLOW_COMMANDS)."""
    _write("clipfind.cfg", [f"volume {VOLUME}", "cl_showfps 0", "fps_max 100", "fastsprites 1",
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


def first_frame_clock(ffmpeg_log):
    """The clock time of the screen recording's first frame, from ffmpeg's "Input #0, x11grab ... start: <s>" line
    (wall-clock or monotonic seconds, depending on the ffmpeg version), or None."""
    m = re.search(r"Input #0, x11grab.*?start: ([0-9.]+)", ffmpeg_log, re.S)
    return float(m.group(1)) if m else None


def sync_points(seen, first):
    """(video time, demo time) for each marker in ``seen`` = [(wall clock, monotonic clock, demo time)], measured from
    the first frame's clock ``first``: wall-clock if it looks like a date, monotonic otherwise."""
    use = 0 if first > 1e9 else 1
    return [(round(m[use] - first, 3), m[2]) for m in seen]


def record(demo_path, start, length, out_mkv, start_timeout=400):
    """Record ``length`` seconds of ``demo_path`` from demo time ``start`` into ``out_mkv`` (1080p60 + sound).
    The demo must come from demo.follow with sync_until=start and commands=(start - SLOW_LEAD, SLOW_COMMANDS), and
    sync_end at the end of the moment for the kill feed's timing.
    Returns (seconds taken, [(video time, demo time)] from the markers seen while recording; may be empty)."""
    shutil.copyfile(demo_path, os.path.join(HL, "cstrike", DEMO_NAME + ".dem"))
    write_config()
    console = os.path.join(HL, "qconsole.log")
    if os.path.exists(console):
        os.remove(console)
    _run("pkill", "-x", "hl_linux")
    log_offset = _log_size()
    subprocess.Popen([STEAM, "-applaunch", "10", "-windowed", "-noborder", "-w", "1920", "-h", "1080", "-novid",
                      "-nojoy", "-condebug", "+exec", "clipfind.cfg"],
                     env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    began = time.time()
    log, slow, tail = _Console(console), False, ""
    while True:
        text = log.new_text()
        lines = (tail + text).split("\n")
        tail = lines.pop()   # an unfinished last line is read again next time
        failed = next((line.strip() for line in lines if any(m in line.lower() for m in FAILURE_MARKS)
                       and not any(h in line.lower() for h in HARMLESS_MARKS)), None)
        if failed:
            # The config keeps running after playdemo fails, so without this the error screen gets recorded.
            _run("pkill", "-x", "hl_linux")
            raise RenderError(f"CS couldn't play the demo: {failed}")
        if any("==SLOW==" in line for line in lines):
            slow = True
        marks = [m for line in lines for m in demo.SYNC_RE.findall(line)]
        if marks:
            at = float(marks[-1])
            if not slow and at > start - SLOW_LEAD + 3:
                _run("pkill", "-x", "hl_linux")
                raise RenderError(f"the demo's switch to normal speed didn't run (playback at {at:.1f} s)")
            if slow and at >= start - 2 * demo.SYNC_EVERY:
                try:
                    time.sleep(start_wait(at, start))   # normal speed now: demo seconds are real seconds
                except RenderError:
                    _run("pkill", "-x", "hl_linux")
                    raise
                break
        waited = time.time() - began
        if _steam_busy_since(log_offset):
            # Steam is showing "already playing on another computer". Never answer it: shutting Steam down
            # cancels the launch and leaves the owner's game alone.
            stop_steam()
            raise SteamBusy("Steam says the account is in a game on another computer")
        if waited > start_timeout:
            _run("pkill", "-x", "hl_linux")
            raise RenderError(f"CS did not reach the moment within {start_timeout} s")
        time.sleep(0.05)
    ff = subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "info", "-hide_banner", "-nostats", "-y",
                           "-thread_queue_size", "1024", "-video_size", "1920x1080", "-framerate", "60", "-f", "x11grab",
                           "-i", DISPLAY, "-thread_queue_size", "1024", "-f", "pulse", "-i", f"{SINK}.monitor",
                           "-t", f"{length:.2f}", "-c:v", "libx264rgb", "-preset", "ultrafast", "-crf", "14",
                           "-c:a", "pcm_s16le", out_mkv],
                          env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          text=True, errors="replace")
    errors, seen = [], []
    reader = threading.Thread(target=lambda: errors.append(ff.stderr.read()), daemon=True)
    reader.start()
    while ff.poll() is None:
        text = log.new_text()
        wall, mono = time.time(), time.monotonic()
        lines = (tail + text).split("\n")
        tail = lines.pop()
        seen += [(wall, mono, float(m)) for line in lines for m in demo.SYNC_RE.findall(line)]
        time.sleep(0.02)
    reader.join(5)
    _run("pkill", "-x", "hl_linux")
    ff_log = "".join(errors)
    if ff.returncode != 0 or not os.path.exists(out_mkv):
        raise RenderError(f"ffmpeg failed: {ff_log.strip()[-300:]}")
    first = first_frame_clock(ff_log)
    return time.time() - began, (sync_points(seen, first) if first is not None else [])
