#!/usr/bin/env python3
"""Render the slideshows in slides.toml to 1080x1080 PNGs in images/slides/.

  python3 slides.py            render slideshows that don't have images yet
  python3 slides.py --all      re-render every slideshow

Each blog article listed in slides.toml goes out on X and Bluesky as a 4-image post
instead of an X Article. Slides use each blog's own design (LaunchOrbit: white,
Geist; TrySEO: forest green, Outfit), and are rendered with headless Chrome.
"""

import argparse
import base64
import html
import subprocess
import tempfile
import tomllib
from pathlib import Path

from covers import chrome

ROOT = Path(__file__).resolve().parent
SLIDES_FILE = ROOT / "slides.toml"
OUT_DIR = ROOT / "images" / "slides"
SIZE = 1080
HANDLE = "@tskndev"

TRYSEO_LOGO = """<svg width="48" height="48" viewBox="0 0 32 32">
<path d="M16.3 9.4C17.4 5.3 20.8 2.7 25.8 2.5C24.5 6.7 21.1 9.5 16.3 9.4Z" fill="#68ef3f"/>
<circle cx="4.4" cy="19.6" r="2.7" fill="#b7bda5"/><circle cx="4.4" cy="19.6" r="1.35" fill="#26a200"/>
<circle cx="27.6" cy="19.6" r="2.7" fill="#b7bda5"/><circle cx="27.6" cy="19.6" r="1.35" fill="#26a200"/>
<path d="M16 8.8C21.4 9 27.4 12.4 27.4 19.2C27.4 25 22.8 28.4 16 28.4C9.2 28.4 4.6 25 4.6 19.2C4.6 12.4 10.6 9 16 8.8Z" fill="#ffffff"/>
<rect x="6.6" y="12.9" width="18.8" height="12.6" rx="6.3" fill="#d2f8c4"/>
<rect x="7.8" y="14" width="16.4" height="10.4" rx="5.2" fill="#122314"/>
<rect x="10.6" y="16.7" width="2.9" height="4.6" rx="1.45" fill="#68ef3f"/>
<rect x="18.5" y="16.7" width="2.9" height="4.6" rx="1.45" fill="#68ef3f"/></svg>"""

THEMES = {
    "launchorbit": {
        "name": "LaunchOrbit", "font_title": "Geist", "font_body": "Geist",
        "bg": "#ffffff", "ink": "#0a0a0a", "body": "#27272a", "muted": "#71717a", "accent": "#4570ff",
        "accent_ink": "#ffffff", "tracking": "-0.045em",
        "brand": lambda: '<img src="data:image/png;base64,{}" style="width:48px;height:48px;border-radius:12px">'
                         '<span>Launch Orbit</span>'.format(
                             base64.b64encode((ROOT / "images/brand/launchorbit-icon.png").read_bytes()).decode()),
        "decor": """<div style="position:absolute;right:-260px;bottom:-260px;width:620px;height:620px;border-radius:50%;border:2px dashed #e4e4e7"></div>
<div style="position:absolute;right:-150px;bottom:-150px;width:400px;height:400px;border-radius:50%;border:2px solid #f1f1f3"></div>""",
    },
    "tryseo": {
        "name": "TrySEO", "font_title": "Outfit", "font_body": "Geist",
        "bg": "#122314", "ink": "#ffffff", "body": "#f2f5eb", "muted": "#b7bda5", "accent": "#68ef3f",
        "accent_ink": "#122314", "tracking": "-0.03em",
        "brand": lambda: TRYSEO_LOGO + '<span>TrySEO<b style="color:#68ef3f">.org</b></span>',
        "decor": """<div style="position:absolute;right:-120px;top:-120px;width:420px;height:420px;border-radius:50%;background:linear-gradient(160deg,#000 0%,#273f2b 100%)"></div>""",
    },
}

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
@font-face {{ font-family: Geist; src: url("{fonts}/Geist-latin.woff2") format("woff2"); font-weight: 100 900; }}
@font-face {{ font-family: Outfit; src: url("{fonts}/Outfit-latin.woff2") format("woff2"); font-weight: 100 900; }}
* {{ margin: 0; box-sizing: border-box; }}
body {{ width: {size}px; height: {size}px; overflow: hidden; background: {bg}; color: {ink};
        font-family: {font_body}, sans-serif; position: relative; }}
.wrap {{ position: absolute; inset: 84px; display: flex; flex-direction: column; }}
.top {{ display: flex; align-items: center; justify-content: space-between; }}
.brand {{ display: flex; align-items: center; gap: 14px; font-family: {font_title}; font-weight: 700; font-size: 30px; letter-spacing: -0.02em; }}
.page {{ font-size: 24px; color: {muted}; font-weight: 500; letter-spacing: .04em; }}
.main {{ flex: 1; display: flex; flex-direction: column; justify-content: center; }}
.eyebrow {{ font-size: 24px; letter-spacing: .2em; text-transform: uppercase; color: {accent}; font-weight: 600; margin-bottom: 28px; }}
h1 {{ font-family: {font_title}; font-weight: 700; letter-spacing: {tracking}; line-height: 1.0; }}
.cover h1 {{ font-size: 104px; }}
.sub {{ margin-top: 36px; font-size: 36px; line-height: 1.3; color: {muted}; max-width: 820px; }}
h2 {{ font-family: {font_title}; font-weight: 700; letter-spacing: {tracking}; font-size: 64px; line-height: 1.05; margin-bottom: 48px; }}
ul {{ list-style: none; display: flex; flex-direction: column; gap: 30px; }}
li {{ display: flex; gap: 26px; align-items: flex-start; font-size: 38px; line-height: 1.28; color: {body}; }}
.dot {{ flex: none; width: 16px; height: 16px; border-radius: 50%; background: {accent}; margin-top: 16px; }}
.num {{ flex: none; width: 52px; height: 52px; border-radius: 50%; background: {accent}; color: {accent_ink};
        font-weight: 700; font-size: 28px; display: flex; align-items: center; justify-content: center; margin-top: -2px; }}
.note {{ margin-top: 44px; font-size: 32px; line-height: 1.3; color: {muted}; }}
.bottom {{ display: flex; justify-content: space-between; font-size: 26px; color: {muted}; font-weight: 500; }}
.bottom b {{ color: {accent}; font-weight: 600; }}
</style></head><body>{decor}
<div class="wrap">
  <div class="top"><div class="brand">{brand}</div><div class="page">{page}</div></div>
  <div class="main{cover}" id="main">{content}</div>
  <div class="bottom"><span>{handle}</span>{bottom_right}</div>
</div>
<script>
// shrink the text until the slide's content fits between the header and footer
document.fonts.ready.then(() => {{
  const main = document.getElementById("main"), wrap = document.querySelector(".wrap");
  let scale = 1;
  const nodes = [...main.querySelectorAll("h1,h2,li,.sub,.note")].map(n => [n, parseFloat(getComputedStyle(n).fontSize)]);
  while (main.scrollHeight > main.clientHeight + 1 && scale > 0.6) {{
    scale -= 0.04;
    nodes.forEach(([n, s]) => n.style.fontSize = (s * scale) + "px");
  }}
}});
</script></body></html>"""


def slide_html(blog, slide, number, total):
    t = THEMES[blog]
    esc = html.escape
    if number == 1:
        content = (f'<div class="eyebrow">{esc(slide.get("eyebrow", ""))}</div>' if slide.get("eyebrow") else "")
        content += f'<h1>{esc(slide["title"])}</h1>'
        if slide.get("subtitle"):
            content += f'<div class="sub">{esc(slide["subtitle"])}</div>'
        bottom_right = "<b>Swipe →</b>"
    else:
        start = slide.get("start", 1)
        items = []
        for i, item in enumerate(slide.get("items", [])):
            marker = f'<span class="num">{start + i}</span>' if slide.get("numbered") else '<span class="dot"></span>'
            items.append(f"<li>{marker}<span>{esc(item)}</span></li>")
        content = f'<h2>{esc(slide["title"])}</h2><ul>{"".join(items)}</ul>'
        if slide.get("note"):
            content += f'<div class="note">{esc(slide["note"])}</div>'
        bottom_right = (f"<span>Full guide on the {t['name']} blog</span>" if number == total else "<b>Swipe →</b>")
    return PAGE.format(fonts=(ROOT / "fonts").as_uri(), size=SIZE, bg=t["bg"], ink=t["ink"], body=t["body"],
                       muted=t["muted"], accent=t["accent"], accent_ink=t["accent_ink"], tracking=t["tracking"],
                       font_title=t["font_title"], font_body=t["font_body"], decor=t["decor"] if number == 1 else "",
                       brand=t["brand"](), page=f"{number} / {total}", cover=" cover" if number == 1 else "",
                       content=content, handle=HANDLE, bottom_right=bottom_right)


def alt_text(slide):
    parts = [slide["title"]] + ([slide["subtitle"]] if slide.get("subtitle") else []) + slide.get("items", [])
    if slide.get("note"):
        parts.append(slide["note"])
    return ". ".join(p.rstrip(".") for p in parts) + "."


def load_slideshows():
    if not SLIDES_FILE.exists():
        return {}
    with SLIDES_FILE.open("rb") as f:
        return tomllib.load(f)


def image_paths(post_id, count):
    return [f"images/slides/{post_id}-{n}.png" for n in range(1, count + 1)]


def render(post_id, show):
    blog = post_id.split("-blog-")[0]
    slides = show["slides"]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for n, (slide, path) in enumerate(zip(slides, image_paths(post_id, len(slides))), 1):
            src = Path(tmp) / f"slide{n}.html"
            src.write_text(slide_html(blog, slide, n, len(slides)))
            subprocess.run([chrome(), "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                            "--allow-file-access-from-files", "--force-device-scale-factor=1",
                            f"--window-size={SIZE},{SIZE}", "--virtual-time-budget=4000",
                            f"--screenshot={ROOT / path}", src.as_uri()], check=True, capture_output=True, timeout=90)
            print(f"{path}  ({(ROOT / path).stat().st_size // 1024} KB)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="re-render existing slideshows too")
    args = parser.parse_args()
    for post_id, show in load_slideshows().items():
        paths = image_paths(post_id, len(show["slides"]))
        if args.all or not all((ROOT / p).exists() for p in paths):
            render(post_id, show)


if __name__ == "__main__":
    main()
