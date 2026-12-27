"""Temporary: source tests for the Twitter repo."""
import base64, gzip, json, os, re, time, requests
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
B = "https://api.apify.com/v2"; K = {"Authorization": f"Bearer {os.environ['APIFY_API_KEY']}"}
def get(p, **q): return requests.get(f"{B}/{p}", params=q, headers=K, timeout=60).json().get("data")
now = datetime.now(timezone.utc); H = ["sjw_erlik", "AdaletBakanim", "cucesiqen"]
def go(a, inp, cap=0.12):
    d = requests.post(f"{B}/acts/{a}/runs", params={"timeout": 100, "maxTotalChargeUsd": cap}, headers=K, json=inp, timeout=60).json()
    if "data" not in d: return {"actor": a, "input": inp, "error": d}
    d = d["data"]; t = time.time()
    while d["status"] not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT") and time.time() - t < 110:
        time.sleep(3); d = get(f"actor-runs/{d['id']}")
    rows = requests.get(f"{B}/datasets/{d['defaultDatasetId']}/items", params={"limit": 2000}, headers=K, timeout=60).json()
    log = requests.get(f"{B}/actor-runs/{d['id']}/log", headers=K, timeout=60).text[-1500:]
    return {"actor": a, "input": inp, "status": d["status"], "s": round(time.time() - t), "msg": d.get("statusMessage"), "charged": d.get("chargedEventCounts"), "n": len(rows), "rows": rows, "log": log if not rows else ""}
def meta(a):
    d = get(f"acts/{a}") or {}; b = ((d.get("taggedBuilds") or {}).get("latest") or {}).get("buildId"); bd = get(f"actor-builds/{b}") if b else {}
    s = bd.get("inputSchema"); s = json.loads(s) if isinstance(s, str) else s or (bd.get("actorDefinition") or {}).get("input") or {}
    return {"meta": a, "stats": (d.get("stats") or {}).get("publicActorRunStats30Days"), "pricing": (d.get("pricingInfos") or [None])[-1], "in": {k: str(v.get("description"))[:200] for k, v in (s.get("properties") or {}).items()}, "readme": (bd.get("readme") or "")[:9000]}
def out(jobs, n=4):
    with ThreadPoolExecutor(n) as ex: res = list(ex.map(lambda f: f(), jobs))
    print("### B64 " + base64.b64encode(gzip.compress(json.dumps(res, ensure_ascii=False).encode())).decode())
f = lambda d: f"{d:%Y-%m-%d_%H:%M:%S}_UTC"; S = "simoit~x-twitter-search-tweets-scrapper"; D = lambda n: now - timedelta(days=n)
b = {"inputTargetType": "search", "sort": "latest", "includeReplies": True, "includeRetweets": True, "maxItems": 1000}
W = "(from:sjw_erlik OR from:AdaletBakanim OR from:cucesiqen)"
days = [f"{W} since:{f(D(n + 1))} until:{f(D(n))}" for n in range(6)]
out([
 lambda: go(S, {**b, "rawQuery": f"{W} since:{f(D(7))} until:{f(now)}"}),
 lambda: go(S, {**b, "searchTerms": "\n".join(days)}),
 lambda: go(S, {**b, "searchTerms": "\n".join(d.replace(" since:", " include:nativeretweets since:") for d in days)}),
 lambda: go("altimis~scweet", {"scrape": "tweets", "search_terms": days, "max_items": 300, "search_sort": "Latest"}),
], n=2)
