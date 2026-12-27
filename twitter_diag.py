"""Fetch the recent posts of every X account that X_HANDLE follows.

Writes data/accounts.json (the following list) and data/tweets.json (the posts, the raw
material of the report). No AI and no Discord: the report is written from data/tweets.json.

The accounts in priority_accounts.txt are fetched in full: also their replies to others, quotes
and retweets, with the post each one answers or quotes, and without gaps between two runs.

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
STATE_FILE = os.path.join(DATA_DIR, "priority_state.json")  # what was already fetched of the priority accounts
PRIORITY_FILE = "/tmp/twdata/prio.txt"
PRIORITY_MAX_DAYS = 30    # how far back a gap since the last run is filled
OVERLAP = timedelta(hours=48)  # read again on every run: X's search now and then leaves posts out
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


def start_actor(actor, actor_input, timeout_s=420):
    """Run an actor: (rows, its status message). Raises when the run fails."""
    run = apify("POST", f"acts/{actor}/runs", params={"timeout": timeout_s}, json=actor_input)["data"]
    deadline = time.time() + timeout_s + 60
    while run["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
        if time.time() > deadline:
            raise RuntimeError(f"{actor}: run {run['id']} did not finish")
        time.sleep(4)
        run = apify("GET", f"actor-runs/{run['id']}")["data"]
    message = run.get("statusMessage") or ""
    if run["status"] != "SUCCEEDED":
        raise RuntimeError(f"{actor}: {run['status']} {message}")
    return apify("GET", f"datasets/{run['defaultDatasetId']}/items", params={"clean": "true"}), message


def run_actor(actor, actor_input):
    """The rows of an actor run. An actor that refuses the free plan still ends as SUCCEEDED with
    0 rows and says so only in its status message, so an empty result is never accepted silently."""
    rows, message = start_actor(actor, actor_input)
    if not rows:
        raise RuntimeError(f"{actor}: 0 rows. {message}")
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


def _post(post_id, user_handle, user_name, raw_text, entities, created, stats,
          reply_to_id=None, reply_to_handle=None, quote_id=None, is_quote=False):
    text, links = _clean_text(raw_text, entities)
    media = [m.get("type") for m in (entities or {}).get("media") or []]
    # Instead of the id of a deleted or hidden post there can be a word such as "unavailable".
    reply_to_id, quote_id = (i if str(i).isdigit() else None for i in (reply_to_id, quote_id))
    return {"id": post_id, "handle": user_handle, "name": user_name, "text": text,
            "url": f"https://x.com/{user_handle}/status/{post_id}",
            "created_at": (datetime.fromisoformat(created) if created[:4].isdigit()
                           else parsedate_to_datetime(created)).astimezone(timezone.utc),
            **{k: int(v or 0) for k, v in stats.items()},
            "reply_to_id": reply_to_id, "reply_to_handle": reply_to_handle, "quote_id": quote_id,
            "is_quote": bool(is_quote or quote_id), "is_retweet": text.startswith("RT @"),
            "links": links, "media": sorted({m for m in media if m})}


def _to_others(post):
    return bool(post["reply_to_handle"]) and post["reply_to_handle"].lower() != post["handle"].lower()


def parse_gentle_cloud(r):
    if r["id_str"] == "-1":
        return None  # the "simulation data" it sends when the accounts have no posts in the window
    core, root = r["user"]["core"], r.get("conversation_id_str")
    # It leaves out replies to others, so a conversation that began earlier is the account's own thread.
    thread = root and root != r["id_str"]
    return _post(r["id_str"], core["screen_name"], core["name"], r["full_text"], r.get("entities"), r["created_at"],
                 {"likes": r.get("favorite_count"), "retweets": r.get("retweet_count"),
                  "replies": r.get("reply_count"), "views": r.get("views_count")},
                 reply_to_id=root if thread else None, reply_to_handle=core["screen_name"] if thread else None,
                 is_quote=r.get("is_quote_status"))


def parse_altimis(r):
    t = r.get("tweet") or {}
    get = lambda key: r.get(key) or t.get(key)
    return _post(r["id"].removeprefix("tweet-"), r["handle"], r["user"]["name"], r["text"],
                 {"urls": (t.get("entities") or {}).get("urls"), "media": t.get("media")}, r["created_at"],
                 {"likes": r.get("favorite_count"), "retweets": r.get("retweet_count"),
                  "replies": r.get("reply_count"), "views": r.get("view_count")},
                 reply_to_id=get("in_reply_to_status_id"), reply_to_handle=get("in_reply_to_screen_name"),
                 quote_id=get("quoted_status_id"), is_quote=r.get("is_quote"))


def parse_simoit(r):
    """Its numeric id fields are rounded; only the *_str ones are right."""
    media = r.get("media") or {}
    kinds = [kind for key, kind in (("photos", "photo"), ("videos", "video"), ("animated", "gif")) if media.get(key)]
    quoted = r.get("quotedTweet")
    post = _post(r["id_str"], r["user"]["username"], r["user"]["displayname"], r["rawContent"],
                 {"urls": [{"url": u.get("tcourl"), "expanded_url": u.get("url")} for u in r.get("links") or []],
                  "media": [{"type": k} for k in kinds]}, r["date"],
                 {"likes": r.get("likeCount"), "retweets": r.get("retweetCount"),
                  "replies": r.get("replyCount"), "views": r.get("viewCount")},
                 reply_to_id=r.get("inReplyToTweetIdStr"), reply_to_handle=(r.get("inReplyToUser") or {}).get("username"),
                 quote_id=quoted["id_str"] if quoted else None)
    post["quoted"] = parse_simoit(quoted) if quoted else None
    return post


def parse_badger(r):
    if not r.get("username"):
        return None  # the status row of an empty search
    return _post(r["id"], r["username"], r["user_name"], r["full_text"],
                 {"urls": r.get("urls"), "media": r.get("media")}, r["created_at"],
                 {"likes": r.get("favorite_count"), "retweets": r.get("retweet_count"),
                  "replies": r.get("reply_count"), "views": r.get("view_count")},
                 reply_to_id=r.get("in_reply_to_status_id"), reply_to_handle=r.get("in_reply_to_screen_name"),
                 quote_id=r.get("quoted_status_id"), is_quote=r.get("is_quote_status"))


def parse_panix(r):
    # For a retweet it returns the original post; entryId is the id that was asked for.
    return {"id": r.get("entryId") or r["tweetId"], "handle": r["author"]["username"], "text": html.unescape(r["text"]).strip(),
            "url": r["url"], "links": [], "media": r.get("mediaTypes") or []}


def altimis_input(handles, since, until):
    return {"scrape": "tweets", "search_sort": "Latest", "max_items": MAX_POSTS_PER_RUN,
            "search_terms": [f"from:{h} {time_window(since, until)}" for h in handles]}


def time_window(since, until):
    return f"since:{since:%Y-%m-%d_%H:%M:%S}_UTC until:{until:%Y-%m-%d_%H:%M:%S}_UTC"


# Tried in this order for each group of accounts; the next one is used only when one fails.
#   gentle_cloud: $0.40 per 1,000 posts on the free Apify plan. since_date is inclusive, whole days.
#   altimis: free-plan trial of 1,000 posts in total.
POST_SOURCES = [
    ("gentle_cloud~twitter-tweets-scraper", parse_gentle_cloud, lambda handles, since, until: {
        "start_urls": [{"url": f"https://x.com/{h}"} for h in handles],
        "since_date": f"{since:%Y-%m-%d}", "result_count": str(MAX_POSTS_PER_RUN)}),
    ("altimis~scweet", parse_altimis, altimis_input),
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
        log(f"🐦 {actor} [{', '.join(handles)}]: {len(posts)} posts")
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
        while p["reply_to_id"] in by_id and p["id"] not in seen:
            seen.add(p["id"])
            p = by_id[p["reply_to_id"]]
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
        parent = head.pop("reply_to_id")
        del head["reply_to_handle"], head["quote_id"]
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
                attached = re.search(r"/status/\d+/(photo|video)/\d", targets[u])
                p["text"] = p["text"].replace(u, "" if attached else targets[u]).strip()
                if not attached:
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
              if p["handle"].lower() in wanted and since <= p["created_at"] <= until
              and not p["is_retweet"] and not _to_others(p)}
    posts = [p for p in merge_threads(list(unique.values())) if p["text"]]
    resolve_short_links(posts)
    posts.sort(key=lambda p: (p["handle"].lower(), p["created_at"]))
    return posts, problems


# ---------------------------------------------------------------------------
# Priority accounts
# ---------------------------------------------------------------------------

PANIX = "panix~x-tweets-scraper"  # single posts by id, $0.25 per 1,000


def daily_searches(handles, since, until, extra=""):
    """One search per day: X leaves posts out of long result lists."""
    who, searches = " OR ".join(f"from:{h}" for h in handles), []
    while until > since:
        start = until - timedelta(days=1)
        if start - since < timedelta(hours=1):
            start = since  # no extra search for the last minutes
        searches.append(f"({who}) {extra}{time_window(start, until)}")
        until = start
    return searches


def search_simoit(handles, since, until):
    """$0.30 per 1,000 rows, 50 runs a month on the free plan, where it is also refused at busy times."""
    searches = daily_searches(handles, since, until) + daily_searches(handles, since, until, "include:nativeretweets ")
    actor_input = {"inputTargetType": "search", "searchTerms": "\n".join(searches), "sort": "latest",
                   "includeReplies": True, "includeRetweets": True, "maxItems": MAX_POSTS_PER_RUN}
    for wait in (20, 40, 0):
        rows, message = start_actor("simoit~x-twitter-search-tweets-scrapper", actor_input)
        if rows or "429" not in message:
            break
        log(f"⭐ simoit is busy{f', trying again in {wait} s' if wait else ''}")
        time.sleep(wait)
    return rows, message, message.startswith("Done"), parse_simoit


def search_altimis(handles, since, until):
    """Free-plan trial of 1,000 posts in total."""
    rows, message = start_actor("altimis~scweet", {
        "scrape": "tweets", "search_sort": "Latest", "max_items": MAX_POSTS_PER_RUN,
        "search_terms": daily_searches(handles, since, until, "include:nativeretweets ")})
    return rows, message, message.startswith(("Done", "No tweets found")), parse_altimis


def search_badger(handles, since, until):
    """$0.15 per 1,000. Often stops half-way or wrongly finds nothing, so it never confirms anything."""
    who = " OR ".join(f"from:{h}" for h in handles)
    rows, message = start_actor("scrape.badger~twitter-tweets-scraper", {
        "mode": "Advanced Search", "query": f"({who}) {time_window(since, until)}",
        "query_type": "Latest", "max_results": MAX_POSTS_PER_RUN})
    return rows, message, False, parse_badger


def profile_pages(handles, since, until):
    """An account's own posts and threads, not its replies to others and no retweets."""
    actor, parse, build_input = POST_SOURCES[0]
    rows, message = start_actor(actor, build_input(handles, since, until))
    return rows, message, bool(rows), parse


def search_priority(handles, since, until):
    """Every post, reply, quote and retweet: ({id: post}, handles that are certainly complete).

    X's search now and then leaves posts out without saying so, therefore the result is compared
    with the profile pages. Whoever has a post there that the search lacks is searched again with
    the backup sources, and so is everybody when the search or the profile pages gave nothing."""
    wanted = {h.lower() for h in handles}

    def attempt(source, who=handles):
        try:
            rows, message, ok, parse = source(who, since, until)
            posts = {p["id"]: p for p in map(parse, rows)
                     if p and p["handle"].lower() in wanted and since <= p["created_at"] <= until}
        except Exception as e:
            log(f"⚠️ {source.__name__}: {type(e).__name__}: {' '.join(str(e).split())[:200]}")
            return {}, False
        log(f"⭐ {source.__name__}: {len(posts)} posts. {' '.join(message.split())[:120]}")
        return posts, ok and len(rows) < MAX_POSTS_PER_RUN

    with ThreadPoolExecutor(2) as pool:
        profile_job, search_job = pool.submit(attempt, profile_pages), pool.submit(attempt, search_simoit)
        (profile, profile_ok), (searched, search_ok) = profile_job.result(), search_job.result()

    def lacking(handle, posts):
        return [i for i, p in profile.items() if p["handle"].lower() == handle.lower() and i not in posts]

    confirmed = {h for h in handles if profile_ok and search_ok and searched and not lacking(h, searched)}
    unsure = [h for h in handles if h not in confirmed]
    posts = {**profile, **searched}
    if unsure:
        log(f"⭐ checking again with the backup sources: {', '.join(unsure)}")
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(attempt, source, unsure) for source in (search_altimis, search_badger)]
            (altimis, altimis_ok), (badger, _) = (job.result() for job in jobs)
        # The later ones tell more about a post: which one it answers or quotes.
        posts = {**profile, **badger, **altimis, **searched}
        searched = {**badger, **altimis, **searched}
        confirmed.update(h for h in unsure if altimis_ok and not lacking(h, searched))
    return posts, confirmed


def look_up(ids):
    """{id: post} of single posts. Deleted and hidden posts are left out."""
    if not ids:
        return {}
    try:
        rows, _ = start_actor(PANIX, {"tweetUrls": sorted(ids)})
        found = {p["id"]: p for p in (parse_panix(r) for r in rows if r.get("type") == "tweet")}
    except Exception as e:
        log(f"⚠️ {PANIX}: {type(e).__name__}: {' '.join(str(e).split())[:200]}")
        return None
    log(f"⭐ {len(found)} of {len(ids)} answered, quoted or retweeted posts found, the rest is deleted or hidden")
    return found


def fetch_priority(handles, window_since, until):
    """[{handle, since, complete, posts}] for the priority accounts, and the problems."""
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    # Continue where the last run ended, so that nothing is lost between two reports.
    since, read_from = {}, {}
    for h in handles:
        last = state.get(h.lower())
        done = datetime.fromisoformat(last["until"]) if last else window_since
        since[h] = max(min(window_since, done), until - timedelta(days=PRIORITY_MAX_DAYS))
        read_from[h] = min(window_since, done - OVERLAP) if last else window_since
        read_from[h] = max(read_from[h], until - timedelta(days=PRIORITY_MAX_DAYS))
    found, confirmed = search_priority(handles, min(read_from.values()), until)
    chosen = {}
    for h in handles:
        seen = set((state.get(h.lower()) or {}).get("seen", []))
        mine = [p for p in found.values() if p["handle"].lower() == h.lower()]
        # From the overlap only what the last run did not have.
        chosen[h] = [p for p in mine if p["created_at"] >= since[h]
                     or (p["created_at"] >= read_from[h] and h.lower() in state and p["id"] not in seen)]
        recent = {p["id"] for p in mine if p["created_at"] >= until - OVERLAP - timedelta(days=1)}
        state[h.lower()] = {"until": (until if h in confirmed else since[h]).isoformat(),
                            "seen": sorted(recent | (seen if h not in confirmed else set()))}
    own = {p["id"]: p for posts in chosen.values() for p in posts}
    context = look_up({p["reply_to_id"] for p in own.values() if p["reply_to_id"] and p["reply_to_id"] not in found}
                      | {p["quote_id"] for p in own.values()
                         if p["quote_id"] and p["quote_id"] not in found and not p.get("quoted")}
                      | {i for i, p in own.items() if p["is_retweet"]})
    problems = [] if context is not None else ["The posts that the priority accounts answer could not be fetched."]
    for i, p in own.items():
        if p["is_retweet"] and i in (context or {}):  # X cuts the text of a retweet at 140 characters
            p["text"] = f"RT @{context[i]['handle']}: {context[i]['text']}"
    context = {**(context or {}), **{p["quoted"]["id"]: p["quoted"] for p in own.values() if p.get("quoted")}, **found}
    resolve_short_links(list(own.values()) + [context[i] for p in own.values()
                                              for i in (p["reply_to_id"], p["quote_id"]) if i in context and i not in own])

    def about(post_id, handle=None):
        if post_id in context:
            return {k: context[post_id][k] for k in ("handle", "text", "url", "media")}
        return {"handle": handle, "text": None, "url": f"https://x.com/{handle or 'i'}/status/{post_id}", "media": []}

    accounts = []
    for h in handles:
        out = []
        for p in sorted(chosen[h], key=lambda p: p["created_at"]):
            p = dict(p)
            reply_id, reply_handle, quote_id = p.pop("reply_to_id"), p.pop("reply_to_handle"), p.pop("quote_id")
            is_quote, is_retweet = p.pop("is_quote"), p.pop("is_retweet")
            p["kind"] = "retweet" if is_retweet else "reply" if reply_id else "quote" if is_quote else "post"
            p["reply_to"] = about(reply_id, reply_handle) if reply_id else None
            p["quoted"] = about(quote_id) if quote_id else None
            out.append(p)
        accounts.append({"handle": h, "since": since[h], "complete": h in confirmed, "posts": out})
        log(f"⭐ {h}: {len(out)} since {since[h].astimezone(ISTANBUL_TZ):%d.%m %H:%M} "
            f"{dict(Counter(p['kind'] for p in out)) or ''}")
        if h not in confirmed:  # the next run reads this period again
            problems.append(f"Some posts or replies of the priority account {h} may be missing.")
    write_json(STATE_FILE, state)
    return accounts, problems


def read_priority_handles():
    if not os.path.exists(PRIORITY_FILE):
        return []
    with open(PRIORITY_FILE, encoding="utf-8") as f:
        lines = (line.split("#", 1)[0].strip().lstrip("@") for line in f)
        return list(dict.fromkeys(line for line in lines if line))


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
    priority = read_priority_handles()
    if ACCOUNT_FILTER:
        accounts = [a for a in accounts if a["handle"].lower() in ACCOUNT_FILTER]
        priority = [h for h in priority if h.lower() in ACCOUNT_FILTER]
        if not accounts and not priority:
            sys.exit(f"None of these accounts is followed or a priority account: {', '.join(sorted(ACCOUNT_FILTER))}")
    names = {h.lower() for h in priority}
    accounts = [a for a in accounts if a["handle"].lower() not in names]
    priority_posts, priority_problems = fetch_priority(priority, since, until) if priority else ([], [])
    posts, post_problems = fetch_posts(accounts, since, until) if accounts else ([], [])
    problems += priority_problems + post_problems
    if not posts and not any(a["posts"] for a in priority_posts) and not ACCOUNT_FILTER:
        # Keep the previous tweets.json and turn the run red instead of saving an empty result.
        sys.exit("No posts fetched. " + " || ".join(problems))
    counts = Counter(p["handle"].lower() for p in posts)
    silent = [a["handle"] for a in accounts if not counts[a["handle"].lower()]]
    write_json(TWEETS_FILE, {
        "date": f"{until.astimezone(ISTANBUL_TZ):%d.%m.%Y}", "since": since, "until": until,
        "problems": problems, "priority": priority_posts,
        "accounts": len(accounts), "accounts_without_posts": silent, "tweets": posts})
    log(f"📝 {len(posts)} posts of {len(counts)} other accounts ({sum(len(p['text']) for p in posts):,} characters)")
    log(f"💤 no posts: {', '.join(silent) or '-'}")
    for p in problems:
        log(f"⚠️ {p}")



import base64, gzip
os.makedirs(DATA_DIR, exist_ok=True); open(ACCOUNTS_FILE, "w").write('{\n "followed_by": "SadettinZ_",\n "fetched_at": "2026-12-27T09:13:06.713548+00:00",\n "accounts": [\n  {\n   "handle": "AdaletBakanim",\n   "name": "ERLIK"\n  },\n  {\n   "handle": "ali_hakan_kara",\n   "name": "Hakan Kara"\n  },\n  {\n   "handle": "AlperCaglar",\n   "name": "Alper Caglar"\n  },\n  {\n   "handle": "andmcetin",\n   "name": "And Mehmet Çetin"\n  },\n  {\n   "handle": "cucesiqen",\n   "name": "Bay E"\n  },\n  {\n   "handle": "DAcemogluMIT",\n   "name": "Daron Acemoglu"\n  },\n  {\n   "handle": "daronacemogIu",\n   "name": "Daron Acemoglu"\n  },\n  {\n   "handle": "DrElectrick",\n   "name": "Dr Tr ⚡️"\n  },\n  {\n   "handle": "erdemataytv1",\n   "name": "Erdem Atay TV"\n  },\n  {\n   "handle": "GazeteOksijen",\n   "name": "Oksijen"\n  },\n  {\n   "handle": "GurkanEngin_",\n   "name": "Gürkan Engin"\n  },\n  {\n   "handle": "haskologlu",\n   "name": "ibrahim Haskoloğlu"\n  },\n  {\n   "handle": "iyf3466",\n   "name": "İstanbul Yozgatlılar Federasyonu"\n  },\n  {\n   "handle": "jahreindota",\n   "name": "Jahrein"\n  },\n  {\n   "handle": "jeandpardaillan",\n   "name": "Emrah Safa Gürkan"\n  },\n  {\n   "handle": "KantanNewsX",\n   "name": "kantan.news"\n  },\n  {\n   "handle": "karargahabertr",\n   "name": "Karargâh"\n  },\n  {\n   "handle": "KocMezunlari",\n   "name": "Koç Üniversitesi Mezunlar Derneği"\n  },\n  {\n   "handle": "kocuniversity",\n   "name": "Koç Üniversitesi"\n  },\n  {\n   "handle": "mahfiegilmez",\n   "name": "Mahfi Eğilmez"\n  },\n  {\n   "handle": "medreyata",\n   "name": "Erdem Atay"\n  },\n  {\n   "handle": "mesutcevik",\n   "name": "Mesut Çevik"\n  },\n  {\n   "handle": "msikkofield",\n   "name": "Cemre Demirel"\n  },\n  {\n   "handle": "muratagirel",\n   "name": "Murat AĞIREL"\n  },\n  {\n   "handle": "nihadagenc",\n   "name": "Nihat Genç"\n  },\n  {\n   "handle": "OdeonHareketi",\n   "name": "Koç Üniversitesi Odeon Hareketi"\n  },\n  {\n   "handle": "OguzhanUgur",\n   "name": "Oğuzhan Uğur"\n  },\n  {\n   "handle": "purplebixi",\n   "name": "Bahadır Telci"\n  },\n  {\n   "handle": "SelvaDemiralp",\n   "name": "Selva Demiralp"\n  },\n  {\n   "handle": "TaKendisiyimBen",\n   "name": "Foşix Erlik"\n  },\n  {\n   "handle": "TamgaTurk",\n   "name": "TamgaTürk"\n  },\n  {\n   "handle": "timursoykan111",\n   "name": "Timur Soykan"\n  },\n  {\n   "handle": "veryansintvcom",\n   "name": "Veryansıntv.com"\n  },\n  {\n   "handle": "yungdadas",\n   "name": "Bahadır Erzurûmî"\n  },\n  {\n   "handle": "yunuspaksoy",\n   "name": "Yunus Paksoy"\n  }\n ]\n}\n'); open(PRIORITY_FILE, "w").write("sjw_erlik\nAdaletBakanim\ncucesiqen\n")
json.dump({h: {"until": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(), "seen": []} for h in ("sjw_erlik", "adaletbakanim", "cucesiqen")}, open(STATE_FILE, "w"))
ACCOUNT_FILTER = {x for x in "".split(",") if x}
main()
print("### B64 " + base64.b64encode(gzip.compress(json.dumps({"t": open(TWEETS_FILE).read(), "s": open(STATE_FILE).read()}).encode())).decode())
