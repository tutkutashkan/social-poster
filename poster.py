#!/usr/bin/env python3
"""Post queued updates from queue.toml to X, Bluesky and LinkedIn.

  python3 poster.py check                     Validate the queue and show what posts next
  python3 poster.py run --dry-run             Show exactly what would be posted, post nothing
  python3 poster.py run                       Post the next due item to each platform
  python3 poster.py run --platforms bluesky   Limit a run to some platforms
  python3 poster.py run --lane extra          Only posts marked platforms = ["x"]
  python3 poster.py run --lane auto           Post what the hourly schedule (SLOTS) says
  python3 poster.py run --lane auto --hour 8 --dry-run   Preview a slot
  python3 poster.py verify                    Test credentials without posting

Each run posts at most one item per platform. What has been posted is recorded
in state/posted.json, so a post never goes out twice to the same platform.
Uses only the Python standard library (3.11+).
"""

import argparse
import base64
import datetime as dt
import functools
import hashlib
import hmac
import html.parser
import json
import os
import re
import secrets
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
QUEUE_FILE = ROOT / "queue.toml"
STATE_FILE = ROOT / "state" / "posted.json"
USER_AGENT = "social-poster/1.0"

PLATFORMS = ("x", "bluesky", "linkedin")
LIMITS = {"x": 280, "bluesky": 300, "linkedin": 3000}
REQUIRED_ENV = {
    "x": ["X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"],
    "bluesky": ["BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD"],
    "linkedin": ["LINKEDIN_ACCESS_TOKEN", "LINKEDIN_AUTHOR_URN"],
}

# X pay-per-use prices (USD) as of October 2026. Check the X developer console for current rates.
X_COST_PLAIN = 0.015
X_COST_WITH_LINK = 0.20

# LinkedIn API versions are monthly (YYYYMM) and each is supported for about a year.
DEFAULT_LINKEDIN_VERSION = "202606"

# Full URLs, plus bare domains like convert2epub.com that X and Bluesky also treat as links.
LINK_RE = re.compile(
    r"https?://[^\s]+"
    r"|(?<![\w@./-])(?:[a-z0-9-]+\.)+(?:com|net|org|io|co|app|dev|ai|me|ly|so|xyz|info|blog)\b(?:/[^\s]*)?",
    re.IGNORECASE,
)
HASHTAG_RE = re.compile(r"(?<!\S)#(\w+)")
TRAILING_PUNCT = ".,;:!?)]}'\""


# ---------------------------------------------------------------- helpers

def load_env(path=ROOT / ".env"):
    """Read KEY=value lines from .env without overriding real environment variables."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(name):
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set (add it to .env or your GitHub secrets)")
    return value


def log(message):
    print(message, flush=True)


def warn(message):
    # GitHub Actions turns ::warning:: lines into visible annotations on the run.
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") else "WARNING: "
    print(prefix + message, flush=True)


def http(method, url, *, headers=None, json_body=None, data=None, timeout=30):
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.headers, response.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:600]
        raise RuntimeError(f"{method} {url.split('?')[0]} returned {e.code}: {detail}") from None


def now_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_today():
    return dt.datetime.now(ZoneInfo(os.environ.get("POSTER_TIMEZONE", "UTC"))).date()


def strip_link_punct(url):
    return url.rstrip(TRAILING_PUNCT)


def find_links(text):
    """(start, end, url) for each link, with trailing punctuation excluded."""
    links = []
    for m in LINK_RE.finditer(text):
        raw = strip_link_punct(m.group(0))
        url = raw if raw.lower().startswith(("http://", "https://")) else "https://" + raw
        links.append((m.start(), m.start() + len(raw), url))
    return links


# ---------------------------------------------------------------- queue and state

def load_queue():
    if not QUEUE_FILE.exists():
        raise SystemExit(f"{QUEUE_FILE.name} not found")
    with QUEUE_FILE.open("rb") as f:
        posts = tomllib.load(f).get("post", [])
    seen = set()
    for i, post in enumerate(posts, 1):
        post_id = post.get("id")
        if not post_id:
            raise SystemExit(f"Post #{i} in {QUEUE_FILE.name} has no id")
        if post_id in seen:
            raise SystemExit(f"Duplicate post id in {QUEUE_FILE.name}: {post_id}")
        seen.add(post_id)
        unknown = set(post.get("platforms", PLATFORMS)) - set(PLATFORMS)
        if unknown:
            raise SystemExit(f"{post_id}: unknown platform(s) {sorted(unknown)}")
    return posts


def load_state():
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def post_date(post):
    value = post.get("date")
    if value is None or isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.datetime):
        return value.date()
    return dt.date.fromisoformat(str(value))


def is_due(post, today):
    date = post_date(post)
    return not post.get("draft") and (date is None or date <= today)


def in_lane(post, lane):
    """The "extra" lane is only X-only posts; the "main" lane is everything else.
    Posts with a `kind` belong to the hourly schedule, not to either lane."""
    if lane is None:
        return True
    if post.get("kind"):
        return False
    return (post.get("platforms") == ["x"]) == (lane == "extra")


def next_post(posts, state, platform, today, lane=None, kind=None):
    for post in posts:
        if (platform in post.get("platforms", PLATFORMS)
                and platform not in state.get(post["id"], {})
                and (in_lane(post, lane) if kind is None else post.get("kind") == kind)
                and is_due(post, today)):
            return post
    return None


def minutes_since_last_post(state, platform):
    times = [platforms[platform]["posted_at"] for platforms in state.values() if platform in platforms]
    if not times:
        return None
    last = max(dt.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times)
    return (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 60


IMAGE_LIMITS = {"x": 5_000_000, "bluesky": 1_000_000, "linkedin": 8_000_000}


def post_images(post):
    """A post's images as [{"path", "alt"}]: `images` for several (up to 4), or `image` and `alt`."""
    if post.get("images"):
        return post["images"]
    return [{"path": post["image"], "alt": post.get("alt", "")}] if post.get("image") else []


def load_image(post, path=None):
    """(content_type, bytes, (width, height) or None) for a post's image (or the image at path)."""
    path = path or (post_images(post)[0]["path"] if post_images(post) else None)
    if not path:
        return None
    data = (ROOT / path).read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", data, (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    return "image/jpeg", data, None


def configured(platform):
    return all(os.environ.get(name) for name in REQUIRED_ENV[platform])


# ---------------------------------------------------------------- text per platform

def body_text(post, platform):
    return (post.get(platform) or post.get("text") or "").strip()


def with_link(text, link):
    return text if not link or link in text else f"{text}\n\n{link}"


def x_text(post):
    text = body_text(post, "x")
    return with_link(text, post.get("link")) if post.get("x_include_link") else text


def x_length(text):
    """X's weighted length: every link counts as 23, most CJK and emoji count as 2."""
    length, pos = 0, 0
    for start, end, _ in find_links(text):
        length += _x_weight(text[pos:start]) + 23
        pos = end
    return length + _x_weight(text[pos:])


def _x_weight(text):
    light = ((0, 0x10FF), (0x2000, 0x200D), (0x2010, 0x201F), (0x2032, 0x2037))
    return sum(1 if any(lo <= ord(ch) <= hi for lo, hi in light) else 2 for ch in text)


def x_cost(text):
    return X_COST_WITH_LINK if find_links(text) else X_COST_PLAIN


def planned_text(post, platform):
    """The text as it will look in the worst case (link appended when no card can be made)."""
    if platform == "x":
        return x_text(post)
    return with_link(body_text(post, platform), post.get("link"))


def text_length(text, platform):
    return x_length(text) if platform == "x" else len(text)


def problems(post, platform):
    """Errors that would make the platform reject the post."""
    text = planned_text(post, platform)
    if not text:
        return [f"no text for {platform}"]
    images = post_images(post)
    if len(images) > 4:
        return ["a post can hold at most 4 images"]
    for image in images:
        path = ROOT / image["path"]
        if not path.is_file():
            return [f"image not found: {image['path']}"]
        if path.stat().st_size > IMAGE_LIMITS[platform]:
            return [f"image is over {platform}'s {IMAGE_LIMITS[platform] // 1_000_000} MB limit"]
    if images and post.get("poll"):
        return ["X doesn't allow an image and a poll in the same post"]
    poll = post.get("poll")
    if poll is not None:
        if post.get("platforms") != ["x"]:
            return ['polls only work on X, so set platforms = ["x"]']
        if not 2 <= len(poll) <= 4 or any(not o or len(o) > 25 for o in poll):
            return ["a poll needs 2 to 4 options of at most 25 characters"]
        if not 5 <= post.get("poll_minutes", 1440) <= 10080:
            return ["poll_minutes must be between 5 and 10080"]
    length = text_length(text, platform)
    if length > LIMITS[platform]:
        return [f"{platform} text is {length} characters, limit is {LIMITS[platform]}"]
    return []


# ---------------------------------------------------------------- link previews

class MetaParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta, self.title, self._in_title = {}, "", False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key and attrs.get("content") and key not in self.meta:
                self.meta[key] = attrs["content"].strip()
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


@functools.lru_cache(maxsize=None)
def fetch_preview(url):
    """Open Graph title, description and image for a link card, or None."""
    try:
        _, body = http("GET", url, headers={"Accept": "text/html"}, timeout=15)
    except Exception as e:
        warn(f"Could not load {url} for a link card: {e}")
        return None
    parser = MetaParser()
    parser.feed(body[:1_000_000].decode("utf-8", errors="replace"))
    meta = parser.meta
    title = meta.get("og:title") or meta.get("twitter:title") or parser.title.strip()
    if not title:
        return None
    image = meta.get("og:image") or meta.get("twitter:image")
    return {
        "title": title,
        "description": meta.get("og:description") or meta.get("description") or "",
        "image": urllib.parse.urljoin(url, image) if image else None,
    }


@functools.lru_cache(maxsize=None)
def fetch_image(url):
    headers, body = http("GET", url, timeout=20)
    content_type = (headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
    return content_type, body


# ---------------------------------------------------------------- hourly schedule

# What each run posts, by the UTC hour it starts in (cron-job.org starts one run at
# each of these hours). Each entry in a slot posts one item: it tries its kinds in
# order and posts the first one that has something left. A blog name posts that
# blog's oldest article that hasn't reached every platform yet (X with the link, and
# Bluesky as a link card). Each blog has two slots so a backlog catches up; once a
# blog is caught up its second slot falls back to a reach post. "connect" and
# "reach" (and "promo", Peak Startups posts) post the next queue.toml post with that `kind`. Articles take the morning
# runs; #connect sits in US hours, where it does best.
SLOTS = {
    8: [["peakstartups", "promo", "reach"]],
    9: [["tryseo", "reach"]],
    11: [["peakstartups", "reach"]],
    12: [["tryseo", "reach"]],
    15: [["connect"]],
    19: [["connect"]],
    21: [["connect"]],
    22: [["connect"]],
}
# LaunchOrbit's blog was replaced by Peak Startups on 2026-12-17; its posted articles stay in state.
BLOGS = {"peakstartups": ("Peak Startups", "https://peakstartups.com"),
         "tryseo": ("TrySEO", "https://tryseo.org")}
ARTICLE_PLATFORMS = ["x", "bluesky", "linkedin"]
# Articles go to X as native X Articles (set False to send them to the other platforms
# only; X catches up once it's back on).
X_ARTICLES = True


# Articles mostly about LaunchOrbit or TrySEO themselves stay off X, so the X Articles
# under your name are general topics. Listed in queue.toml under [x_articles] skip; new
# articles that mention their own blog's product heavily are skipped automatically.
BRAND_RE = re.compile(r"Launch ?Orbit|Peak Startups|TrySEO|\bwe run\b|\bour (platform|board|engine)\b", re.I)
BRAND_PER_1000_WORDS = 5.5


@functools.lru_cache(maxsize=None)
def x_article_skips():
    with QUEUE_FILE.open("rb") as f:
        return set(tomllib.load(f).get("x_articles", {}).get("skip", []))


def general_topic(post_id, url, blog_name):
    if post_id in x_article_skips():
        return False
    _, content, _ = x_article_content(url, blog_name)
    text = " ".join(b["text"] for b in content["blocks"][:-1])
    return len(BRAND_RE.findall(text)) * 1000 / max(len(text.split()), 1) <= BRAND_PER_1000_WORDS


def article_platforms(post_id, url, blog_name):
    platforms = []
    for p in ARTICLE_PLATFORMS:
        if not configured(p):
            continue
        if p == "x" and not (X_ARTICLES and general_topic(post_id, url, blog_name)):
            continue
        platforms.append(p)
    return platforms


@functools.lru_cache(maxsize=None)
def slideshows():
    from slides import load_slideshows
    return load_slideshows()


def done_on(post_id, platform, state):
    """On X an article counts only once it's out as an X Article or a slideshow, not as an
    older link post."""
    record = state.get(post_id, {}).get(platform)
    return bool(record) and (platform != "x" or "article_id" in record or record.get("format") == "slides")


def article_done(blog, url, state):
    post_id = article_id(blog, url)
    # already on every platform: no need to download the article to see where it belongs
    if all(done_on(post_id, p, state) for p in ARTICLE_PLATFORMS if configured(p)):
        return True
    return all(done_on(post_id, p, state) for p in article_platforms(post_id, url, BLOGS[blog][0]))


@functools.lru_cache(maxsize=None)
def blog_urls(blog):
    """Article URLs listed in a blog's sitemap, in sitemap order."""
    site = BLOGS[blog][1]
    _, body = http("GET", f"{site}/sitemap.xml", timeout=20)
    urls = re.findall(rf"<loc>\s*({re.escape(site)}/blog/[^<\s]+)\s*</loc>", body.decode("utf-8", "replace"))
    return list(dict.fromkeys(urls))


@functools.lru_cache(maxsize=None)
def fetch_article(url):
    """(published date, title, description) of a blog article."""
    _, body = http("GET", url, headers={"Accept": "text/html"}, timeout=20)
    page = body[:2_000_000].decode("utf-8", errors="replace")
    parser = MetaParser()
    parser.feed(page)
    title = parser.meta.get("og:title") or parser.title.strip()
    title = re.sub(r"\s*[|·]\s*(LaunchOrbit|TrySEO)\s*$", "", html.unescape(title))
    published = re.search(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})', page)
    return (published.group(1) if published else "9999-12-31", title,
            html.unescape(parser.meta.get("description") or parser.meta.get("og:description") or ""))


def article_id(blog, url):
    return f"{blog}-blog-{url.rstrip('/').rsplit('/', 1)[-1]}"


def article_post(blog, url, posts_by_id):
    """A post for a blog article: the hand-written one in queue.toml with id
    "<blog>-blog-<slug>" if there is one, otherwise the article's title and description."""
    post_id = article_id(blog, url)
    # On X the whole article goes out as a native X Article; elsewhere it's a post with a link card.
    base = {"id": post_id, "platforms": article_platforms(post_id, url, BLOGS[blog][0]),
            "link": url, "x_include_link": False,
            "x_article": True, "blog": blog, "blog_name": BLOGS[blog][0]}
    show = slideshows().get(post_id)
    if show and "x" in base["platforms"]:
        # posted as a 4-image slideshow (slides.toml) instead of an X Article
        from slides import image_paths, alt_text
        images = [{"path": path, "alt": alt_text(slide)}
                  for path, slide in zip(image_paths(post_id, len(show["slides"])), show["slides"])]
        return {**base, "x_article": False, "images": images, "text": show["text"].strip()}
    if post_id in posts_by_id:
        return {**posts_by_id[post_id], **base}
    # no written caption: use the article's opening answer, cut to whole sentences that fit
    _, content, _ = x_article_content(url, BLOGS[blog][0])
    opening = content["blocks"][0]["text"] if content["blocks"] else fetch_article(url)[2]
    sentences = re.split(r"(?<=[.!?])\s+", opening)
    for n in range(len(sentences), 0, -1):
        post = {**base, "text": " ".join(sentences[:n]) + " 👇"}
        if not any(problems(post, p) for p in ("x", "bluesky")):
            return post
    return {**base, "text": f"From the {BLOGS[blog][0]} blog: {fetch_article(url)[1]}"}


def next_article(blog, posts, state):
    """The oldest article not yet on every platform, or None when the blog is caught up."""
    posts_by_id = {p["id"]: p for p in posts}
    waiting = []
    for order, url in enumerate(blog_urls(blog)):
        post_id = article_id(blog, url)
        if article_done(blog, url, state) or posts_by_id.get(post_id, {}).get("draft"):
            continue
        waiting.append((fetch_article(url)[0], order, url))
    if not waiting:
        return None
    return article_post(blog, min(waiting)[2], posts_by_id)


def scheduled_post(kind, posts, state, today):
    if kind in BLOGS:
        return next_article(kind, posts, state)
    return next_post(posts, state, "x", today, kind=kind)


# ---------------------------------------------------------------- X

def oauth1_header(method, url, consumer_key, consumer_secret, token, token_secret,
                  params=None, nonce=None, timestamp=None):
    """OAuth 1.0a HMAC-SHA1 Authorization header. JSON bodies are not part of the signature."""
    def q(value):
        return urllib.parse.quote(str(value), safe="~")

    oauth = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(timestamp or int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    pairs = sorted((q(k), q(v)) for k, v in {**(params or {}), **oauth}.items())
    base = "&".join([method.upper(), q(url), q("&".join(f"{k}={v}" for k, v in pairs))])
    key = f"{q(consumer_secret)}&{q(token_secret)}"
    oauth["oauth_signature"] = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{q(k)}="{q(v)}"' for k, v in sorted(oauth.items()))


def x_request(method, url, json_body=None):
    auth = oauth1_header(method, url, env("X_API_KEY"), env("X_API_SECRET"),
                         env("X_ACCESS_TOKEN"), env("X_ACCESS_TOKEN_SECRET"))
    _, body = http(method, url, headers={"Authorization": auth}, json_body=json_body)
    return json.loads(body)


def x_upload_image(post, image):
    _, data, _ = load_image(post, image["path"])
    media_id = x_request("POST", "https://api.x.com/2/media/upload", {
        "media": base64.b64encode(data).decode(), "media_category": "tweet_image"})["data"]["id"]
    if image.get("alt"):
        try:
            x_request("POST", "https://api.x.com/2/media/metadata", {
                "id": media_id, "metadata": {"alt_text": {"text": image["alt"][:1000]}}})
        except Exception as e:
            warn(f"X alt text failed, posting the image without it: {e}")
    return media_id


class ArticleParser(html.parser.HTMLParser):
    """Turns a blog article's <article> HTML into X Article blocks (Draft.js content state):
    h2/h3 headings, paragraphs with bold, italic and links, lists, quotes, and tables
    as markdown. The page's own title, date line and "Last updated" note are dropped."""

    BLOCK_TAGS = {"p": "unstyled", "h2": "header-one", "h3": "header-two", "h4": "header-two",
                  "blockquote": "blockquote"}

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.blocks, self.entities = [], []
        self.depth = 0          # inside <article>
        self.block = None       # [type, text, styles, links] being built
        self.styles, self.link = [], None
        self.lists, self.table, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article":
            self.depth += 1
        if not self.depth:
            return
        if self.table is not None:
            if tag == "tr":
                self.table.append([])
            elif tag in ("td", "th"):
                self.cell = ""
            return
        if tag == "table":
            self.table = []
        elif tag in ("ul", "ol"):
            self.lists.append(tag)
        elif tag == "li":
            kind = "ordered-list-item" if self.lists and self.lists[-1] == "ol" else "unordered-list-item"
            self.start_block(kind)
        elif tag in self.BLOCK_TAGS and self.block is None:
            self.start_block(self.BLOCK_TAGS[tag])
        elif tag in ("strong", "b"):
            self.styles.append(("bold", self.position()))
        elif tag in ("em", "i"):
            self.styles.append(("italic", self.position()))
        elif tag == "a" and attrs.get("href") and self.block is not None:
            self.link = (urllib.parse.urljoin(self.base_url, attrs["href"]), self.position())
        elif tag == "br" and self.block is not None:
            self.block[1] += "\n"

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "article":
            self.depth -= 1
            return
        if self.table is not None:
            if tag in ("td", "th") and self.cell is not None and self.table:
                self.table[-1].append(" ".join(self.cell.split()).replace("|", "/"))
                self.cell = None
            elif tag == "table":
                self.add_table(self.table)
                self.table = None
            return
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        elif tag == "li" or (tag in self.BLOCK_TAGS and self.block is not None
                             and not (tag == "p" and self.block[0].endswith("list-item"))):
            self.end_block()
        elif tag in ("strong", "b", "em", "i") and self.styles and self.block is not None:
            style, start = self.styles.pop()
            if self.position() > start:
                self.block[2].append({"offset": start, "length": self.position() - start, "style": style})
        elif tag == "a" and self.link and self.block is not None:
            url, start = self.link
            self.link = None
            if self.position() > start:
                key = len(self.entities)
                self.entities.append({"key": str(key), "value": {
                    "type": "link", "mutability": "mutable", "data": {"url": url}}})
                self.block[3].append({"key": key, "offset": start, "length": self.position() - start})

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data
        elif self.block is not None:
            # collapse HTML whitespace, but keep the space between inline elements
            text = re.sub(r"\s+", " ", data)
            if not self.block[1] or self.block[1].endswith((" ", "\n")):
                text = text.lstrip()
            self.block[1] += text

    def position(self):
        return len(self.block[1].encode("utf-16-le")) // 2 if self.block else 0

    def start_block(self, kind):
        if self.block is not None:
            self.end_block()
        self.block = [kind, "", [], []]
        self.styles, self.link = [], None

    def end_block(self):
        kind, text, styles, links = self.block
        self.block = None
        stripped = text.rstrip()
        if not stripped or stripped.startswith("Last updated:"):
            return
        block = {"type": kind, "text": stripped}
        if styles:
            block["inline_style_ranges"] = styles
        if links:
            block["entity_ranges"] = links
        self.blocks.append(block)

    def add_table(self, rows):
        rows = [r for r in rows if r]
        if not rows:
            return
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
        lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
        key = len(self.entities)
        self.entities.append({"key": str(key), "value": {
            "type": "markdown", "mutability": "immutable", "data": {"markdown": "\n".join(lines)}}})
        self.blocks.append({"type": "atomic", "text": " ", "entity_ranges": [{"key": key, "offset": 0, "length": 1}]})


@functools.lru_cache(maxsize=None)
def x_article_content(url, blog_name):
    """(title, content_state, cover image url) for a blog article."""
    _, body = http("GET", url, headers={"Accept": "text/html"}, timeout=20)
    page = body.decode("utf-8", errors="replace")
    _, title, description = fetch_article(url)
    parser = ArticleParser(url)
    parser.feed(page)
    blocks = parser.blocks
    # LaunchOrbit repeats the meta description as a lead paragraph under the title
    if blocks and blocks[0]["text"] == description:
        blocks = blocks[1:]
    blocks = [b for b in blocks if not b["text"].startswith("Publish your product on LaunchOrbit")]
    source = f"Originally published on the {blog_name} blog."
    key = len(parser.entities)
    parser.entities.append({"key": str(key), "value": {"type": "link", "mutability": "mutable", "data": {"url": url}}})
    blocks.append({"type": "unstyled", "text": source, "inline_style_ranges": [{"offset": 0, "length": len(source), "style": "italic"}],
                   "entity_ranges": [{"key": key, "offset": source.index(blog_name), "length": len(blog_name) + 5}]})
    meta = MetaParser()
    meta.feed(page)
    image = meta.meta.get("og:image")
    return title, {"blocks": blocks, "entities": parser.entities}, urllib.parse.urljoin(url, image) if image else None


def post_x_article(post):
    """Publish a blog article as a native X Article: upload the cover, create a draft, publish it."""
    title, content, og_image = x_article_content(post["link"], post["blog_name"])
    body = {"title": title, "content_state": content}
    try:
        # a cover with the article's own title, in the blog's design (covers.py)
        from covers import render_cover
        image = render_cover(post["blog"], title)
    except Exception as e:
        warn(f"X article cover could not be rendered, using the page's share image: {e}")
        image = fetch_image(og_image)[1] if og_image else None
    if image:
        try:
            media_id = x_request("POST", "https://api.x.com/2/media/upload", {
                "media": base64.b64encode(image).decode(), "media_category": "tweet_image"})["data"]["id"]
            body["cover_media"] = {"media_category": "tweet_image", "media_id": media_id}
        except Exception as e:
            warn(f"X article cover failed, publishing without it: {e}")
    draft = x_request("POST", "https://api.x.com/2/articles/draft", body)["data"]
    data = x_request("POST", f"https://api.x.com/2/articles/{draft['id']}/publish")["data"]
    result = {"id": data["post_id"], "article_id": draft["id"],
              "url": f"https://x.com/i/web/status/{data['post_id']}", "cost_usd": None}
    # The article API takes no text, so the caption goes out as a quote of the article.
    caption = x_text(post)
    if caption:
        try:
            quote = x_request("POST", "https://api.x.com/2/tweets",
                              {"text": caption, "quote_tweet_id": data["post_id"]})["data"]
            result.update(caption_id=quote["id"], url=f"https://x.com/i/web/status/{quote['id']}",
                          cost_usd=x_cost(caption))
        except Exception as e:
            warn(f"X article published, but its caption failed: {e}")
    return result


def post_x(post):
    if post.get("x_article"):
        return post_x_article(post)
    text = x_text(post)
    payload = {"text": text}
    if post_images(post):
        payload["media"] = {"media_ids": [x_upload_image(post, image) for image in post_images(post)]}
    if post.get("poll"):
        payload["poll"] = {"options": post["poll"], "duration_minutes": post.get("poll_minutes", 1440)}
    data = x_request("POST", "https://api.x.com/2/tweets", payload)["data"]
    result = {"id": data["id"], "url": f"https://x.com/i/web/status/{data['id']}", "cost_usd": x_cost(text)}
    if len(post_images(post)) > 1:
        result["format"] = "slides"
    return result


def verify_x():
    user = x_request("GET", "https://api.x.com/2/users/me")["data"]
    return f"@{user['username']}"


# ---------------------------------------------------------------- Bluesky

def bluesky_session():
    host = os.environ.get("BLUESKY_PDS", "https://bsky.social").rstrip("/")
    _, body = http("POST", f"{host}/xrpc/com.atproto.server.createSession", json_body={
        "identifier": env("BLUESKY_HANDLE"), "password": env("BLUESKY_APP_PASSWORD")})
    session = json.loads(body)
    return host, {"Authorization": f"Bearer {session['accessJwt']}"}, session


def bluesky_facets(text):
    """Make links and hashtags clickable. Bluesky indexes facets by UTF-8 byte offset."""
    def byte_range(start, end):
        return {"byteStart": len(text[:start].encode()), "byteEnd": len(text[:end].encode())}

    facets = [{"index": byte_range(start, end),
               "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}]}
              for start, end, url in find_links(text)]
    for m in HASHTAG_RE.finditer(text):
        tag = m.group(1)
        if not tag.isdigit() and len(tag) <= 64:
            facets.append({"index": byte_range(m.start(), m.end()),
                           "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}]})
    return facets


def bluesky_card(host, auth, link):
    preview = fetch_preview(link)
    if not preview:
        return None
    external = {"uri": link, "title": preview["title"][:300], "description": preview["description"][:1000]}
    if preview["image"]:
        try:
            content_type, data = fetch_image(preview["image"])
            if len(data) > 1_000_000:
                warn("Link card image is over Bluesky's 1 MB limit; posting the card without it")
            else:
                _, body = http("POST", f"{host}/xrpc/com.atproto.repo.uploadBlob",
                               headers={**auth, "Content-Type": content_type}, data=data)
                external["thumb"] = json.loads(body)["blob"]
        except Exception as e:
            warn(f"Bluesky link card image failed, posting without it: {e}")
    return {"$type": "app.bsky.embed.external", "external": external}


def bluesky_image(host, auth, post):
    images = []
    for item in post_images(post):
        content_type, data, size = load_image(post, item["path"])
        _, body = http("POST", f"{host}/xrpc/com.atproto.repo.uploadBlob",
                       headers={**auth, "Content-Type": content_type}, data=data)
        image = {"alt": item.get("alt", ""), "image": json.loads(body)["blob"]}
        if size:
            image["aspectRatio"] = {"width": size[0], "height": size[1]}
        images.append(image)
    return {"$type": "app.bsky.embed.images", "images": images}


def post_bluesky(post):
    host, auth, session = bluesky_session()
    text, link = body_text(post, "bluesky"), post.get("link")
    # A Bluesky post holds one embed: an image wins over a link card, and the link goes in the text.
    if post_images(post):
        embed = bluesky_image(host, auth, post)
    else:
        embed = bluesky_card(host, auth, link) if link else None
    if link and (post_images(post) or not embed):
        text = with_link(text, link)
    record = {"$type": "app.bsky.feed.post", "text": text, "createdAt": now_utc(),
              "langs": [post.get("lang", "en")]}
    facets = bluesky_facets(text)
    if facets:
        record["facets"] = facets
    if embed:
        record["embed"] = embed
    _, body = http("POST", f"{host}/xrpc/com.atproto.repo.createRecord", headers=auth, json_body={
        "repo": session["did"], "collection": "app.bsky.feed.post", "record": record})
    uri = json.loads(body)["uri"]
    return {"id": uri, "url": f"https://bsky.app/profile/{session['did']}/post/{uri.rsplit('/', 1)[1]}"}


def verify_bluesky():
    return "@" + bluesky_session()[2]["handle"]


# ---------------------------------------------------------------- LinkedIn

# LinkedIn's "little text" format: these characters must be escaped or the post gets cut off.
LINKEDIN_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")


def linkedin_escape(text):
    out, pos = [], 0
    for m in HASHTAG_RE.finditer(text):
        out.append(LINKEDIN_RESERVED.sub(r"\\\1", text[pos:m.start()]))
        out.append("{hashtag|\\#|" + LINKEDIN_RESERVED.sub(r"\\\1", m.group(1)) + "}")
        pos = m.end()
    out.append(LINKEDIN_RESERVED.sub(r"\\\1", text[pos:]))
    return "".join(out)


def linkedin_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "LinkedIn-Version": os.environ.get("LINKEDIN_VERSION", DEFAULT_LINKEDIN_VERSION),
        "X-Restli-Protocol-Version": "2.0.0",
    }


def linkedin_upload_image(token, owner, image_url=None, image=None):
    content_type, data = image if image else fetch_image(image_url)
    _, body = http("POST", "https://api.linkedin.com/rest/images?action=initializeUpload",
                   headers=linkedin_headers(token),
                   json_body={"initializeUploadRequest": {"owner": owner}})
    upload = json.loads(body)["value"]
    http("PUT", upload["uploadUrl"],
         headers={"Authorization": f"Bearer {token}", "Content-Type": content_type}, data=data)
    return upload["image"]


def linkedin_article(token, author, link):
    preview = fetch_preview(link)
    if not preview:
        return None
    article = {"source": link, "title": preview["title"][:400]}
    if preview["description"]:
        article["description"] = preview["description"][:4000]
    if preview["image"]:
        try:
            article["thumbnail"] = linkedin_upload_image(token, author, preview["image"])
        except Exception as e:
            warn(f"LinkedIn link card image failed, posting without it: {e}")
    return {"article": article}


def post_linkedin(post):
    token, author = env("LINKEDIN_ACCESS_TOKEN"), env("LINKEDIN_AUTHOR_URN")
    text, link = body_text(post, "linkedin"), post.get("link")
    if post_images(post):
        content_type, data, _ = load_image(post)
        urn = linkedin_upload_image(token, author, image=(content_type, data))
        content = {"media": {"id": urn, "altText": post_images(post)[0].get("alt", "")[:4000]}}
    else:
        content = linkedin_article(token, author, link) if link else None

    def send(text, content):
        payload = {
            "author": author,
            "commentary": linkedin_escape(text),
            "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                             "thirdPartyDistributionChannels": []},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if content:
            payload["content"] = content
        headers, _ = http("POST", "https://api.linkedin.com/rest/posts",
                          headers=linkedin_headers(token), json_body=payload)
        return headers.get("x-restli-id")

    if post_images(post):
        urn = send(with_link(text, link), content)
    elif content:
        try:
            urn = send(text, content)
        except RuntimeError as e:
            warn(f"LinkedIn rejected the link card, posting the link in the text instead: {e}")
            urn = send(with_link(text, link), None)
    else:
        urn = send(with_link(text, link), None)
    return {"id": urn, "url": f"https://www.linkedin.com/feed/update/{urn}/"}


def verify_linkedin():
    _, body = http("GET", "https://api.linkedin.com/v2/userinfo",
                   headers={"Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN')}"})
    return json.loads(body).get("name", "connected")


def check_linkedin_expiry(today):
    expires = os.environ.get("LINKEDIN_TOKEN_EXPIRES")
    if not expires or not os.environ.get("LINKEDIN_ACCESS_TOKEN"):
        return
    days = (dt.date.fromisoformat(expires) - today).days
    if days < 0:
        warn(f"LinkedIn token expired on {expires}. Run: python3 linkedin_auth.py")
    elif days <= 10:
        warn(f"LinkedIn token expires in {days} days ({expires}). Run: python3 linkedin_auth.py")


POSTERS = {"x": post_x, "bluesky": post_bluesky, "linkedin": post_linkedin}
VERIFIERS = {"x": verify_x, "bluesky": verify_bluesky, "linkedin": verify_linkedin}


# ---------------------------------------------------------------- commands

def show(post, platform):
    if platform == "x" and post.get("x_article"):
        title, content, cover = x_article_content(post["link"], post["blog_name"])
        blocks = content["blocks"]
        try:
            from covers import render_cover
            cover = f"cover {len(render_cover(post['blog'], title)) // 1024} KB"
        except Exception as e:
            cover = f"cover failed: {e}"
        log(f"--- x: {post['id']} (X Article: {len(blocks)} blocks, {cover})")
        log(f"# {title}")
        for block in blocks[:6]:
            log(f"[{block['type']}] {block['text'][:160]}")
        log(f"... {len(blocks) - 6} more blocks" if len(blocks) > 6 else "")
        log(f"[caption, quoting the article]\n{x_text(post)}\n")
        return
    text = planned_text(post, platform)
    extra = f", ${x_cost(text):.3f}" if platform == "x" else ""
    if not configured(platform):
        extra += ", no credentials yet"
    log(f"--- {platform}: {post['id']} ({text_length(text, platform)}/{LIMITS[platform]} chars{extra})")
    if platform != "x" and post.get("link"):
        log(body_text(post, platform))
        log(f"[link card: {post['link']}]")
    else:
        log(text)
    for image in post_images(post):
        log(f"[image: {image['path']}]")
    if platform == "x" and post.get("poll"):
        log("[poll: " + " | ".join(post["poll"]) + f", {post.get('poll_minutes', 1440) // 60} h]")
    log("")


def cmd_check(args):
    posts, state, today = load_queue(), load_state(), local_today()
    errors = 0
    log(f"Today is {today} ({os.environ.get('POSTER_TIMEZONE', 'UTC')}). {len(posts)} posts in the queue.\n")
    for post in posts:
        date = post_date(post)
        status = "draft" if post.get("draft") else f"from {date}" if date else "anytime"
        cells, found = [], []
        for platform in post.get("platforms", PLATFORMS):
            text = planned_text(post, platform)
            done = platform in state.get(post["id"], {})
            cells.append(f"{platform} {'posted' if done else f'{text_length(text, platform)}/{LIMITS[platform]}'}")
            if not done:
                found += problems(post, platform)
        log(f"{post['id']:<36} {status:<16} {' | '.join(cells)}")
        for problem in found:
            log(f"  ERROR: {problem}")
        errors += len(found)
        x_body = body_text(post, "x")
        if ("x" in post.get("platforms", PLATFORMS) and "x" not in state.get(post["id"], {})
                and find_links(x_body) and not post.get("x_include_link")):
            log(f"  note: the X text contains a link, so it costs ${X_COST_WITH_LINK:.2f} instead of ${X_COST_PLAIN:.3f}")

    log("\nSchedule (UTC): " + ", ".join(f"{h:02d}:xx " + " + ".join("/".join(k) for k in jobs)
                                       for h, jobs in SLOTS.items()))
    log("Next up:")
    for kind in [*BLOGS, "promo", "connect", "reach"]:
        if kind in BLOGS:
            try:
                left = sum(1 for url in blog_urls(kind)
                           if not article_done(kind, url, state))
                post = next_article(kind, posts, state)
            except Exception as e:
                log(f"  {kind:<12} could not load the blog: {e}")
                continue
            log(f"  {kind:<12} {post['id'] if post else 'caught up'}  ({left} articles not posted yet)")
            if post and not args.quiet:
                for platform in post["platforms"]:
                    if not done_on(post["id"], platform, state):
                        show(post, platform)
        else:
            post = next_post(posts, state, "x", today, kind=kind)
            left = sum(1 for p in posts if p.get("kind") == kind and is_due(p, today) and "x" not in state.get(p["id"], {}))
            log(f"  {kind:<12} {post['id'] if post else 'nothing left'}  ({left} left)")
    check_linkedin_expiry(today)
    return 1 if errors else 0


def publish(post, platform, state, dry_run):
    """Post to one platform and record it. Returns 1 on failure, else 0."""
    if problems(post, platform):
        warn(f"{platform}: not posting {post['id']}: {'; '.join(problems(post, platform))}")
        return 1
    if dry_run:
        show(post, platform)
        return 0
    try:
        result = POSTERS[platform](post)
    except Exception as e:
        warn(f"{platform}: failed to post {post['id']}: {e}")
        return 1
    record = state.setdefault(post["id"], {})
    if platform in record:
        record[f"{platform}_earlier"] = record[platform]
    record[platform] = {**result, "posted_at": now_utc()}
    save_state(state)  # save after every success so a later failure can't cause a double post
    log(f"{platform}: posted {post['id']} -> {result['url']}")
    return 0


def run_slot(args):
    """--lane auto: post what SLOTS says for this hour, to every platform each post is for."""
    posts, state, today = load_queue(), load_state(), local_today()
    hour = args.hour if args.hour is not None else dt.datetime.now(dt.timezone.utc).hour
    min_gap = int(os.environ.get("X_MIN_GAP_MINUTES", "0"))
    failures = 0
    for kinds in SLOTS.get(hour, []):
        for kind in kinds:
            try:
                post = scheduled_post(kind, posts, state, today)
            except Exception as e:
                warn(f"{kind}: could not load articles: {e}")
                continue
            if post:
                break
        else:
            log(f"{hour:02d}:00 UTC slot ({', '.join(kinds)}): nothing left to post")
            if any(k not in BLOGS for k in kinds):
                # an empty queue fails the run, so GitHub emails instead of the slot going quiet
                warn(f"No {'/'.join(kinds)} posts left in queue.toml. Ask Claude for a new batch.")
                failures += 1
            continue
        log(f"{hour:02d}:00 UTC slot: {kind} -> {post['id']}")
        for platform in post.get("platforms", PLATFORMS):
            if args.platforms and platform not in args.platforms:
                continue
            if done_on(post["id"], platform, state):
                continue
            if not configured(platform) and not args.dry_run:
                log(f"{platform}: no credentials, skipping")
                continue
            # keeps a run that fires twice from double posting
            since = minutes_since_last_post(state, platform)
            if platform == "x" and min_gap and since is not None and since < min_gap and not args.dry_run:
                log(f"x: last post was {since:.0f} min ago (minimum gap {min_gap}), skipping")
                continue
            failures += publish(post, platform, state, args.dry_run)
    return 1 if failures or queue_running_low(posts, state, today) else 0


# Fail the run (GitHub then emails) once a queue kind has less than this many days left.
LOW_QUEUE_DAYS = 2


def queue_running_low(posts, state, today):
    per_day = {}
    for jobs in SLOTS.values():
        for kinds in jobs:
            if kinds[0] not in BLOGS:
                per_day[kinds[0]] = per_day.get(kinds[0], 0) + 1
    low = False
    for kind, daily in per_day.items():
        left = sum(1 for p in posts if p.get("kind") == kind and is_due(p, today) and "x" not in state.get(p["id"], {}))
        if left < daily * LOW_QUEUE_DAYS:
            warn(f"Only {left} {kind} posts left in queue.toml (about {left / daily:.1f} days). "
                 f"Ask Claude for a new batch.")
            low = True
    return low


def cmd_run(args):
    if args.lane == "auto":
        return run_slot(args)
    posts, state, today = load_queue(), load_state(), local_today()
    check_linkedin_expiry(today)
    failures = 0
    for platform in args.platforms or PLATFORMS:
        post = next_post(posts, state, platform, today, args.lane)
        # Extra-lane runs keep a minimum gap so late, bunched-up scheduled runs
        # don't fire several posts in a row. Main runs always post, so X and
        # Bluesky stay in step on shared posts.
        min_gap = int(os.environ.get(f"{platform.upper()}_MIN_GAP_MINUTES", "0"))
        since = minutes_since_last_post(state, platform)
        if args.lane == "extra" and min_gap and since is not None and since < min_gap:
            log(f"{platform}: last post was {since:.0f} min ago (minimum gap {min_gap}), skipping")
            continue
        if not configured(platform) and not args.dry_run:
            log(f"{platform}: no credentials, skipping")
            continue
        if not post:
            log(f"{platform}: nothing due")
            continue
        failures += publish(post, platform, state, args.dry_run)
    return 1 if failures else 0


def cmd_verify(args):
    failures = 0
    for platform in args.platforms or PLATFORMS:
        if not configured(platform):
            log(f"{platform:<9} no credentials")
            continue
        try:
            log(f"{platform:<9} OK, posting as {VERIFIERS[platform]()}")
        except Exception as e:
            failures += 1
            log(f"{platform:<9} FAILED: {e}")
    check_linkedin_expiry(local_today())
    return 1 if failures else 0


def main():
    load_env()
    parser = argparse.ArgumentParser(description="Post queued updates to X, Bluesky and LinkedIn.")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="validate queue.toml and show what posts next")
    check.add_argument("--quiet", action="store_true", help="don't print the next articles in full")
    for name, help_text in (("run", "post the next due item to each platform"),
                            ("verify", "test credentials without posting")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--platforms", type=lambda s: [x.strip() for x in s.split(",")],
                       help="comma-separated subset, e.g. bluesky,linkedin")
        if name == "run":
            p.add_argument("--dry-run", action="store_true", help="show what would be posted")
            p.add_argument("--lane", choices=["auto", "main", "extra"],
                           help='auto: post what SLOTS says for this hour; main: skip X-only posts; '
                                'extra: only posts with platforms = ["x"]')
            p.add_argument("--hour", type=int, help="with --lane auto, act as if it's this UTC hour")
    args = parser.parse_args()
    if getattr(args, "platforms", None) and set(args.platforms) - set(PLATFORMS):
        parser.error(f"--platforms must be from: {', '.join(PLATFORMS)}")
    return {"check": cmd_check, "run": cmd_run, "verify": cmd_verify}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
