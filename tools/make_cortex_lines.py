"""Global Cortex: the two sheets of circuit lines that slide across the garage menu in Armored Core 3 and Silent Line,
drawn for this page (from a capture of the menu, not copied from it). Each sheet is a tile that meets itself on all
four sides: horizontal runs, broken into dashes, some of which jog two to four rows at 45 degrees as a parallel pair,
and long diagonal pairs of their own; all of a sheet's diagonals lean one way (the front's rise, the back's fall), so an
X forms only where the sheets slide over each other. No uprights: the menu's do not slide, and the page's grid has its own. The back
sheet is finer, denser and dimmer; the front sheet is coarser and glows.

    python tools/make_cortex_lines.py            writes ui/img/cortex-lines-back.svg and ui/img/cortex-lines-front.svg
"""
import random
from pathlib import Path

W, H = 1536, 576                                   # the tile, in CSS pixels; both sheets use it


def sheet(seed, rows, width, pair, colour, glow, dash, gap, jog, slope, span=(2, 3, 3, 4), streaks=0.5):
    # slope: -1, every diagonal of the sheet rises to the right; 1, every one falls. One slope to a sheet, so that within
    # a sheet no two diagonals cross: an X shows only where the two sheets, sliding opposite ways, carry one over another.
    rnd = random.Random(seed)
    step = H / rows
    paths = []                                     # (points, strength)

    def add(points, k):
        for dx in (-W, 0, W):                      # drawn three times across and down, so the tile meets itself
            for dy in (-H, 0, H):
                paths.append(([(x + dx, y + dy) for x, y in points], k))

    for r in range(rows):
        y = (r + 0.5) * step
        x = rnd.uniform(0, W)
        end = x + W
        while x < end:
            x += rnd.uniform(*gap)
            length = rnd.uniform(*dash)
            k = rnd.uniform(0.35, 1.0)
            if rnd.random() < jog:                 # a pair of traces that jog up or down two to four rows at 45 degrees
                rnd.random(); up = slope           # (the draw is kept, so every other line stays where it was)
                run = rnd.uniform(0.25, 0.6) * length; climb = rnd.choice(span) * step
                pts = [(x, y), (x + run, y), (x + run + climb, y + up * climb), (x + length + climb, y + up * climb)]
                add(pts, k)
                add([(px, py + pair) for px, py in pts], k * 0.8)
                x += length + climb
            else:
                add([(x, y), (x + length, y)], k)
                x += length
        if rnd.random() < streaks:                 # a long diagonal pair of its own, across two to four rows, as the menu's are
            rnd.random(); up = slope
            sx = rnd.uniform(0, W); climb = rnd.choice(span) * step; k = rnd.uniform(0.4, 1.0)
            pts = [(sx, y), (sx + climb, y + up * climb)]
            add(pts, k)
            add([(px + pair * 1.4, py) for px, py in pts], k * 0.8)
        for _ in range(rnd.randint(0, 2)):         # no uprights (the menu's stand still, and the grid has its own): the draw is kept
            rnd.uniform(0, W); rnd.choice((1, 2)); rnd.uniform(0.25, 0.6)   # so every other line stays where it was

    def d(points):
        return "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in points)

    body = []
    for points, k in paths:
        if all(px < -40 or px > W + 40 for px, _ in points) or all(py < -40 or py > H + 40 for _, py in points):
            continue
        body.append(f'<path d="{d(points)}" stroke-opacity="{k:.2f}"/>')
    lines = "\n".join(body)
    glow_part = ""
    if glow:
        glow_part = (f'<g filter="url(#soft)" stroke="{glow[0]}" stroke-width="{glow[1]}" opacity="{glow[2]}">\n{lines}\n</g>\n')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">\n'
            '<defs><filter id="soft" x="-5%" y="-5%" width="110%" height="110%"><feGaussianBlur stdDeviation="2.5"/></filter></defs>\n'
            f'<g fill="none" stroke-linecap="butt" stroke-linejoin="miter">\n{glow_part}'
            f'<g stroke="{colour}" stroke-width="{width}">\n{lines}\n</g>\n</g>\n</svg>\n')


def backing(emblem_svg):
    """The emblem's bars (and the shadow they cast) filled solid in the ground's colour, at full strength: laid between
    the sheets and the emblem, so the emblem, which is a third opaque, hides the lines behind its bars."""
    import re
    text = emblem_svg.read_text(encoding="ascii")
    group = re.search(r'<g transform="[^"]+">', text).group(0)
    shadow = re.search(r'<path d="([^"]+)" fill="#1a0500"[^>]*transform="([^"]+)"', text)
    bars = re.search(r'<path d="([^"]+)" fill="url\(#amber\)"', text)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 1000">\n' + group + '\n'
            f'<path d="{shadow.group(1)}" fill="#0b0202" transform="{shadow.group(2)}"/>\n'
            f'<path d="{bars.group(1)}" fill="#0b0202"/>\n</g>\n</svg>\n')


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "ui" / "img"
    (out / "cortex-backing.svg").write_text(backing(out / "cortex.svg"), encoding="ascii")
    (out / "cortex-lines-back.svg").write_text(
        sheet(11, rows=12, width=1, pair=5, colour="#D9662A", glow=None, dash=(60, 260), gap=(20, 140), jog=0.18, slope=1), encoding="ascii")
    (out / "cortex-lines-front.svg").write_text(
        sheet(23, rows=6, width=1.6, pair=9, colour="#FFB066", glow=("#FF7A20", 6, 0.55), dash=(120, 420), gap=(40, 220), jog=0.3, slope=-1), encoding="ascii")
    print("wrote", out / "cortex-lines-back.svg", "and", out / "cortex-lines-front.svg")
