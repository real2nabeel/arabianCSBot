"""Lifting dark clips (tunnels, doorways) so the enemies can be seen. How dark a clip is comes from the middle of the
picture just before each kill; normal clips are left exactly as recorded."""
import subprocess

DARK, NORMAL = 30, 45         # middle-of-picture brightness (0-255): full lift at DARK or below, none from NORMAL up
CURVE = ((0, 0), (.055, .145), (.18, .35), (.45, .61), (1, 1))     # the full lift: shadows most, highlights not at all
BEFORE = (1.0, 0.1)           # looked at from this long before a kill until this long before it
FPS, W, H = 10, 24, 14        # pictures a second and the size each is shrunk to


def _tinted(px):
    """Whether the picture has the blue tint of a kill's heal, which says nothing about the light."""
    r, _, b = (sum(p[i] for p in px) / len(px) for i in range(3))
    return b > 1.35 * r + 6


def _median(values):
    values = sorted(values)
    return values[len(values) // 2]


def light(raw, times, crop):
    """The usual brightness (0-255) of the middle of the picture just before the kills at ``times`` (video seconds),
    or None if there is nothing to go by. ``crop``: the gameplay's ffmpeg crop."""
    times = [t for t in times if t > BEFORE[1]]
    if not times:
        return None
    windows = [(max(0, t - BEFORE[0]), t - BEFORE[1]) for t in times]
    out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", raw, "-t", f"{windows[-1][1] + .2:.2f}", "-an", "-vf",
                          f"fps={FPS},crop={crop},crop=iw/2:ih/2,scale={W}:{H}:flags=area", "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE, check=True).stdout
    size, seen = W * H * 3, []
    for n in range(len(out) // size):
        if not any(a <= n / FPS <= b for a, b in windows):
            continue
        d = out[n * size:(n + 1) * size]
        px = list(zip(d[::3], d[1::3], d[2::3]))
        if not _tinted(px):
            seen.append(_median([.3 * r + .59 * g + .11 * b for r, g, b in px]))
    return _median(seen) if seen else None


def strength(level):
    """0 (leave it) to 1 (full lift) for a brightness from ``light``."""
    if level is None:
        return 0.0
    return max(0.0, min(1.0, (NORMAL - level) / (NORMAL - DARK)))


def curve(k):
    """The ffmpeg filter for a lift of ``k``, or "" for none."""
    if k < .05:
        return ""
    points = " ".join(f"{x:g}/{x + (y - x) * k:.3f}" for x, y in CURVE)
    return f"curves=all='{points}',format=yuv420p"
