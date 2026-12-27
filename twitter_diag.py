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
h = "TaKendisiyimBen"
def pub():
    r = requests.get(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{h}", headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    return {"actor": "syndication", "status": r.status_code, "text": r.text[:200000]}
out([lambda: go("gentle_cloud~twitter-tweets-scraper", {"start_urls": [{"url": f"https://x.com/{h}"}], "since_date": "2026-01-01", "result_count": "20"}),
     lambda: go("altimis~scweet", {"scrape": "tweets", "search_sort": "Latest", "max_items": 20, "search_terms": [f"from:{h}"]}),
     lambda: go("altimis~scweet", {"scrape": "tweets", "search_sort": "Latest", "max_items": 10, "search_terms": [f"@{h}"]}),
     lambda: go("panix~x-tweets-scraper", {"tweetUrls": [f"https://x.com/{h}"]}),
     pub], 5)
