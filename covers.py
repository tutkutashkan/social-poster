#!/usr/bin/env python3
"""Cover images for blog articles posted as X Articles, one per article, in each
site's own design: the article's title on a 1500x600 (5:2) card.

  python3 covers.py launchorbit "How to ask for launch support"   writes cover-preview.png

Rendered with headless Chrome (Google Chrome on a Mac, google-chrome or chromium
on Linux, including GitHub's runners). The poster calls render_cover() itself.
"""

import base64
import html
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
W, H = 1500, 600

# shared: largest headline size (down to the floor) that fits in three lines
FIT_SCRIPT = """<script>
const h = document.getElementById("h");
document.fonts.ready.then(() => {
  for (let s = %d; s >= %d; s -= 2) { h.style.fontSize = s + "px"; if (h.offsetHeight <= s * %s * 3 + 4) break; }
  document.body.dataset.ready = "1";
});
</script>"""

# launchorbit.co: white page, Geist headline with tight tracking, the orbit logo and
# a ring of product tiles like the home page.
LAUNCHORBIT_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
@font-face {{ font-family: Geist; src: url("{fonts}/Geist-latin.woff2") format("woff2"); font-weight: 100 900; }}
* {{ margin: 0; box-sizing: border-box; }}
body {{ width: {w}px; height: {h}px; overflow: hidden; background: #fff; color: #0a0a0a; font-family: Geist, sans-serif; position: relative; }}
.ring {{ position: absolute; left: 1120px; top: -130px; width: 860px; height: 860px; border-radius: 50%; border: 2px dashed #e4e4e7; }}
.ring2 {{ position: absolute; left: 1230px; top: -20px; width: 640px; height: 640px; border-radius: 50%; border: 2px solid #f1f1f3; }}
.tile {{ position: absolute; width: 40px; height: 40px; border-radius: 11px; box-shadow: 0 2px 6px rgba(0,0,0,.08); }}
.dot {{ position: absolute; width: 8px; height: 8px; border-radius: 50%; }}
.wrap {{ position: absolute; left: 110px; top: 80px; bottom: 80px; width: 900px; display: flex; flex-direction: column; justify-content: space-between; }}
.brand {{ display: flex; align-items: center; gap: 16px; font-weight: 650; font-size: 30px; letter-spacing: -0.02em; }}
.brand img {{ width: 52px; height: 52px; border-radius: 12px; }}
.eyebrow {{ font-size: 18px; letter-spacing: .2em; text-transform: uppercase; color: #4570ff; font-weight: 600; margin-bottom: 22px; }}
h1 {{ font-weight: 700; letter-spacing: -0.045em; line-height: 1.0; }}
</style></head><body>
<div class="ring"></div><div class="ring2"></div>
{tiles}
<div class="wrap">
  <div class="brand"><img src="data:image/png;base64,{logo}"><span>Launch Orbit</span></div>
  <div><div class="eyebrow">Journal</div><h1 id="h">{title}</h1></div>
</div>
{fit}</body></html>"""

LAUNCHORBIT_COLORS = ["#4570ff", "#111111", "#ff6b4a", "#22c55e", "#f6a35d", "#a855f7", "#0ea5e9",
                      "#ef4444", "#14b8a6", "#eab308", "#6366f1", "#f43f5e"]


def launchorbit_tiles():
    """Product tiles and dots along the outer ring, on the visible left arc."""
    import math
    cx, cy, r = 1120 + 430, -130 + 430, 430
    parts = []
    for i, deg in enumerate(range(112, 252, 10)):
        a = math.radians(deg)
        x, y = cx + r * math.cos(a), cy + r * math.sin(a)
        if -40 < y < H + 40:
            color = LAUNCHORBIT_COLORS[i % len(LAUNCHORBIT_COLORS)]
            parts.append(f'<div class="tile" style="left:{x - 20:.0f}px;top:{y - 20:.0f}px;background:{color}"></div>')
            a2 = math.radians(deg + 5)
            x2, y2 = cx + r * math.cos(a2), cy + r * math.sin(a2)
            parts.append(f'<div class="dot" style="left:{x2 - 4:.0f}px;top:{y2 - 4:.0f}px;background:#d4d4d8"></div>')
    return "\n".join(parts)


def launchorbit_page(title):
    logo = base64.b64encode((ROOT / "images" / "brand" / "launchorbit-icon.png").read_bytes()).decode()
    return LAUNCHORBIT_HTML.format(fonts=(ROOT / "fonts").as_uri(), w=W, h=H, tiles=launchorbit_tiles(),
                                   logo=logo, title=html.escape(title), fit=FIT_SCRIPT % (84, 50, "1.0"))


def tryseo_page(title):
    # tryseo.org's own share-image design, from make_cards.py, at the cover size
    from make_cards import TRYSEO_HTML, LOGO_FACE
    page = TRYSEO_HTML.format(fonts=(ROOT / "fonts").as_uri(), logo=LOGO_FACE, headline=html.escape(title))
    page = page.replace("width: 1200px; height: 675px;", f"width: {W}px; height: {H}px;")
    page = page.replace("Articles · Backlinks · AI search visibility", "From the TrySEO blog")
    page = page.replace("max-width: 690px;", "max-width: 960px;")
    page = page.replace("top: 160px; right: 72px;", "top: 140px; right: 90px;")
    page = page.replace("top: 350px; right: 300px;", "top: 330px; right: 330px;")
    return page.replace("for (let s = 92; s >= 52;", "for (let s = 80; s >= 48;")


PAGES = {"launchorbit": launchorbit_page, "tryseo": tryseo_page}


def chrome():
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    for path in (os.environ.get("CHROME"), mac, shutil.which("google-chrome"), shutil.which("chromium"),
                 shutil.which("chromium-browser")):
        if path and Path(path).exists():
            return path
    raise RuntimeError("no Chrome or Chromium found to render the cover")


def render_cover(blog, title):
    """PNG bytes of the cover for one article."""
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "cover.html", Path(tmp) / "cover.png"
        src.write_text(PAGES[blog](title))
        subprocess.run([chrome(), "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                        "--allow-file-access-from-files", "--force-device-scale-factor=1",
                        f"--window-size={W},{H}", "--virtual-time-budget=4000",
                        f"--screenshot={out}", src.as_uri()], check=True, capture_output=True, timeout=90)
        return out.read_bytes()


if __name__ == "__main__":
    blog, title = sys.argv[1], sys.argv[2]
    Path(ROOT / "cover-preview.png").write_bytes(render_cover(blog, title))
    print("wrote cover-preview.png")
