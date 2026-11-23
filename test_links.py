import json, sys, urllib.request, urllib.parse

T = sys.argv[1]
B = "http://127.0.0.1:8790"


def api(p, **kw):
    return json.loads(urllib.request.urlopen(
        f"{B}{p}?{urllib.parse.urlencode({**kw, 'k': T})}", timeout=60).read())


fails = []


def ck(n, c, d=""):
    print(f"{'PASS' if c else 'FAIL'}  {n} {d}")
    if not c:
        fails.append(n)


BAD = {"bad_id", "bad_link", "bad_source"}

rows = []
for q in ["1girl", "solo", "rating:g", "rating:s", "order:new", "order:old"]:
    rows += api("/api/search", q=q, n=100)["posts"]

seen = {}
for p in rows:
    seen.setdefault(p["id"], p)
print(f"sampled {len(seen)} unique posts")

linked_bad = [p for p in seen.values()
              if p.get("source_safe") and BAD.intersection(p.get("tags", []))]
ck("no bad_* post has a clickable source", not linked_bad, f"{len(linked_bad)} offenders")

nowrong = [p for p in seen.values()
           if p["page"] != "https://danbooru.donmai.us/posts/%d" % p["id"]]
ck("all page links use danbooru.donmai.us", not nowrong, f"{len(nowrong)} wrong")

unsafe_no_host = [p for p in seen.values() if p.get("source_safe") and not p.get("source_host")]
ck("no safe source without a host", not unsafe_no_host)

safe = sum(1 for p in seen.values() if p.get("source_safe"))
hosted = sum(1 for p in seen.values() if p.get("source_host"))
print(f"  {safe} clickable / {hosted} with a host / {len(seen)} sampled")

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
