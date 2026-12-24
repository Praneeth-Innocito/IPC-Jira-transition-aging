"""Jira status-aging board. Run: python app.py  ->  http://localhost:8780
Jira creds: env vars or a .env file next to this script: JIRA_URL, JIRA_USERNAME, JIRA_API_TOKEN.
Plain Jira REST calls, no AI/MCP. No third-party packages.

Sync: (1) search lists every ticket (fast) -> shown at once, (2) status history comes from Jira's bulk changelog
API, only for tickets whose `updated` changed since cache.json was written. The UI is paged server-side.
"""
import base64, json, os, threading, urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).parent
CACHE = HERE / "cache.json"
PROJECT = os.environ.get("JIRA_PROJECT", "UNIGY")
# Every status seen in UNIGY (current + transition history across all issue types), in rough workflow order.
# Any status not listed here (e.g. added to Jira later) is appended automatically by extra_statuses().
ST = ["New", "To Do", "Ready for work", "Approved and Ready", "In Progress", "In Review", "Resolved", "Built",
      "Testing Ready", "Testing", "PO Review", "Completed Implementation",
      "Ready for Approval", "Staging Ready", "Production Ready",
      "Done", "Rejected", "Risk Acceptance", "Deviated"]
CHUNK = 100  # tickets per bulk-changelog call (Jira allows up to 1000)

db = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}  # key -> ticket record
state = {"running": False, "phase": "", "done": 0, "total": 0, "error": None}
lock = threading.Lock()


def creds():
    env = dict(os.environ)
    f = HERE / ".env"  # KEY=VALUE lines; real environment variables win
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1); env.setdefault(k.strip(), v.strip().strip('"\''))
    try:
        return env["JIRA_URL"].rstrip("/"), env["JIRA_USERNAME"], env["JIRA_API_TOKEN"]
    except KeyError as e:
        raise RuntimeError(f"Set {e.args[0]} in .env (JIRA_URL, JIRA_USERNAME, JIRA_API_TOKEN)")


def jira(path, body):
    url, user, tok = creds()
    auth = base64.b64encode(f"{user}:{tok}".encode()).decode()
    req = urllib.request.Request(url + path, json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def ts(s):  # "2026-12-01T18:04:22.123+0530" (search) or epoch ms (bulk changelog) -> aware UTC
    if isinstance(s, (int, float)): return datetime.fromtimestamp(s / 1000, timezone.utc)
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(timezone.utc)


def save():
    CACHE.write_text(json.dumps(db), encoding="utf-8")


def fetch_moves(keys):
    """Status moves for tickets, via the bulk changelog API (paged by nextPageToken)."""
    ids = {db[k]["id"]: k for k in keys}
    got, token = {k: [] for k in keys}, None
    while True:
        body = {"issueIdsOrKeys": list(ids.values()), "fieldIds": ["status"], "maxResults": 1000}
        if token: body["nextPageToken"] = token
        p = jira("/rest/api/3/changelog/bulkfetch", body)
        for e in p.get("issueChangeLogs", []):
            k = ids.get(str(e["issueId"]))
            if k: got[k] += [(h["created"], it["fromString"], it["toString"]) for h in e["changeHistories"]
                             for it in h["items"] if it.get("field") == "status"]
        token = p.get("nextPageToken")
        if not token: break
    with lock:
        for k, m in got.items(): db[k]["moves"] = sorted(m, key=lambda x: ts(x[0]))
        save()


def sync():
    try:
        state.update(running=True, error=None, phase="Listing tickets", done=0, total=0)
        issues, token = [], None
        while True:
            body = {"jql": f"project = {PROJECT} ORDER BY key ASC", "maxResults": 100,
                    "fields": ["summary", "status", "issuetype", "parent", "created", "updated"]}
            if token: body["nextPageToken"] = token
            page = jira("/rest/api/3/search/jql", body); issues += page.get("issues", []); token = page.get("nextPageToken")
            if not token or page.get("isLast", True): break
        with lock:
            fresh = {}
            for i in issues:
                f, p = i["fields"], i["fields"].get("parent") or {}
                old = db.get(i["key"]); same = old and old.get("moves") is not None and old["updated"] == f["updated"]
                fresh[i["key"]] = {"id": i["id"], "summary": f["summary"], "status": f["status"]["name"], "type": f["issuetype"]["name"],
                                   "epic": {"key": p.get("key", ""), "summary": (p.get("fields") or {}).get("summary", "")},
                                   "created": f["created"], "updated": f["updated"], "moves": old["moves"] if same else None}
            db.clear(); db.update(fresh); save()
        todo = [k for k, r in db.items() if r["moves"] is None]
        state.update(phase="Loading status history", total=len(todo))
        for n in range(0, len(todo), CHUNK):
            fetch_moves(todo[n:n + CHUNK]); state["done"] = min(n + CHUNK, len(todo))
    except Exception as e:
        state["error"] = str(e)
    finally:
        state.update(running=False, phase="")


def start_sync():
    if not state["running"]:
        state["running"] = True
        threading.Thread(target=sync, daemon=True).start()


def extra_statuses(recs):
    """Statuses present in the data but missing from ST, so new Jira statuses still show up."""
    seen = set()
    for r in recs.values():
        seen.add(r["status"])
        for _, a, b in r["moves"] or []: seen.update((a, b))
    return sorted(seen - set(ST))


def stages(r, now, order):
    if r["moves"] is None: return None
    name, ent, st = (r["moves"][0][1] if r["moves"] else r["status"]), ts(r["created"]), []
    for t, _, to in r["moves"]:
        t = ts(t); st.append((name, ent, t)); name, ent = to, t
    st.append((name, ent, now))
    out = {}
    for s in order:
        v = [(a, b) for n, a, b in st if n == s]
        out[s] = {"dates": [a.strftime("%Y-%m-%d %H:%M") for a, _ in v],
                  "days": round(sum((b - a).total_seconds() for a, b in v) / 86400, 1) if v else None}
    return out


def view(q, status, page, size, keys_only):
    now = datetime.now(timezone.utc)
    with lock: recs = dict(db)
    sts = ST + extra_statuses(recs)
    kids = {}
    for k, r in recs.items():
        if r["epic"]["key"]: kids.setdefault(r["epic"]["key"], []).append(k)
    q = q.lower()
    # rows = everything but epics that have children (those are group headers)
    rows = [k for k, r in recs.items() if not (r["type"] == "Epic" and k in kids)
            and (not status or r["status"] == status)
            and (not q or q in f'{k} {r["summary"]} {r["epic"]["key"]} {r["epic"]["summary"]}'.lower())]
    rows.sort(key=lambda k: (recs[k]["epic"]["key"] or "~", int(k.rsplit("-", 1)[1])))
    if keys_only: return {"keys": rows}
    pages = max(1, -(-len(rows) // size)); page = min(max(page, 1), pages)
    groups, order = {}, []
    for k in rows[(page - 1) * size: page * size]:
        r, e = recs[k], recs[k]["epic"]["key"]
        if e not in groups:
            ep = recs.get(e)
            groups[e] = {"epic": {"key": e, "summary": r["epic"]["summary"], "status": ep["status"] if ep else ""} if e else None,
                         "keys": ([e] + sorted(kids[e], key=lambda x: int(x.rsplit("-", 1)[1]))) if e else [], "rows": []}
            order.append(e)
        groups[e]["rows"].append({"key": k, "summary": r["summary"], "status": r["status"], "type": r["type"], "stages": stages(r, now, sts)})
    return {"total": len(rows), "page": page, "pages": pages, "groups": [groups[e] for e in order], "all": len(recs), "statuses": sts}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path); a = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/tickets":
                r = view(a.get("q", ""), a.get("status", ""), int(a.get("page", 1)), min(int(a.get("size", 50)), 200), a.get("keys") == "1")
                return self.send(200, {**r, "sync": state, "jira_url": creds()[0]})
            if u.path == "/api/status": return self.send(200, state)
            if u.path in ("/", "/index.html"): return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(502, {"error": str(e)})

    def do_POST(self):
        if self.path == "/api/sync": start_sync(); return self.send(200, state)
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    start_sync()
    print("http://localhost:8780")
    ThreadingHTTPServer(("127.0.0.1", 8780), H).serve_forever()
