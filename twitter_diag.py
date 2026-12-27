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
X = "xquik~x-tweet-scraper"; KA = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"; AD = "apidojo~tweet-scraper"
u = get("users/me") or {}; print("PLAN", (u.get("plan") or {}).get("id"), (u.get("plan") or {}).get("monthlyUsageCreditsUsd"), "paying", u.get("isPaying"))
jobs = [lambda a=a: meta(a) for a in (X, KA, AD, "data-slayer~twitter-followings")] + [lambda a=a: lastlog(a) for a in (X, KA)] + [
    lambda: run(X, {"searchTerms": ["from:erdemataytv1"], "maxItems": 3, "sort": "Latest"}),
    lambda: run(X, {"twitterHandles": ["erdemataytv1"], "maxItems": 3, "sort": "Latest"}),
    lambda: store("twitter tweet scraper"), lambda: store("x twitter user timeline tweets")]
with ThreadPoolExecutor(8) as ex:
    for r in ex.map(lambda f: f(), jobs): print(r, flush=True)
