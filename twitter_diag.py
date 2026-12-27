"""Fetch the recent posts of every X account that X_HANDLE follows.

Writes data/accounts.json (the following list) and data/tweets.json (the posts, the raw
material of the report). No AI and no Discord: the report is written from data/tweets.json.

Environment:
  APIFY_API_KEY     required
  X_HANDLE          whose following list is used (default SadettinZ_)
  WINDOW_HOURS      how far back to look (default 24)
  REFRESH_ACCOUNTS  "true" = fetch the following list again even if the saved one is recent
  ACCOUNT_FILTER    only these accounts, comma separated (default: all)
"""
import html
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

APIFY = "https://api.apify.com/v2"
APIFY_API_KEY = os.getenv("APIFY_API_KEY") or ""
X_HANDLE = (os.getenv("X_HANDLE") or "SadettinZ_").strip().lstrip("@")
WINDOW_HOURS = float(os.getenv("WINDOW_HOURS") or 24)
REFRESH_ACCOUNTS = (os.getenv("REFRESH_ACCOUNTS") or "").strip().lower() in ("1", "true", "yes")
ACCOUNT_FILTER = {h.strip().lstrip("@").lower() for h in (os.getenv("ACCOUNT_FILTER") or "").split(",") if h.strip()}

ACCOUNTS_MAX_AGE_DAYS = 7
ACCOUNTS_PER_RUN = 8      # accounts per Apify run
PARALLEL_RUNS = 3         # the free Apify plan allows 5 at once, shared with the YouTube scrape
MAX_POSTS_PER_RUN = 1000  # cost ceiling per Apify run; reaching it is reported as a problem

DATA_DIR = "/tmp/twdata"
ACCOUNTS_FILE = os.path.join(DATA_DIR, "accounts.json")
TWEETS_FILE = os.path.join(DATA_DIR, "tweets.json")
ISTANBUL_TZ = timezone(timedelta(hours=3))


def log(msg):
    print(f"[{datetime.now(ISTANBUL_TZ):%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------

def apify(method, path, **kwargs):
    r = requests.request(method, f"{APIFY}/{path}", timeout=90,
                         headers={"Authorization": f"Bearer {APIFY_API_KEY}"}, **kwargs)
    if r.status_code >= 400:
        raise RuntimeError(f"Apify {r.status_code}: {r.text[:300]}")
    return r.json()


def run_actor(actor, actor_input, timeout_s=420):
    """Run an actor and return its rows. Raises when it fails or returns nothing.

    An actor that refuses the free plan still ends as SUCCEEDED with 0 rows and says so only
    in its status message, so an empty result is never accepted silently."""
    run = apify("POST", f"acts/{actor}/runs", params={"timeout": timeout_s}, json=actor_input)["data"]
    deadline = time.time() + timeout_s + 60
    while run["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
        if time.time() > deadline:
            raise RuntimeError(f"{actor}: run {run['id']} did not finish")
        time.sleep(4)
        run = apify("GET", f"actor-runs/{run['id']}")["data"]
    if run["status"] != "SUCCEEDED":
        raise RuntimeError(f"{actor}: {run['status']} {run.get('statusMessage') or ''}")
    rows = apify("GET", f"datasets/{run['defaultDatasetId']}/items", params={"clean": "true"})
    if not rows:
        raise RuntimeError(f"{actor}: 0 rows. {run.get('statusMessage') or ''}")
    return rows


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

FOLLOWING_SOURCES = [
    ("data-slayer~twitter-followings", lambda h: {"userId": h}),
    ("api-ninja~x-twitter-followers-scraper",
     lambda h: {"urls": [f"https://x.com/{h}/following"], "maxResults": 1000, "scrapeAllResults": False}),
]


def fetch_accounts():
    """The following list as [{handle, name}].

    A source sometimes repeats some accounts and leaves others out, with the right row count.
    Repeated rows are therefore the sign of an incomplete list, and the next source is added."""
    found, errors = {}, []
    for actor, build_input in FOLLOWING_SOURCES:
        try:
            rows = run_actor(actor, build_input(X_HANDLE))
        except Exception as e:
            errors.append(str(e))
            log(f"❌ {e}")
            continue
        handles = [str(r.get("screen_name") or r.get("userName") or r.get("username") or "").lstrip("@") for r in rows]
        for r, h in zip(rows, handles):
            if h and h.lower() != X_HANDLE.lower():
                found.setdefault(h.lower(), {"handle": h, "name": r.get("name") or h})
        repeated = len(handles) - len({h.lower() for h in handles if h})
        log(f"👥 {actor}: {len(rows)} rows, {repeated} repeated, {len(found)} accounts so far")
        if not repeated:
            break
    if not found:
        raise RuntimeError("following list could not be fetched: " + " | ".join(errors))
    return sorted(found.values(), key=lambda a: a["handle"].lower())


def get_accounts(now):
    saved = None
    if os.path.exists(ACCOUNTS_FILE):
        with open(ACCOUNTS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        if saved["followed_by"].lower() != X_HANDLE.lower():
            saved = None
    age = now - datetime.fromisoformat(saved["fetched_at"]) if saved else None
    if saved and not REFRESH_ACCOUNTS and age < timedelta(days=ACCOUNTS_MAX_AGE_DAYS):
        log(f"👥 {len(saved['accounts'])} accounts from the saved list ({saved['fetched_at'][:10]})")
        return saved["accounts"], []
    try:
        accounts = fetch_accounts()
    except Exception as e:
        if not saved:
            raise
        log(f"⚠️ {e}; using the list of {saved['fetched_at'][:10]}")
        return saved["accounts"], [f"The following list could not be refreshed; the list of {saved['fetched_at'][:10]} was used."]
    if saved:
        old, new = ({a["handle"] for a in x} for x in (saved["accounts"], accounts))
        log(f"👥 newly followed: {sorted(new - old) or '-'} | no longer followed: {sorted(old - new) or '-'}")
    write_json(ACCOUNTS_FILE, {"followed_by": X_HANDLE, "fetched_at": now.isoformat(), "accounts": accounts})
    return accounts, []


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------

def _clean_text(text, entities):
    """Replace t.co links with the real addresses and drop the links of attached media."""
    text = html.unescape(text or "")
    links = []
    for u in (entities or {}).get("urls") or []:
        if u.get("url") and u.get("expanded_url"):
            text = text.replace(u["url"], u["expanded_url"])
            links.append(u["expanded_url"])
    for m in (entities or {}).get("media") or []:
        if m.get("url"):
            text = text.replace(m["url"], "")
    return re.sub(r"[ \t]+", " ", text).strip(), links


def _post(post_id, parent, user_handle, user_name, raw_text, entities, created, stats, is_quote):
    text, links = _clean_text(raw_text, entities)
    media = [m.get("type") for m in (entities or {}).get("media") or []]
    return {"id": post_id, "parent": parent if parent != post_id else None,
            "handle": user_handle, "name": user_name, "text": text,
            "url": f"https://x.com/{user_handle}/status/{post_id}",
            "created_at": parsedate_to_datetime(created).astimezone(timezone.utc),
            **{k: int(v or 0) for k, v in stats.items()},
            "is_quote": bool(is_quote), "is_retweet": text.startswith("RT @"),
            "links": links, "media": sorted({m for m in media if m})}


def parse_gentle_cloud(r):
    core = r["user"]["core"]
    return _post(r["id_str"], r.get("conversation_id_str"), core["screen_name"], core["name"],
                 r["full_text"], r.get("entities"), r["created_at"],
                 {"likes": r.get("favorite_count"), "retweets": r.get("retweet_count"),
                  "replies": r.get("reply_count"), "views": r.get("views_count")}, r.get("is_quote_status"))


def parse_altimis(r):
    t = r.get("tweet") or {}
    replied_to = r.get("in_reply_to_screen_name") or t.get("in_reply_to_screen_name")
    if replied_to and replied_to.lower() != r["handle"].lower():
        return None  # a reply to somebody else
    return _post(r["id"].removeprefix("tweet-"), r.get("in_reply_to_status_id") or t.get("in_reply_to_status_id"),
                 r["handle"], r["user"]["name"], r["text"],
                 {"urls": (t.get("entities") or {}).get("urls"), "media": t.get("media")}, r["created_at"],
                 {"likes": r.get("favorite_count"), "retweets": r.get("retweet_count"),
                  "replies": r.get("reply_count"), "views": r.get("view_count")}, r.get("is_quote"))


# Tried in this order for each group of accounts; the next one is used only when one fails.
#   gentle_cloud: $0.40 per 1,000 posts on the free Apify plan. since_date is inclusive, whole days.
#   altimis: free-plan trial of 1,000 posts in total.
POST_SOURCES = [
    ("gentle_cloud~twitter-tweets-scraper", parse_gentle_cloud, lambda handles, since, until: {
        "start_urls": [{"url": f"https://x.com/{h}"} for h in handles],
        "since_date": f"{since:%Y-%m-%d}", "result_count": str(MAX_POSTS_PER_RUN)}),
    ("altimis~scweet", parse_altimis, lambda handles, since, until: {
        "scrape": "tweets", "search_sort": "Latest", "max_items": MAX_POSTS_PER_RUN,
        "search_terms": [f"from:{h} since:{since:%Y-%m-%d_%H:%M:%S}_UTC until:{until:%Y-%m-%d_%H:%M:%S}_UTC"
                         for h in handles]}),
]


def fetch_group(handles, since, until):
    """Posts of one group of accounts: (posts, problems)."""
    errors = []
    for actor, parse, build_input in POST_SOURCES:
        try:
            rows = run_actor(actor, build_input(handles, since, until))
            posts = [p for p in map(parse, rows) if p]
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
            log(f"❌ {actor} [{handles[0]}…]: {type(e).__name__}: {e}")
            continue
        log(f"🐦 {actor} [{', '.join(handles)}]: {len(rows)} rows")
        problems = []
        if len(rows) >= MAX_POSTS_PER_RUN:
            problems.append(f"Limit of {MAX_POSTS_PER_RUN} posts reached, some are missing: {', '.join(handles)}")
        return posts, problems
    # Quiet accounts and a refusal both give 0 rows, so the reason is passed on.
    return [], [f"No posts returned for {', '.join(handles)} ({' | '.join(errors)[:300]})"]


def merge_threads(posts):
    """Join an account's reply chain to itself into one entry, in time order."""
    by_id = {p["id"]: p for p in posts}

    def root(p):
        seen = set()
        while p["parent"] in by_id and by_id[p["parent"]]["handle"] == p["handle"] and p["id"] not in seen:
            seen.add(p["id"])
            p = by_id[p["parent"]]
        return p["id"]

    threads = {}
    for p in sorted(posts, key=lambda p: p["created_at"]):
        threads.setdefault(root(p), []).append(p)
    out = []
    for parts in threads.values():
        head = dict(parts[0])
        head["text"] = "\n\n".join(p["text"] for p in parts if p["text"])
        head["thread_parts"] = len(parts)
        head["links"] = list(dict.fromkeys(link for p in parts for link in p["links"]))
        head["media"] = sorted({m for p in parts for m in p["media"]})
        head["is_quote"] = any(p["is_quote"] for p in parts)
        parent = head.pop("parent")
        # A later part of a thread that began before the window.
        head["continues"] = f"https://x.com/{head['handle']}/status/{parent}" if parent else None
        out.append(head)
    return out


def fetch_posts(accounts, since, until):
    handles = [a["handle"] for a in accounts]
    groups = [handles[i:i + ACCOUNTS_PER_RUN] for i in range(0, len(handles), ACCOUNTS_PER_RUN)]
    with ThreadPoolExecutor(PARALLEL_RUNS) as pool:
        results = list(pool.map(lambda g: fetch_group(g, since, until), groups))
    problems = [p for _, ps in results for p in ps]
    wanted = {h.lower() for h in handles}
    unique = {p["id"]: p for posts, _ in results for p in posts
              if p["handle"].lower() in wanted and since <= p["created_at"] <= until}
    posts = [p for p in merge_threads(list(unique.values())) if p["text"]]
    posts.sort(key=lambda p: (p["handle"].lower(), p["created_at"]))
    return posts, problems


# ---------------------------------------------------------------------------

def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1,
                  default=lambda d: d.astimezone(ISTANBUL_TZ).isoformat(timespec="seconds"))
        f.write("\n")


def main():
    if not APIFY_API_KEY:
        sys.exit("APIFY_API_KEY is not set")
    until = datetime.now(timezone.utc)
    since = until - timedelta(hours=WINDOW_HOURS)
    accounts, problems = get_accounts(until)
    if ACCOUNT_FILTER:
        accounts = [a for a in accounts if a["handle"].lower() in ACCOUNT_FILTER]
        if not accounts:
            sys.exit(f"None of these accounts is in the following list: {', '.join(sorted(ACCOUNT_FILTER))}")
    posts, post_problems = fetch_posts(accounts, since, until)
    problems += post_problems
    if not posts:
        # Keep the previous tweets.json and turn the run red instead of saving an empty result.
        sys.exit("No posts fetched. " + " || ".join(problems))
    counts = Counter(p["handle"].lower() for p in posts)
    silent = [a["handle"] for a in accounts if not counts[a["handle"].lower()]]
    write_json(TWEETS_FILE, {
        "date": f"{until.astimezone(ISTANBUL_TZ):%d.%m.%Y}", "since": since, "until": until,
        "accounts": len(accounts), "accounts_without_posts": silent, "problems": problems, "tweets": posts})
    log(f"📝 {len(posts)} posts of {len(counts)} accounts ({sum(len(p['text']) for p in posts):,} characters)")
    log(f"💤 no posts: {', '.join(silent) or '-'}")
    for p in problems:
        log(f"⚠️ {p}")



import base64, gzip
RAW = {}
_run = run_actor
def run_actor(actor, inp, timeout_s=420):
    rows = _run(actor, inp, timeout_s); RAW.setdefault(actor, []).append((inp, rows)); return rows
lists = {}
def one(j):
    for n in (1, 2):
        rows = run_actor(j[0], j[1](X_HANDLE)); hs = [r.get("screen_name") or r.get("userName") or r.get("username") for r in rows]
        bad = [{k: v for k, v in r.items() if k != "description"} for r, h in zip(rows, hs) if not h]
        print("### BAD", j[0], n, len(bad), json.dumps(bad, ensure_ascii=False)[:1800])
        lists[(j[0], n)] = [h for h in hs if h]
with ThreadPoolExecutor(2) as ex: list(ex.map(one, FOLLOWING_SOURCES))
u = {h.lower() for v in lists.values() for h in v}
for k, v in lists.items(): print("### LIST", k, len(v), "unique", len(set(v)), "missing vs union", sorted(u - {h.lower() for h in v}))
main()
a = json.load(open(ACCOUNTS_FILE)); print("### ACCOUNTS", len(a["accounts"]), [x["handle"] for x in a["accounts"]])
g = [r for i, rows in RAW["gentle_cloud~twitter-tweets-scraper"] for r in rows]
ps = [parse_gentle_cloud(r) for r in g]; print("### RAW", len(g), "earliest", min(p["created_at"] for p in ps), "with parent", sum(bool(p["parent"]) for p in ps), "RT", sum(p["is_retweet"] for p in ps), "maxlen", max(len(p["text"]) for p in ps))
print("### CREDIT", (apify("GET", "users/me/limits")["data"].get("current") or {}).get("monthlyUsageUsd"))
until = datetime.now(timezone.utc); since = until - timedelta(hours=24); hs = ["erdemataytv1", "medreyata", "yunuspaksoy", "haskologlu"]
al = [p for p in map(parse_altimis, run_actor(POST_SOURCES[1][0], POST_SOURCES[1][2](hs, since, until))) if p]
gc = {p["id"]: p for p in ps if p["handle"] in hs and p["created_at"] >= since}
ids = {p["id"] for p in al}; print("### ALT", len(al), "gc", len(gc), "common", len(ids & set(gc)), "only alt", [(p["url"], p["is_retweet"], p["text"][:60]) for p in al if p["id"] not in gc], "only gc", [gc[i]["url"] for i in set(gc) - ids])
print("### DIFF", [(p["id"], p["text"][:200], gc[p["id"]]["text"][:200]) for p in al if p["id"] in gc and p["text"] != gc[p["id"]]["text"]][:4])
print("### B64 " + base64.b64encode(gzip.compress(json.dumps({"tweets": json.load(open(TWEETS_FILE)), "accounts": a}, ensure_ascii=False).encode())).decode())
