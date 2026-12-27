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

ACCOUNTS_MAX_AGE_DAYS = 30  # one refresh costs about $0.19, three daily fetches of all posts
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

# Per refresh of 35 accounts: api-ninja $0.19, data-slayer $0.09 (often returns some accounts
# without their username). The second one is used when the first fails or is incomplete.
FOLLOWING_SOURCES = [
    ("api-ninja~x-twitter-followers-scraper",
     lambda h: {"urls": [f"https://x.com/{h}/following"], "maxResults": 1000, "scrapeAllResults": False}),
    ("data-slayer~twitter-followings", lambda h: {"userId": h}),
]


def fetch_accounts():
    """The following list as [{handle, name}], and how many followed accounts it lacks."""
    found, errors, total = {}, [], 0
    for actor, build_input in FOLLOWING_SOURCES:
        try:
            rows = run_actor(actor, build_input(X_HANDLE))
        except Exception as e:
            errors.append(str(e))
            log(f"❌ {e}")
            continue
        total = max(total, len({r.get("user_id") for r in rows}))
        for r in rows:
            handle = r.get("screen_name")
            if handle:
                found.setdefault(handle.lower(), {"handle": handle, "name": r.get("name") or handle})
        log(f"👥 {actor}: {len(rows)} rows, {len(found)} accounts with a username so far")
        if len(found) >= total:
            break
    if not found:
        raise RuntimeError("following list could not be fetched: " + " | ".join(errors))
    return sorted(found.values(), key=lambda a: a["handle"].lower()), max(0, total - len(found))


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
        accounts, lacking = fetch_accounts()
    except Exception as e:
        if not saved:
            raise
        log(f"⚠️ {e}; using the list of {saved['fetched_at'][:10]}")
        return saved["accounts"], [f"The following list could not be refreshed; the list of {saved['fetched_at'][:10]} was used."]
    if saved:
        old, new = ({a["handle"] for a in x} for x in (saved["accounts"], accounts))
        log(f"👥 newly followed: {sorted(new - old) or '-'} | no longer followed: {sorted(old - new) or '-'}")
    write_json(ACCOUNTS_FILE, {"followed_by": X_HANDLE, "fetched_at": now.isoformat(), "accounts": accounts})
    return accounts, [f"{lacking} followed accounts are missing from the list."] if lacking else []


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


def resolve_short_links(posts):
    """X leaves the links of long posts out of its metadata; ask t.co where they lead."""
    short = sorted({u for p in posts for u in re.findall(r"https://t\.co/\w+", p["text"])})

    def target(url):
        try:
            return url, requests.head(url, allow_redirects=False, timeout=15).headers.get("location")
        except requests.RequestException:
            return url, None

    with ThreadPoolExecutor(8) as pool:
        targets = {u: t for u, t in pool.map(target, short) if t}
    for p in posts:
        for u in re.findall(r"https://t\.co/\w+", p["text"]):
            if u in targets:
                p["text"] = p["text"].replace(u, targets[u])
                p["links"].append(targets[u])
    if short:
        log(f"🔗 {len(targets)} of {len(short)} short links resolved")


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
    resolve_short_links(posts)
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
os.makedirs(DATA_DIR, exist_ok=True); open(ACCOUNTS_FILE, "w").write('{"followed_by": "SadettinZ_", "fetched_at": "2026-12-27T09:13:06.713548+00:00", "accounts": [{"handle": "AdaletBakanim", "name": "ERLIK"}, {"handle": "ali_hakan_kara", "name": "Hakan Kara"}, {"handle": "AlperCaglar", "name": "Alper Caglar"}, {"handle": "andmcetin", "name": "And Mehmet \\u00c7etin"}, {"handle": "cucesiqen", "name": "Bay E"}, {"handle": "DAcemogluMIT", "name": "Daron Acemoglu"}, {"handle": "daronacemogIu", "name": "Daron Acemoglu"}, {"handle": "DrElectrick", "name": "Dr Tr \\u26a1\\ufe0f"}, {"handle": "erdemataytv1", "name": "Erdem Atay TV"}, {"handle": "GazeteOksijen", "name": "Oksijen"}, {"handle": "GurkanEngin_", "name": "G\\u00fcrkan Engin"}, {"handle": "haskologlu", "name": "ibrahim Haskolo\\u011flu"}, {"handle": "iyf3466", "name": "\\u0130stanbul Yozgatl\\u0131lar Federasyonu"}, {"handle": "jahreindota", "name": "Jahrein"}, {"handle": "jeandpardaillan", "name": "Emrah Safa G\\u00fcrkan"}, {"handle": "KantanNewsX", "name": "kantan.news"}, {"handle": "karargahabertr", "name": "Kararg\\u00e2h"}, {"handle": "KocMezunlari", "name": "Ko\\u00e7 \\u00dcniversitesi Mezunlar Derne\\u011fi"}, {"handle": "kocuniversity", "name": "Ko\\u00e7 \\u00dcniversitesi"}, {"handle": "mahfiegilmez", "name": "Mahfi E\\u011filmez"}, {"handle": "medreyata", "name": "Erdem Atay"}, {"handle": "mesutcevik", "name": "Mesut \\u00c7evik"}, {"handle": "msikkofield", "name": "Cemre Demirel"}, {"handle": "muratagirel", "name": "Murat A\\u011eIREL"}, {"handle": "nihadagenc", "name": "Nihat Gen\\u00e7"}, {"handle": "OdeonHareketi", "name": "Ko\\u00e7 \\u00dcniversitesi Odeon Hareketi"}, {"handle": "OguzhanUgur", "name": "O\\u011fuzhan U\\u011fur"}, {"handle": "purplebixi", "name": "Bahad\\u0131r Telci"}, {"handle": "SelvaDemiralp", "name": "Selva Demiralp"}, {"handle": "TaKendisiyimBen", "name": "Fo\\u015fix Erlik"}, {"handle": "TamgaTurk", "name": "TamgaT\\u00fcrk"}, {"handle": "timursoykan111", "name": "Timur Soykan"}, {"handle": "veryansintvcom", "name": "Veryans\\u0131ntv.com"}, {"handle": "yungdadas", "name": "Bahad\\u0131r Erzur\\u00fbm\\u00ee"}, {"handle": "yunuspaksoy", "name": "Yunus Paksoy"}]}')
main()
print("### B64 " + base64.b64encode(gzip.compress(open(TWEETS_FILE, "rb").read())).decode())
