"""Temporary: prints Apify actor metadata, failure logs and alternatives to the Actions log."""
import json, os, time, requests
from concurrent.futures import ThreadPoolExecutor
B = "https://api.apify.com/v2"; K = {"Authorization": f"Bearer {os.environ['APIFY_API_KEY']}"}
def get(p, **q):
    r = requests.get(f"{B}/{p}", params=q, headers=K, timeout=60)
    return r.json().get("data") if "json" in r.headers.get("content-type", "") else r.text
def meta(a):
    try:
        d = get(f"acts/{a}"); o = [f"### META {a} | {d.get('title')} | deprecated={d.get('isDeprecated')} | {json.dumps(d.get('stats'))}"]
        o.append("PRICING " + json.dumps((d.get("pricingInfos") or [None])[-1])[:1500])
        b = ((d.get("taggedBuilds") or {}).get("latest") or {}).get("buildId")
        bd = get(f"actor-builds/{b}") if b else {}
        s = bd.get("inputSchema") or json.dumps((bd.get("actorDefinition") or {}).get("input") or {})
        s = json.loads(s) if isinstance(s, str) else s
        for k, v in (s.get("properties") or {}).items():
            o.append(f"IN {k} ({v.get('type')}, default={v.get('default')}, max={v.get('maximum') or v.get('maxItems')}, enum={v.get('enum')}): {str(v.get('description'))[:260]}")
        rd = bd.get("readme") or (bd.get("actorDefinition") or {}).get("readme") or ""
        o.append("README " + rd[:3500])
        return "\n".join(o)
    except Exception as e:
        return f"### META {a} ERR {e}"
def lastlog(a):
    r = get(f"acts/{a}/runs", desc=1, limit=1)["items"][0]
    return f"### LASTLOG {a} {r['status']} {r['startedAt']}\n" + str(get(f"actor-runs/{r['id']}/log"))[-2500:]
def run(a, inp):
    r = requests.post(f"{B}/acts/{a}/runs", params={"timeout": 120}, headers=K, json=inp, timeout=60).json()
    if "data" not in r: return f"### RUN {a} {json.dumps(inp)} START-ERR {json.dumps(r)[:400]}"
    d = r["data"]; t = time.time()
    while d["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT") and time.time() - t < 150:
        time.sleep(4); d = get(f"actor-runs/{d['id']}")
    it = requests.get(f"{B}/datasets/{d['defaultDatasetId']}/items", params={"limit": 5}, headers=K, timeout=60).json()
    lg = str(get(f"actor-runs/{d['id']}/log"))
    return f"### RUN {a} {json.dumps(inp)} -> {d['status']} usd={d.get('usageTotalUsd')} charged={d.get('chargedEventCounts')} items={len(it)}\n{json.dumps(it[:1], ensure_ascii=False)[:900]}\nLOG {lg[-1300:]}"
def store(q):
    o = [f"### STORE {q}"]
    for x in get("store", search=q, limit=30, sortBy="popularity")["items"]:
        o.append(f"{x['username']}~{x['name']} | users30={x['stats'].get('totalUsers30Days')} runs30={json.dumps((x['stats'].get('publicActorRunStats30Days')))} | rate={x.get('actorReviewRating')} | {json.dumps(x.get('currentPricingInfo'))[:420]}")
    return "\n".join(o)
from datetime import datetime, timedelta, timezone
H = ["GazeteOksijen", "haskologlu", "yunuspaksoy", "erdemataytv1"]; now = datetime.now(timezone.utc); since = now - timedelta(hours=24)
f = lambda d: d.strftime("%Y-%m-%d_%H:%M:%S_UTC")
q = [f"from:{h} since:{f(since)} until:{f(now)}" for h in H]
def h_of(t):
    u = t.get("author") or t.get("user") or {}
    u = u if isinstance(u, dict) else {}
    return u.get("userName") or u.get("username") or u.get("screen_name") or u.get("handle") or t.get("username") or t.get("handle") or t.get("screen_name") or t.get("author_username") or "?"
def test(a, inp):
    r = requests.post(f"{B}/acts/{a}/runs", params={"timeout": 150, "maxTotalChargeUsd": 0.12}, headers=K, json=inp, timeout=60).json()
    if "data" not in r: return f"### T {a} START-ERR {json.dumps(r)[:500]}"
    d = r["data"]; t = time.time()
    while d["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT") and time.time() - t < 170:
        time.sleep(3); d = get(f"actor-runs/{d['id']}")
    it = requests.get(f"{B}/datasets/{d['defaultDatasetId']}/items", params={"limit": 1000}, headers=K, timeout=60).json()
    c = {}
    for x in it: c[h_of(x)] = c.get(h_of(x), 0) + 1
    ids = sorted({str(x.get("id") or x.get("tweet_id") or x.get("id_str") or x.get("tweetId") or x.get("rest_id")) for x in it})
    lg = str(get(f"actor-runs/{d['id']}/log"))
    out = [f"### T {a} {d['status']} {time.time()-t:.0f}s usd={d.get('usageTotalUsd')} charged={d.get('chargedEventCounts')} n={len(it)} uniq={len(ids)} by={c} msg={d.get('statusMessage')}", "IDS " + " ".join(ids)]
    out.append("KEYS " + json.dumps({k: str(v)[:70] for k, v in (it[0] if it else {}).items()}, ensure_ascii=False)[:3000])
    for x in it:
        if any(k for k in x if "quot" in k.lower() and isinstance(x[k], (dict,)) and x[k]): out.append("QUOTE " + json.dumps(x, ensure_ascii=False)[:3500]); break
    if not it: out.append("LOG " + lg[-1500:])
    return "\n".join(out)
jobs = [
 ("altimis~scweet", {"scrape": "tweets", "search_terms": q, "max_items": 200, "search_sort": "Latest"}),
 ("feedminer~x-tweet-scraper", {"searchTerms": q, "maxItems": 200, "sort": "Latest"}),
 ("theagents~twitter-scraper", {"searchTerms": q, "maxItems": 200, "queryType": "Latest"}),
 ("scrape.badger~twitter-tweets-scraper", {"mode": "Advanced Search", "query": "(" + " OR ".join("from:" + h for h in H) + f") since:{f(since)} until:{f(now)}", "query_type": "Latest", "max_results": 200}),
 ("lance_api~x-tweet-scraper-api", {"searchQueries": q, "sort": "latest", "maxResults": 19}),
 ("gentle_cloud~twitter-tweets-scraper", {"start_urls": [{"url": "https://x.com/" + h} for h in H], "since_date": since.strftime("%Y-%m-%d"), "result_count": "100"}),
]
with ThreadPoolExecutor(6) as ex:
    for r in ex.map(lambda j: test(*j), jobs): print(r, flush=True)
