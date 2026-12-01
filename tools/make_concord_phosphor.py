"""Nerves Concord: the fuzzy phosphor lines behind the honeycomb on the garage menu of Armored Core 2 and Another
Age, drawn for this page from a capture of the menu (not copied from it). Three things:

  ui/img/concord-phosphor.svg   one tile of the lines, flat, that meets itself left and right: about a hundred thin
                                teal lines, blurred along their length, brightest across the middle, with brighter
                                streaks and darker columns; the page shows it as concord-phosphor.webp (art below)
  ui/img/concord-backing.svg    every hexagon of the honeycomb, solid dark teal, so no cell lets the lines through
  theme-raven.css               between the "concord phosphor" markers: the tile laid on the inside of a curved wall,
                                24 flat panels held in perspective, each sliding its share of the tile to the right,
                                thirty steps a second (see wall())

    python tools/make_concord_phosphor.py
then render the tile:  the .svg at 3600x1440 to concord-phosphor.webp (any browser screenshot; see the theme's
wallpaper build in cynwall, themes\\concord\\art\\build.ps1, which does it).
"""
import math
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TW, TH = 3600, 1440          # the tile, in its own units (also the pixels it is rendered at)
G0 = "#020a10"               # the theme's ground


def write(path, text):
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write(text)


def tile(seed=5):
    rnd = random.Random(seed)
    rows = 110
    step = TH / rows
    lines, streaks, bands = [], [], []

    def envelope(y):                               # brightest across the middle of the band, nothing at its edges
        t = abs(y - TH / 2) / (TH / 2)
        return max(0.0, 1 - t ** 1.6) ** 1.3

    for r in range(rows):
        y = (r + 0.5) * step + rnd.uniform(-1.2, 1.2)
        e = envelope(y)
        if e < 0.02:
            continue
        x = 0.0
        while x < TW:                              # the line itself, its brightness wandering along it
            n = rnd.uniform(140, 700)
            lines.append((x, y, n, 5.0, "#2ad0be", e * rnd.uniform(0.35, 0.85)))
            x += n
        if rnd.random() < 0.4:                     # a brighter streak on it
            n = rnd.uniform(300, 1400); sx = rnd.uniform(0, TW); c = rnd.random()
            colour = "#e6fffa" if c < 0.1 else "#f2cdd6" if c < 0.13 else "#7cf2e4"
            streaks.append((sx, y, n, 6.0, colour, min(1.0, e * rnd.uniform(0.7, 1.0) + 0.15)))
    for _ in range(9):                             # darker columns, as of panels out of focus behind the lines
        bands.append((rnd.uniform(0, TW), rnd.uniform(30, 180), rnd.uniform(0.3, 0.65)))

    def rects(items):
        out = []
        for x, y, n, h, colour, k in items:
            for dx in (-TW, 0, TW):                # three times across, so the blur meets itself at the tile's edges
                if x + dx + n < -200 or x + dx > TW + 200:
                    continue
                out.append(f'<rect x="{x + dx:.1f}" y="{y - h / 2:.1f}" width="{n:.1f}" height="{h}" fill="{colour}" fill-opacity="{k:.3f}"/>')
        return "\n".join(out)

    cols = []
    for x, w, k in bands:
        for dx in (-TW, 0, TW):
            cols.append(f'<rect x="{x + dx - w / 2:.1f}" y="0" width="{w:.1f}" height="{TH}" fill="#000" fill-opacity="{k:.2f}"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {TW} {TH}" width="{TW}" height="{TH}">\n'
            f'<defs><filter id="fuzz" filterUnits="userSpaceOnUse" x="{-TW}" y="-20" width="{3 * TW}" height="{TH + 40}"><feGaussianBlur stdDeviation="14 2.0"/></filter>\n'
            f'<filter id="haze" filterUnits="userSpaceOnUse" x="{-TW}" y="-60" width="{3 * TW}" height="{TH + 120}"><feGaussianBlur stdDeviation="40 9"/></filter>\n'
            f'<filter id="soft" filterUnits="userSpaceOnUse" x="{-TW}" y="0" width="{3 * TW}" height="{TH}"><feGaussianBlur stdDeviation="22 0"/></filter></defs>\n'
            f'<rect width="{TW}" height="{TH}" fill="{G0}"/>\n'
            f'<g filter="url(#haze)" opacity="0.55">\n{rects(streaks)}\n</g>\n'
            f'<g filter="url(#fuzz)">\n{rects(lines)}\n{rects(streaks)}\n</g>\n'
            f'<g filter="url(#soft)">\n' + "\n".join(cols) + '\n</g>\n</svg>\n')


def backing():
    # every hexagon of the honeycomb, the lit cells and the outlined ones alike, so none lets the lines through
    text = (ROOT / "ui" / "img" / "concord.svg").read_text(encoding="ascii")
    cells = list(dict.fromkeys(d for d in re.findall(r'<path d="([^"]+)"', text) if re.fullmatch(r"M[-\d.,]+(L[-\d.,]+){5}Z", d)))

    def inside(d):                                 # a cell the drawing's edge cuts would show as a half hexagon: left out
        pts = [tuple(map(float, p.split(","))) for p in re.findall(r"[-\d.]+,[-\d.]+", d)]
        return all(0 <= x <= 1600 and 0 <= y <= 1000 for x, y in pts)
    cells = [d for d in cells if inside(d)]
    body = "\n".join(f'<path d="{d}" fill="#072430"/>' for d in cells)   # the theme's dark panel teal, so every cell reads as a cell
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 1000">\n{body}\n</svg>\n', len(cells)


def wall(n=24, persp=0.60, edge=1.6, reach=0.56, band=58, middle=52, seconds=40, fps=30):
    """The curved wall: n panels around an upright axis in front of the screen, so the edges come nearer and stand
    taller (edge times the middle's height at the screen's sides) and the middle lies flattest. All in vw (across)
    and vh (down), so it fits any window of about this shape.

    The slide moves `fps` times a second, not on every frame. Each move makes the browser compose the whole band
    again, honeycomb and scan lines over it, however the motion is built: in Zen (Firefox's engine), a maximised
    window on a 1080p screen, every frame cost the browser about 4.4% of the machine and kept the card 17% busy;
    thirty steps a second, 2.8% and 14%; no wall at all, 2.1% and 13% (2026-11-30). A wall of still slices each
    turned round the axis by its own animation, with nothing moving inside a clip, cost the same as this one. The
    drift is slow (a tile in `seconds`: about 1.3 px a step at 1080p), and thirty steps read as smooth by eye."""
    z_edge = persp * (1 - 1 / edge)                # how near the wall's ends come, for the perspective to make them `edge` tall
    half = reach / edge                            # where the end is across, before perspective
    theta = 2 * math.atan2(z_edge, half)           # half the angle the wall turns through
    r = half / math.sin(theta)
    step = 2 * theta / n
    chord = 2 * r * math.sin(step / 2)
    tile_w = band * TW / TH                        # the tile's width in vh, shown at the band's height
    css = [f'  :root[data-theme="concord"] #scene {{ perspective: {persp * 100:.2f}vw; perspective-origin: 50% {middle}%; }}',
           f'  :root[data-theme="concord"] #scene i:nth-child(-n+{n}) {{ display: block; position: absolute; left: calc(50% - {chord * 50:.4f}vw); top: calc({middle}% - {band / 2}vh);'
           f' width: calc({chord * 100:.4f}vw + 1px); height: {band}vh; overflow: hidden; backface-visibility: hidden; }}',
           f'  :root[data-theme="concord"] #scene i:nth-child(-n+{n})::before {{ content: ""; position: absolute; top: 0; left: -{tile_w:.3f}vh; width: calc(100% + {tile_w:.3f}vh); height: 100%;'
           f' background: url("img/concord-phosphor.webp") 0 0 / auto 100% repeat-x; animation: nc-drift {seconds}s steps({round(seconds * fps)}) infinite; }}']
    for k in range(n):
        a = -theta + (k + 0.5) * step              # this panel's angle round the axis; negative to the left
        css.append(f'  :root[data-theme="concord"] #scene i:nth-child({k + 1}) {{ transform: translateZ({r * 100:.4f}vw) rotateY({-math.degrees(a):.4f}deg) translateZ({-r * 100:.4f}vw); }}'
                   f' :root[data-theme="concord"] #scene i:nth-child({k + 1})::before {{ background-position-x: {-k * chord * 100:.4f}vw; }}')
    css.append(f'  @keyframes nc-drift {{ to {{ translate: {tile_w:.3f}vh 0; }} }}')
    return "\n".join(css), n


if __name__ == "__main__":
    img = ROOT / "ui" / "img"
    write(img / "concord-phosphor.svg", tile())
    svg, cells = backing()
    write(img / "concord-backing.svg", svg)
    block, n = wall()
    css_path = ROOT / "ui" / "theme-raven.css"
    css = css_path.read_text(encoding="ascii")
    begin, end = "/* ==== concord phosphor: begin (tools/make_concord_phosphor.py writes this) ==== */", "/* ==== concord phosphor: end ==== */"
    if begin in css:
        css = css[:css.index(begin) + len(begin)] + "\n" + block + "\n" + css[css.index(end):]
    else:
        raise SystemExit("theme-raven.css has no concord phosphor markers")
    write(css_path, css)
    print(f"wrote the tile, the backing ({cells} cells) and {n} panels into theme-raven.css")
