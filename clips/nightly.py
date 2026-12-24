"""Nightly clip job (run on the Discord machine as the desktop user, see clips/README.md).

1. Download finished HLTV demos (clips-*.dem) and the plugin's lists (clips_*.jsonl) from the game server.
2. Find each listed moment in the demos and pick the best (clips.select.plan).
3. Record each one with sound (clips.render) and make the two video files (clips.compose).
4. Write CLIPS_OUT/<key>/{hq.mp4, discord.mp4, meta.json}. The bot picks those up and posts them for review.

Cron makes the 20 best new clips every day at 04:00 (Palestine time, the machine's clock). Extra runs come from
Discord: /clips-run (cogs/clips.py) writes CONTROL/request.json, and cron runs
`python3 -m clips.nightly --if-requested` every minute, which does nothing unless that file exists. The result goes
to CONTROL/status.json, which the bot reports in the review channel. A lock stops overlapping runs, finished
clips are remembered in WORK/done.json, and if Steam is busy because the owner is playing, the run stops.

The game server deletes its demos after a day, so cron also runs `--fetch-only` every hour: it downloads the finished
demos and lists (and the server's content) without rendering, so they are here whenever a run is requested. Each demo
is downloaded once and each clip is made once, however the runs are mixed.

    python -m clips.nightly [--if-requested | --fetch-only] [--dry-run] [--limit N]
Exit codes: 0 done or nothing to do, 75 Steam busy (try later), 1 error.
"""
import argparse
import datetime as dt
import fcntl
import ftplib
import json
import os
import sys
import time

from clips import compose, demo, render, select

HOME = os.path.expanduser("~/clips")
WORK = os.environ.get("CLIPS_WORK", os.path.join(HOME, "work"))
OUT = os.environ.get("CLIPS_OUT", os.path.join(HOME, "out"))
FTP_ENV = os.environ.get("CLIPS_FTP_ENV", os.path.join(HOME, "ftp.env"))
CONTROL = os.environ.get("CLIPS_CONTROL", os.path.join(HOME, "control"))   # shared with the bot (read-write)
REMOTE_DEMOS = "servers/hlds/cstrike"
REMOTE_LISTS = "servers/hlds/cstrike/addons/amxmodx/logs"
PER_RUN = int(os.environ.get("CLIPS_PER_NIGHT", "8"))
MIN_SCORE = int(os.environ.get("CLIPS_MIN_SCORE", "30"))
KEEP_DAYS = int(os.environ.get("CLIPS_KEEP_DAYS", "4"))
SETTLED_SECONDS = 600    # a demo not written to for this long is finished (HLTV starts a new one every map)


def say(msg):
    print(f"{dt.datetime.now():%H:%M:%S} {msg}", flush=True)


def read_env(path):
    cfg = {}
    for line in open(path, encoding="utf8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def ftp_connect():
    cfg = read_env(FTP_ENV)
    ftp = ftplib.FTP(timeout=120)
    ftp.connect(cfg["remote_host"], int(cfg.get("port", 21)))
    ftp.login(cfg["username"], cfg["pass"])
    ftp.voidcmd("TYPE I")
    return ftp


# The server's own models, sounds, sprites and HUD graphics (skins, custom knives, plugin models...). A player's
# game downloads them on joining; demo playback can't, and CS stops with "Cannot continue without model ...".
# So they are mirrored into the renderer's cstrike_downloads (where downloads go), once a day.
CONTENT_DIRS = ("models", "sound", "sprites", "gfx")
CONTENT_SKIP = (".ztmp", ".bz2", ".tmp")
CONTENT_EVERY = 24 * 3600


def _local_copy(rel):
    """True if the renderer's CS already has this file (stock, or downloaded before)."""
    return any(os.path.exists(os.path.join(render.HL, game, rel)) for game in ("cstrike", "cstrike_downloads", "valve"))


def _get(ftp, remote, local):
    os.makedirs(os.path.dirname(local), exist_ok=True)
    with open(local + ".part", "wb") as fh:
        ftp.retrbinary(f"RETR {remote}", fh.write)
    os.replace(local + ".part", local)


def sync_content(maps):
    """Download server content the renderer's CS is missing, and the .bsp of any map the demos use."""
    stamp = os.path.join(WORK, "content.stamp")
    due = not os.path.exists(stamp) or time.time() - os.path.getmtime(stamp) > CONTENT_EVERY
    missing_maps = [m for m in maps if m and not _local_copy(f"maps/{m}.bsp")]
    if not due and not missing_maps:
        return
    target = os.path.join(render.HL, "cstrike_downloads")
    ftp = ftp_connect()
    got, size = 0, 0
    try:
        def walk(d):
            for name, f in ftp.mlsd(d, facts=["type", "size"]):
                p = f"{d}/{name}"
                if f["type"] == "dir":
                    yield from walk(p)
                elif f["type"] == "file":
                    yield p, int(f.get("size", 0))
        wanted = []
        if due:
            for top in CONTENT_DIRS:
                for path, n in walk(f"{REMOTE_DEMOS}/{top}"):
                    rel = path[len(REMOTE_DEMOS) + 1:]
                    if not rel.endswith(CONTENT_SKIP) and not _local_copy(rel):
                        wanted.append((rel, n))
        wanted += [(f"maps/{m}.bsp", 0) for m in missing_maps]
        for rel, n in wanted:
            try:
                _get(ftp, f"{REMOTE_DEMOS}/{rel}", os.path.join(target, rel))
                got, size = got + 1, size + n
            except ftplib.error_perm as e:
                say(f"  could not download {rel}: {e}")
    finally:
        ftp.quit()
    if due:
        open(stamp, "w").close()
    if got:
        say(f"server content: downloaded {got} files ({size / 1e6:.0f} MB) into cstrike_downloads")


def fetch_missing(rel):
    """Download one file the server has added since the last content sync. True if it was downloaded."""
    ftp = ftp_connect()
    try:
        _get(ftp, f"{REMOTE_DEMOS}/{rel}", os.path.join(render.HL, "cstrike_downloads", rel))
        say(f"  downloaded {rel}, which the demo needs")
        return True
    except ftplib.error_perm as e:
        say(f"  could not download {rel}: {e}")
        return False
    finally:
        ftp.quit()


def fetch():
    """Download finished demos and the last two days' lists. Returns the local demo folder."""
    demos_dir = os.path.join(WORK, "demos")
    os.makedirs(demos_dir, exist_ok=True)
    ftp = ftp_connect()
    now = dt.datetime.now(dt.timezone.utc)
    try:
        listing = [(name, f) for name, f in ftp.mlsd(REMOTE_DEMOS, facts=["type", "size", "modify"])
                   if f.get("type") == "file" and name.startswith("clips-") and name.endswith(".dem")]
        # HLTV writes one demo at a time, the newest (names start with the date and time), and only finishes it at a
        # map change. It writes to disk in bursts, so "not modified for a while" isn't enough to call it finished.
        newest = max((name for name, _ in listing), default=None)
        for name, f in listing:
            modified = dt.datetime.strptime(f["modify"][:14], "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
            idle = (now - modified).total_seconds()
            if idle < SETTLED_SECONDS or (name == newest and idle < 3 * 3600):
                continue  # still being recorded
            local = os.path.join(demos_dir, name)
            if os.path.exists(local) and os.path.getsize(local) == int(f["size"]):
                continue
            say(f"downloading {name} ({int(f['size']) / 1e6:.0f} MB)")
            with open(local + ".part", "wb") as fh:
                ftp.retrbinary(f"RETR {REMOTE_DEMOS}/{name}", fh.write)
            os.replace(local + ".part", local)
        for day in (now - dt.timedelta(days=1), now):
            name = f"clips_{day:%Y%m%d}.jsonl"
            try:
                with open(os.path.join(WORK, name + ".part"), "wb") as fh:
                    ftp.retrbinary(f"RETR {REMOTE_LISTS}/{name}", fh.write)
                os.replace(os.path.join(WORK, name + ".part"), os.path.join(WORK, name))
            except ftplib.error_perm:
                os.remove(os.path.join(WORK, name + ".part"))  # no highlights that day (yet)
    finally:
        ftp.quit()
    return demos_dir


def load_moments():
    moments = []
    for name in sorted(os.listdir(WORK)):
        if name.startswith("clips_") and name.endswith(".jsonl"):
            for line in open(os.path.join(WORK, name), encoding="utf8", errors="replace"):
                line = line.strip()
                if line:
                    try:
                        moments.append(json.loads(line))
                    except ValueError:
                        pass
    return moments


def scan_demos(demos_dir):
    """Scan results per demo, cached next to each demo (made again when the demo or demo.SCAN_VERSION is newer)."""
    out = {}
    for name in sorted(os.listdir(demos_dir)):
        if not name.endswith(".dem"):
            continue
        path = os.path.join(demos_dir, name)
        cache = path + ".scan.json"
        info = None
        if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(path):
            info = read_scan_cache(cache)
            if info is not None and "error" not in info and info.get("version") != demo.SCAN_VERSION:
                info = None
        if info is None:
            try:
                info = demo.scan(path)
            except demo.DemoError as e:
                say(f"skipping {name}: {e}")
                info = {"error": str(e)}   # remembered, so an unusable demo is reported once
            write_json(cache, info)
        if "error" not in info:
            out[path] = info
    return out


def cleanup(demos_dir):
    cutoff = time.time() - KEEP_DAYS * 86400
    for name in os.listdir(demos_dir):
        path = os.path.join(demos_dir, name)
        if os.path.getmtime(path) < cutoff:
            os.remove(path)


def make_clip(clip, info, done):
    key = clip["key"]
    out_dir = os.path.join(OUT, key)
    drawn = demo.overlays(clip["demo"], clip["entity"], clip["start"] - 12, clip["end"] + 2)
    spans = render.sniper_spans(drawn["weapons"], drawn["zooms"], info["kills"], clip["entity"],
                                clip["start"] - 12, clip["end"] + 2, drawn["anims"])

    def make_demo(path, commands, sync_until, sync_end):
        demo.follow(clip["demo"], path, clip["entity"], clip["start"] - 10, clip["end"] + 2, sync_until=sync_until,
                    commands=commands + render.crosshair_commands(spans), sync_end=sync_end)

    length = clip["end"] - clip["start"]
    bar_hidden = render.hide_spectator_bar()
    if not bar_hidden:
        say(f"  {key}: couldn't hide the spectator bar; using the cropped framing")
    raw = os.path.join(render.SCRATCH, "raw.mkv")
    took, drift = render.record(make_demo, clip["start"], length, raw)
    if drift is None:
        say(f"  {key}: no clap found in the sound; it may be up to 0.1 s off")
    elif abs(drift) > 0.1:
        say(f"  {key}: the sound drifts {drift:+.2f} s against the picture")
    sync = [(0.0, clip["start"]), (length, clip["end"])]   # every frame is exactly 1/60 s of the demo
    first = clip["moments"][0]
    compose.compose(raw, info["kills"], clip["start"], out_dir + ".part", featured=clip["entity"], sync=sync,
                    bar_hidden=bar_hidden, zooms=drawn["zooms"], bars=drawn["bars"],
                    band={"moments": clip["moments"], "player": clip["player"], "map": clip.get("map")})
    meta = {k: clip[k] for k in ("key", "map", "player", "team", "score", "summary")}
    meta.update({"date": first.get("date", ""), "round": first.get("round"), "length": round(length, 1),
                 "types": sorted({m["type"] for m in clip["moments"]}),
                 "moments": clip["moments"], "demo": os.path.basename(clip["demo"]),
                 "rendered": dt.datetime.now().isoformat(timespec="seconds")})
    json.dump(meta, open(os.path.join(out_dir + ".part", "meta.json"), "w", encoding="utf8"), ensure_ascii=False, indent=1)
    if os.path.exists(out_dir):
        os.rename(out_dir, out_dir + ".old")
    os.rename(out_dir + ".part", out_dir)   # the bot only sees complete folders
    done[key] = meta["rendered"]
    os.remove(raw)
    say(f"made {key}: {clip['player']} - {clip['summary']} ({length:.0f} s, recorded in {took:.0f} s)")


def write_json(path, obj, **kw):
    """Write the whole file or nothing, so a crash never leaves an empty or cut-off file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(obj, f, **kw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_scan_cache(cache):
    """Cached scan result, or None when it is missing or unreadable (then the demo is scanned again)."""
    try:
        with open(cache, encoding="utf8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def write_status(**fields):
    os.makedirs(CONTROL, exist_ok=True)
    write_json(os.path.join(CONTROL, "status.json"), fields, ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--if-requested", action="store_true", help="only run if the bot left a request (cron mode)")
    ap.add_argument("--dry-run", action="store_true", help="download and choose, but don't render")
    ap.add_argument("--limit", type=int, default=PER_RUN)
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--fetch-only", action="store_true", help="download and scan new demos, don't render (hourly cron)")
    a = ap.parse_args()
    request_path = os.path.join(CONTROL, "request.json")
    if a.if_requested and not os.path.exists(request_path):
        return 0
    os.makedirs(WORK, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    lock = open(os.path.join(WORK, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        say("another run is still going")
        return 0
    if a.fetch_only:
        demos_dir = fetch()
        demos = scan_demos(demos_dir)
        sync_content({info.get("map", "") for info in demos.values()})
        cleanup(demos_dir)
        try:
            write_queue(demos)
        except Exception as e:
            say(f"couldn't update the clip queue: {type(e).__name__}: {e}")
        return 0
    if not a.if_requested:
        return 75 if run(a)["state"] == "busy" else 0
    try:
        request = json.load(open(request_path, encoding="utf8"))
    except (OSError, ValueError):
        request = {}
    os.remove(request_path)
    a.limit = select.run_limit(request, a.limit)   # /clips-run's count, or 1 from /clips-one
    started = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    who = request.get("requested_by_name", "")
    say(f"run requested by {who or 'unknown'}")
    write_status(state="running", requested_by=request.get("requested_by"), requested_by_name=who, started=started)
    result = {"state": "error", "made": 0, "failed": 0, "error": ""}
    try:
        result = run(a)
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"[:300]
        say(f"run failed: {result['error']}")
    finally:
        write_status(requested_by=request.get("requested_by"), requested_by_name=who, started=started,
                     finished=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **result)
    return 75 if result["state"] == "busy" else 0


QUEUE_FIELDS = ("key", "player", "summary", "score", "moments")


def write_queue(demos):
    """CONTROL/queue.json: every clip that can still be made, best first, for the bot's /clips-queue. Only demos still
    on disk count (cleanup removes old ones), and clips already made or failed are left out."""
    done_path = os.path.join(WORK, "done.json")
    done = json.load(open(done_path)) if os.path.exists(done_path) else {}
    kept = {p: i for p, i in demos.items() if os.path.exists(p)}
    clips = [c for c in select.plan(load_moments(), kept, top=10_000, min_score=MIN_SCORE) if c["key"] not in done]
    os.makedirs(CONTROL, exist_ok=True)
    write_json(os.path.join(CONTROL, "queue.json"),
               {"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "clips": [{k: c.get(k) for k in QUEUE_FIELDS} for c in clips]},
               ensure_ascii=False)


def run(a):
    """One run. Returns {"state": done|nothing|busy, "made": n, "failed": n, "error": ""}."""
    done_path = os.path.join(WORK, "done.json")
    done = json.load(open(done_path)) if os.path.exists(done_path) else {}

    demos_dir = os.path.join(WORK, "demos") if a.no_fetch else fetch()
    demos = scan_demos(demos_dir)
    if not a.no_fetch and not a.dry_run:
        sync_content({info.get("map", "") for info in demos.values()})
    moments = load_moments()
    clips = [c for c in select.plan(moments, demos, top=10_000, min_score=MIN_SCORE)
             if c["key"] not in done and c["score"] > 0]   # 0: bots killed in it (or no kills shown)
    say(f"{len(moments)} moments listed, {len(demos)} demos, {len(clips)} new clips; making up to {a.limit}")
    for c in clips[:a.limit]:
        say(f"  {c['score']:>4}  {c['player']} - {c['summary']} ({c['end'] - c['start']:.0f} s, {os.path.basename(c['demo'])})")
    result = {"state": "nothing", "made": 0, "failed": 0, "error": ""}
    if a.dry_run or not clips:
        return result

    render.ensure_display()
    render.ensure_audio()
    render.start_steam()
    result["state"] = "done"
    try:
        for c in clips[:a.limit]:
            try:
                try:
                    make_clip(c, demos[c["demo"]], done)
                except render.RenderError as e:
                    # Content added on the server since the daily sync: get that file and try once more.
                    rel = render.missing_file(e)
                    if not (rel and fetch_missing(rel)):
                        raise
                    make_clip(c, demos[c["demo"]], done)
                result["made"] += 1
            except render.SteamBusy as e:
                say(f"stopping: {e}; the next run will carry on")
                result["state"] = "busy"
                break
            except Exception as e:  # one bad clip shouldn't stop the run
                say(f"failed {c['key']}: {type(e).__name__}: {e}")
                done[c["key"]] = "failed"
                result["failed"] += 1
                result["error"] = f"{type(e).__name__}: {e}"[:300]
            write_json(done_path, done, indent=1)
    finally:
        if os.environ.get("CLIPS_STOP_STEAM", "1") == "1":
            render.stop_steam()
        render.clear_scratch()
        cleanup(demos_dir)
        try:
            write_queue(demos)
        except Exception as e:   # the list is a convenience; it must never fail the run
            say(f"couldn't update the clip queue: {type(e).__name__}: {e}")
    return result


if __name__ == "__main__":
    sys.exit(main())
