"""Temporary: cost per Apify run."""
import os, requests
B = "https://api.apify.com/v2"; K = {"Authorization": f"Bearer {os.environ['APIFY_API_KEY']}"}
def get(p, **q): return requests.get(f"{B}/{p}", params=q, headers=K, timeout=60).json()["data"]
names = {}; tot = {}
for r in get("actor-runs", desc=1, limit=75)["items"]:
    a = r["actId"]
    if a not in names: d = get(f"acts/{a}"); names[a] = f"{d['username']}~{d['name']}"
    f = get(f"actor-runs/{r['id']}"); c = f.get("usageTotalUsd") or 0
    print("RUN", r["startedAt"][:16], names[a], r["status"], round(c, 4), f.get("chargedEventCounts"))
    tot.setdefault(names[a], []).append(c)
for k, v in tot.items(): print("### SUM", k, len(v), "runs", round(sum(v), 3), "max", round(max(v), 3))
print("### CREDIT", get("users/me/limits"))
