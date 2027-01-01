#!/usr/bin/env python3
"""Check a batch of X posts and add it to queue.toml.

  python3 add_posts.py --left          days of posts left per kind
  python3 add_posts.py batch.json      check the batch; add it only if every post passes

batch.json is {"connect": ["text", ...], "reach": ["text", ...]}. A post is refused if
it's too long, has a link (X charges $0.20), an em dash, asks for follows, likes or
reposts, or reads like a post that's already in the queue or was posted before.
"""

import argparse
import difflib
import json
import re
import sys

import poster

KINDS = ("connect", "reach")
BEGGING = re.compile(r"\b(follow me|follow back|follow for|drop a follow|like and|retweet|repost this|rt this|i'?ll follow)\b", re.I)
PER_DAY = {"connect": 4, "reach": 3}  # reach also fills article slots with nothing new


def normal(text):
    return " ".join(re.sub(r"#\w+|[^\w\s]", "", text.lower()).split())


def left(kind, posts, state):
    return sum(1 for p in posts if p.get("kind") == kind and not p.get("draft") and "x" not in state.get(p["id"], {}))


def similar(a, b):
    m = difflib.SequenceMatcher(None, a, b)
    return m.real_quick_ratio() > .8 and m.quick_ratio() > .8 and m.ratio() > .8


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("batch", nargs="?", help="JSON file with the new posts")
    parser.add_argument("--left", action="store_true", help="show how many days of posts are left")
    args = parser.parse_args()
    posts, state = poster.load_queue(), poster.load_state()
    if args.left or not args.batch:
        for kind in KINDS:
            n = left(kind, posts, state)
            print(f"{kind}: {n} posts left, about {n / PER_DAY[kind]:.0f} days")
        return 0

    batch = json.load(open(args.batch))
    if set(batch) - set(KINDS):
        sys.exit(f"unknown kind(s): {sorted(set(batch) - set(KINDS))}")
    seen = [(p["id"], normal(p.get("text", ""))) for p in posts]
    lines, errors = [], []
    for kind in KINDS:
        numbers = [int(m.group(1)) for p in posts if (m := re.fullmatch(rf"{kind}-(\d+)", p["id"]))]
        for n, text in enumerate(batch.get(kind, []), max(numbers, default=0) + 1):
            text, post_id = text.strip(), f"{kind}-{n:02d}"
            post = {"id": post_id, "kind": kind, "platforms": ["x"], "text": text}
            found = poster.problems(post, "x")
            if poster.find_links(text):
                found.append("has a link")
            if "—" in text or "'''" in text:
                found.append("has an em dash or '''")
            if BEGGING.search(text):
                found.append("asks for follows, likes or reposts")
            if kind == "connect" and "#connect" not in text:
                found.append("no #connect")
            plain = normal(text)
            found += [f"too close to {pid}" for pid, other in seen if similar(plain, other)][:1]
            seen.append((post_id, plain))
            errors += [f"{post_id}: {problem} | {text[:60]!r}" for problem in found]
            lines += ["", "[[post]]", f'id = "{post_id}"', f'kind = "{kind}"', 'platforms = ["x"]', "text = '''", text, "'''"]
    if errors:
        print("\n".join(errors))
        print(f"\n{len(errors)} problem(s), nothing added. Fix those posts and run again.")
        return 1
    with poster.QUEUE_FILE.open("a") as f:
        f.write("\n".join(lines) + "\n")
    added = poster.load_queue()
    for kind in KINDS:
        n = left(kind, added, state)
        print(f"{kind}: added {len(batch.get(kind, []))}, now {n} left, about {n / PER_DAY[kind]:.0f} days")
    return 0


if __name__ == "__main__":
    sys.exit(main())
