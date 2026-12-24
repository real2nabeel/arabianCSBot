"""The kill counter in the clips' band: a combo number that punches in at each kill (x1, x2, x3 ...) and heats up from
gold to red as the clip nears its last one. Drawn as short picture sequences that ffmpeg lays over the video."""
import functools, math, os, random
from PIL import Image, ImageDraw, ImageFilter

DIGITS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "host", "combo_digits.png")
CELL = 220                    # combo_digits.png: white shapes in cells this wide, "x" and then 0 to 9
Z = 3                         # drawn this much bigger, then shrunk
W, H = 520, 152               # the picture; the number sits in its bottom right
RIGHT, BASE = 476, 136        # the number's right edge and bottom line in it
NUMBER_H = 100                # height of the digits
MAX_W = 200                   # a wider number (two digits) is shrunk to this
FPS, SETTLE = 60, 1.2         # the number stands still this long after its kill
HEAT = [(255, 226, 150), (255, 190, 70), (255, 140, 30), (255, 92, 24), (255, 52, 36)]
SPARK = (255, 190, 90)


def _tint(mask, colour, k=1.0):
    img = Image.new("RGBA", mask.size, colour + (0,))
    img.putalpha(mask.point(lambda v: min(255, int(v * k))))
    return img


def heat(done, total):
    """0 to 1: how hot the number is after ``done`` of ``total`` kills."""
    return 1.0 if done >= total else (done - 1) / max(1, total - 1)


def _colour(hot):
    k = min(4.0, hot * 4)
    a, b = HEAT[int(k)], HEAT[min(4, int(k) + 1)]
    return tuple(x + (y - x) * (k - int(k)) for x, y in zip(a, b))


def _shape(n):
    """The slanted "x<n>" as a mask."""
    sheet = Image.open(DIGITS).convert("L")
    glyphs = []
    for i in [0] + [int(c) + 1 for c in str(n)]:
        cell = sheet.crop((i * CELL, 0, (i + 1) * CELL, sheet.height))
        left, _, right, _ = cell.getbbox()
        glyphs.append(cell.crop((left, 0, right, sheet.height)))
    gap = [36] + [8] * (len(glyphs) - 2) + [0]
    pad = 9
    mask = Image.new("L", (sum(g.width for g in glyphs) + sum(gap) + 2 * pad, sheet.height + 2 * pad), 0)
    x = pad
    for g, after in zip(glyphs, gap):
        mask.paste(g, (x, pad))
        x += g.width + after
    slant = int(sheet.height * .2)
    mask = mask.transform((mask.width + slant, mask.height), Image.AFFINE, (1, slant / mask.height, -slant, 0, 1, 0), Image.BICUBIC)
    k = min(NUMBER_H * Z / sheet.height, MAX_W * Z / mask.width)
    return mask.resize((round(mask.width * k), round(mask.height * k)), Image.LANCZOS)


@functools.lru_cache(maxsize=32)
def number(n, hot):
    """The finished "x<n>": a shiny upper half, a darker lower one and a thin dark edge."""
    mask, base = _shape(n), _colour(hot)
    column = Image.new("RGB", (1, mask.height))
    for y in range(mask.height):
        v = y / (mask.height - 1)
        rgb = [c + (255 - c) * (.62 - .9 * v) if v < .5 else c * (1.12 - .42 * v) for c in base]
        column.putpixel((0, y), tuple(max(0, min(255, round(c))) for c in rgb))
    face = column.resize(mask.size).convert("RGBA")
    face.putalpha(mask)
    img = _tint(mask.filter(ImageFilter.MaxFilter(2 * Z + 1)), (18, 10, 8))
    img.alpha_composite(face)
    return img


@functools.lru_cache(maxsize=32)
def _glow(n, hot):
    img = number(n, hot)
    pad = 30 * Z
    mask = Image.new("L", (img.width + 2 * pad, img.height + 2 * pad), 0)
    mask.paste(img.getchannel("A"), (pad, pad))
    return mask.filter(ImageFilter.GaussianBlur(10 * Z))


def _put(canvas, img, cx, cy, scale=1.0, alpha=1.0):
    if scale != 1:
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.BICUBIC)
    if alpha < 1:
        img = img.copy()
        img.putalpha(img.getchannel("A").point(lambda v: int(v * alpha)))
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(img, (round(cx - img.width / 2), round(cy - img.height / 2)))
    canvas.alpha_composite(layer)


def _sparks(canvas, cx, cy, dt, seed, count):
    if not 0 <= dt < .42:
        return
    rnd, left = random.Random(seed), 1 - dt / .42
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for _ in range(count):
        a, reach = rnd.uniform(0, 2 * math.pi), rnd.uniform(42, 136) * Z * (1 - math.exp(-6 * dt))
        length, width = rnd.uniform(7, 18) * Z * left, max(1, int(rnd.uniform(1.3, 3) * Z))
        x, y = cx + math.cos(a) * reach, cy + math.sin(a) * reach + 260 * Z * dt * dt
        draw.line((x, y, x - math.cos(a) * length, y - math.sin(a) * length), fill=SPARK + (int(255 * left),), width=width)
    canvas.alpha_composite(layer)


def frame(done, total, dt):
    """The counter ``dt`` seconds after kill number ``done`` of ``total`` (W x H)."""
    canvas = Image.new("RGBA", (W * Z, H * Z), (0, 0, 0, 0))
    hot = heat(done, total)
    img = number(done, hot)
    cx, cy = RIGHT * Z - img.width / 2, (BASE - NUMBER_H / 2) * Z
    colour = HEAT[min(4, int(hot * 4))]
    _put(canvas, _tint(_glow(done, hot), colour, .55 + .5 * hot + 1.3 * math.exp(-dt * 5)), cx, cy)
    scale = 1 + .75 * max(0, 1 - dt / .1) ** 1.5 - .1 * math.sin(dt * 30) * math.exp(-dt * 12)
    shake = math.sin(dt * 110) * 4 * Z * math.exp(-dt * 13)
    alpha = img.getchannel("A")
    if dt < .22:                      # red and blue edges that close in
        k = 1 - dt / .22
        _put(canvas, _tint(alpha, (255, 40, 60)), cx - 5 * Z * k, cy, scale, .65 * k)
        _put(canvas, _tint(alpha, (60, 210, 255)), cx + 5 * Z * k, cy, scale, .65 * k)
    _put(canvas, img, cx + shake, cy, scale)
    if dt < .13:                      # a white flash
        _put(canvas, _tint(alpha, (255, 255, 255)), cx + shake, cy, scale, 1 - dt / .13)
    _sparks(canvas, cx, cy, dt - .03, done * 5, 14 + 6 * done)
    return canvas.resize((W, H), Image.LANCZOS)


def sequences(times, length, tmp):
    """(from, to, picture sequence) for each kill in the clip: the pictures start at the kill, FPS a second, and the
    last one stays until the next kill. Nothing before the first kill, nor for a single kill."""
    times = sorted(t for t in times if 0 <= t < length)
    if len(times) < 2:
        return []
    out = []
    for n, (a, b) in enumerate(zip(times, times[1:] + [length]), 1):
        if b <= a:                    # two kills on the same frame: straight to the higher number
            continue
        path = os.path.join(tmp, f"combo{n:02d}_%03d.png")
        for i in range(math.ceil(min(SETTLE, b - a) * FPS) + 1):
            frame(n, len(times), i / FPS).save(path % i, compress_level=1)
        out.append((a, b, path))
    return out
