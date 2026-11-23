import json, sys, time, urllib.request, urllib.parse

T = sys.argv[1]
B = "http://127.0.0.1:8790"
fails = []


def api(p, **kw):
    return json.loads(urllib.request.urlopen(
        f"{B}{p}?{urllib.parse.urlencode({**kw, 'k': T})}", timeout=90).read())


def head(url):
    req = urllib.request.Request(url, method="GET")
    try:
        r = urllib.request.urlopen(req, timeout=40)
        return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)


def ck(n, c, d=""):
    print(f"{'PASS' if c else 'FAIL'}  {n} {d}")
    if not c:
        fails.append(n)


# core search still works
for s, key, rev in [("score", "score", True), ("date", "created_at", True), ("fav", "favs", True)]:
    d = api("/api/search", q="1girl", sort=s, n=30)
    v = [p[k] if False else p[key] for p in d["posts"]]
    ck(f"sort {s}", v == sorted(v, reverse=rev))
d = api("/api/search", q="order:new", n=5)
ck("order:new", [p["id"] for p in d["posts"]] == sorted([p["id"] for p in d["posts"]], reverse=True))

# cache stats endpoint
st = api("/api/cache")
ck("cache stats", "files" in st and "cap" in st, f"{st['files']} files, cap {st['cap']//(1024**3)}GB")

# cached asset serves with the marker
post = api("/api/post", id=12256568)
u = post["thumb"]
code, hdrs = head(f"{B}/img?u={urllib.parse.quote(u, safe='')}&id=12256568&c=thumb&k={T}")
ck("cached thumb has X-Danbo-Cache", hdrs.get("X-Danbo-Cache") == "hit", f"HTTP {code}")

# a dead CDN url for a preserved favourite must still return bytes
dead = "https://cdn.donmai.us/original/ff/ee/ffeeddccbbaa99887766554433221100.jpg"
code, hdrs = head(f"{B}/img?u={urllib.parse.quote(dead, safe='')}&id=12256568&c=sample&k={T}")
ck("deleted favourite falls back to local", code == 200 and hdrs.get("X-Danbo-Cache") == "hit",
   f"HTTP {code}")

# a dead CDN url for a NON-preserved post must not fabricate content
code2, _ = head(f"{B}/img?u={urllib.parse.quote(dead, safe='')}&id=999999999&c=sample&k={T}")
ck("unknown post does not fabricate media", code2 in (400, 404, 410, 502), f"HTTP {code2}")

# history
h = api("/api/history", limit=5)
ck("history endpoint", "posts" in h, f"{len(h.get('posts', []))} entries")

# favourites still work
pid = api("/api/search", q="1girl", n=1)["posts"][0]["id"]
ck("fav toggle on", api("/api/fav", id=pid, on=1).get("fav") is True)
ck("fav toggle off", api("/api/fav", id=pid, on=0).get("fav") is False)

# eviction is a no-op under the cap
ev = api("/api/cache/evict", dry="1")
ck("evict dry-run under cap", ev.get("removed") == 0, f"total {ev.get('total_before')} <= {ev.get('cap')}")

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
