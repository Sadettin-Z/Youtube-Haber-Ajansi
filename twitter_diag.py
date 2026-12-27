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
X = "xquik~x-tweet-scraper"
def xq(inp):
    d = requests.post(f"{B}/acts/{X}/runs", params={"timeout": 120}, headers=K, json=inp, timeout=60).json()["data"]
    while d["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
        time.sleep(3); d = get(f"actor-runs/{d['id']}")
    ks = get(f"key-value-stores/{d['defaultKeyValueStoreId']}/keys")["items"]
    o = f"### XQ {json.dumps(inp)} {d['status']} msg={d.get('statusMessage')} opts={d.get('options')} keys={[k['key'] for k in ks]}"
    for k in ks:
        if k["key"] != "INPUT": o += f"\nKV {k['key']} " + requests.get(f"{B}/key-value-stores/{d['defaultKeyValueStoreId']}/records/{k['key']}", headers=K, timeout=60).text[:1500]
    raw = requests.get(f"{B}/datasets/{d['defaultDatasetId']}/items", headers=K, timeout=60).json()
    return o + f"\nRAWITEMS {len(raw)} {json.dumps(raw[:1], ensure_ascii=False)[:700]}"
lim = get("users/me/limits") or {}; print("USED", (lim.get("current") or {}).get("monthlyUsageUsd"), "OF", (lim.get("limits") or {}).get("maxMonthlyUsageUsd"))
C = ["scrape.badger~twitter-tweets-scraper", "feedminer~x-tweet-scraper", "altimis~scweet", "clearcaption~x-tweet-scraper-complete", "apisamurai~x-twitter-scraper", "lance_api~x-tweet-scraper-api", "theagents~twitter-scraper", "winterlock~x-tweet-scraper", "apitai~x-tweets-scraper", "gentle_cloud~twitter-tweets-scraper"]
jobs = [lambda a=a: meta(a) for a in C] + [lambda: xq({"twitterHandles": ["erdemataytv1", "haskologlu"], "maxItems": 5}), lambda: xq({"searchTerms": ["from:haskologlu"], "maxItems": 5, "mode": "search"})]
with ThreadPoolExecutor(8) as ex:
    for r in ex.map(lambda f: f(), jobs): print(r, flush=True)
