#!/usr/bin/env python3
"""How recent X posts did, grouped by kind of post.

  python3 stats.py --since 2026-11-22      every post since that day
  python3 stats.py --since 2026-11-22 --top 40

Reads your own posts through the X API with the keys in .env. X bills reads,
about $0.005 per post returned, so a week of posts costs around $0.30.
Posts that aren't in state/posted.json (ones you wrote yourself) show as "manual".
"""

import argparse
import json
import statistics
import urllib.parse

import poster


def get(url, params):
    auth = poster.oauth1_header("GET", url, poster.env("X_API_KEY"), poster.env("X_API_SECRET"),
                                poster.env("X_ACCESS_TOKEN"), poster.env("X_ACCESS_TOKEN_SECRET"), params)
    _, body = poster.http("GET", url + "?" + urllib.parse.urlencode(params), headers={"Authorization": auth})
    return json.loads(body)


def kind_of(post_id, queue):
    if post_id == "manual":
        return "manual"
    if "-blog-" in post_id:
        return post_id.split("-blog-")[0] + " article"
    return queue.get(post_id, {}).get("kind") or ("connect" if "connect" in post_id else post_id.split("-")[0])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", required=True, help="YYYY-MM-DD (UTC)")
    parser.add_argument("--top", type=int, default=25, help="how many posts to list")
    args = parser.parse_args()
    poster.load_env()

    me = get("https://api.x.com/2/users/me", {"user.fields": "public_metrics"})["data"]
    tweets, token = [], None
    while True:
        params = {"max_results": "100", "start_time": f"{args.since}T00:00:00Z", "exclude": "replies,retweets",
                  "tweet.fields": "public_metrics,created_at"}
        if token:
            params["pagination_token"] = token
        page = get(f"https://api.x.com/2/users/{me['id']}/tweets", params)
        tweets += page.get("data", [])
        token = page.get("meta", {}).get("next_token")
        if not token:
            break

    state = poster.load_state()
    queue = {p["id"]: p for p in poster.load_queue()}
    ids = {v["x"]["id"]: k for k, v in state.items() if isinstance(v.get("x"), dict) and "id" in v["x"]}
    rows = []
    for t in tweets:
        m = t["public_metrics"]
        post_id = ids.get(t["id"], "manual")
        rows.append((m["impression_count"], m["reply_count"], m["like_count"], kind_of(post_id, queue),
                     post_id, t["created_at"][5:16].replace("T", " "), " ".join(t["text"].split())[:80]))
    rows.sort(reverse=True)

    print(f"@{me['username']}: {me['public_metrics']['followers_count']} followers, "
          f"{len(rows)} posts since {args.since} (about ${len(rows) * 0.005 + 0.01:.2f} in X reads)\n")
    print("impressions  replies  likes  kind / post")
    for views, replies, likes, kind, post_id, when, text in rows[:args.top]:
        print(f"{views:>11}  {replies:>7}  {likes:>5}  {kind}: {when} | {text}")
    by_kind = {}
    for row in rows:
        by_kind.setdefault(row[3], []).append(row[0])
    print("\nkind                 posts   median   max")
    for kind, views in sorted(by_kind.items(), key=lambda kv: -statistics.median(kv[1])):
        print(f"{kind:<20} {len(views):>5}  {statistics.median(views):>7}  {max(views):>5}")


if __name__ == "__main__":
    main()
