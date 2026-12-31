"""Jira status-aging board. Run: python app.py  ->  http://localhost:8780
Jira creds: env vars or a .env file next to this script: JIRA_URL, JIRA_USERNAME, JIRA_API_TOKEN.
Plain Jira REST calls, no AI/MCP. No third-party packages.

Sync: (1) search lists every ticket (fast) -> shown at once, (2) status history comes from Jira's bulk changelog
API, only for tickets whose `updated` changed since cache.json was written. The UI is paged server-side.
"""
import base64, csv, io, json, os, threading, urllib.error, urllib.request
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
# Custom fields tracked per issue type (Initiative -> Epic -> Story). Jira field ids are discovered by name at sync time;
# override the name or give a customfield_NNNNN id with JIRA_FIELD_QE / JIRA_FIELD_RA in .env.
QE, RA = "Reviewed by QE", "RAA Status"
APPLIES = {"IPC Initiative": [QE], "Epic": [QE, RA], "Story": [RA]}
FIELD_NAMES = {QE: ["Reviewed by QE"], RA: ["RAA Status", "RA Status"]}
FIELD_ENV = {QE: "JIRA_FIELD_QE", RA: "JIRA_FIELD_RA"}
FIDS = {}  # label -> Jira field id, filled by discover_fields()
NOSET = "(not set)"
WI = {"IPC Initiative": "Initiative", "Epic": "Epic", "Story": "User Story"}  # Jira issue type -> work item label (others show as-is)
CHUNK = 100  # tickets per bulk-changelog call (Jira allows up to 1000)

db = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}  # key -> ticket record
for _r in db.values():  # cache written before the label was renamed "RA Status" -> "RAA Status"
    for _d in (_r.get("fm"), _r.get("fv")):
        if _d and "RA Status" in _d: _d[RA] = _d.pop("RA Status")
state = {"running": False, "phase": "", "done": 0, "total": 0, "error": None, "warn": None}
lock = threading.Lock()


def env_all():
    env = dict(os.environ)
    f = HERE / ".env"  # KEY=VALUE lines; real environment variables win
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1); env.setdefault(k.strip(), v.strip().strip('"\''))
    return env


def creds():
    env = env_all()
    try:
        return env["JIRA_URL"].rstrip("/"), env["JIRA_USERNAME"], env["JIRA_API_TOKEN"]
    except KeyError as e:
        raise RuntimeError(f"Set {e.args[0]} in .env (JIRA_URL, JIRA_USERNAME, JIRA_API_TOKEN)")


def jira(path, body=None):  # POST when body given, else GET
    url, user, tok = creds()
    auth = base64.b64encode(f"{user}:{tok}".encode()).decode()
    req = urllib.request.Request(url + path, json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401: raise RuntimeError("Jira login failed (401 Unauthorized): check JIRA_USERNAME and JIRA_API_TOKEN in .env") from None
        raise


def ts(s):  # "2026-12-01T18:04:22.123+0530" (search) or epoch ms (bulk changelog) -> aware UTC
    if isinstance(s, (int, float)): return datetime.fromtimestamp(s / 1000, timezone.utc)
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(timezone.utc)


def discover_fields():
    """Resolve FIDS (label -> [field ids]) from Jira's field list; unresolved fields become a warning, not a failure."""
    env, allf, miss = env_all(), jira("/rest/api/3/field"), []
    FIDS.clear()
    for label, names in FIELD_NAMES.items():
        want = [env[FIELD_ENV[label]]] if env.get(FIELD_ENV[label]) else names
        want = [w.lower() for w in want]
        hit = [f["id"] for f in allf if f["id"].lower() in want or f["name"].lower() in want]  # same name can exist as several fields
        if hit: FIDS[label] = hit
        else: miss.append(label)
    state["warn"] = ("Jira field not found: " + ", ".join(miss) + " (set JIRA_FIELD_QE / JIRA_FIELD_RA in .env)") if miss else None
    print("Tracked fields:", FIDS, state["warn"] or "")


def fid_list(): return sorted({i for v in FIDS.values() for i in v})


def val(x):  # Jira field value (select dict / list / string / None) -> display string or None
    if isinstance(x, dict): return x.get("value") or x.get("name")
    if isinstance(x, list): return ", ".join(filter(None, map(val, x))) or None
    return x or None


def save():
    CACHE.write_text(json.dumps(db), encoding="utf-8")


def fetch_moves(keys):
    """Status moves for tickets, via the bulk changelog API (paged by nextPageToken)."""
    ids = {db[k]["id"]: k for k in keys}
    lab = {i: l for l, v in FIDS.items() for i in v}
    got, fgot, token = {k: [] for k in keys}, {k: {l: [] for l in FIDS} for k in keys}, None
    while True:
        body = {"issueIdsOrKeys": list(ids.values()), "fieldIds": ["status", *fid_list()], "maxResults": 1000}
        if token: body["nextPageToken"] = token
        p = jira("/rest/api/3/changelog/bulkfetch", body)
        for e in p.get("issueChangeLogs", []):
            k = ids.get(str(e["issueId"]))
            if not k: continue
            for h in e["changeHistories"]:
                for it in h["items"]:
                    m = (h["created"], it.get("fromString"), it.get("toString"))
                    if it.get("fieldId") in lab: fgot[k][lab[it["fieldId"]]].append(m)
                    elif it.get("field") == "status": got[k].append(m)
        token = p.get("nextPageToken")
        if not token: break
    with lock:
        for k, m in got.items():
            db[k]["moves"] = sorted(m, key=lambda x: ts(x[0]))
            db[k]["fm"] = {l: sorted(v, key=lambda x: ts(x[0])) for l, v in fgot[k].items()}
            db[k]["fids"] = fid_list()
        save()


def sync():
    try:
        state.update(running=True, error=None, phase="Listing tickets", done=0, total=0)
        jira("/rest/api/3/myself")  # Jira answers search/field calls with empty results (not 401) for bad credentials, so check login first
        discover_fields()
        issues, token = [], None
        while True:
            body = {"jql": f"project = {PROJECT} ORDER BY key ASC", "maxResults": 100,
                    "fields": ["summary", "status", "issuetype", "parent", "created", "updated", *fid_list()]}
            if token: body["nextPageToken"] = token
            page = jira("/rest/api/3/search/jql", body); issues += page.get("issues", []); token = page.get("nextPageToken")
            if not token or page.get("isLast", True): break
        with lock:
            fresh = {}
            for i in issues:
                f, p = i["fields"], i["fields"].get("parent") or {}
                old = db.get(i["key"]); same = old and old.get("moves") is not None and old["updated"] == f["updated"]
                t = f["issuetype"]["name"]  # field history is stale if the tracked field ids changed since it was fetched
                fsame = same and (t not in APPLIES or old.get("fm") is not None and old.get("fids") == fid_list())
                fresh[i["key"]] = {"id": i["id"], "summary": f["summary"], "status": f["status"]["name"], "type": t,
                                   "epic": {"key": p.get("key", ""), "summary": (p.get("fields") or {}).get("summary", "")},
                                   "created": f["created"], "updated": f["updated"], "moves": old["moves"] if same else None,
                                   "fv": {l: next(filter(None, (val(f.get(i)) for i in v)), None) for l, v in FIDS.items()},
                                   "fm": old.get("fm", {}) if fsame else None, "fids": old.get("fids") if fsame else None}
            db.clear(); db.update(fresh); save()
        todo = [k for k, r in db.items() if r["moves"] is None or r["fm"] is None]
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


def spans(name, ent, moves, now):
    """[(value, start, end)] from an initial value and its (time, from, to) moves."""
    st = []
    for t, _, to in moves:
        t = ts(t); st.append((name, ent, t)); name, ent = to, t
    return st + [(name, ent, now)]


def field_days(r, label, now):
    """Days per value of a tracked field, in order of first appearance; None while history is loading."""
    if r.get("fm") is None: return None
    m, cur = r["fm"].get(label, []), (r.get("fv") or {}).get(label)
    d = {}
    for n, a, b in spans((m[0][1] if m else cur) or NOSET, ts(r["created"]), [(t, f or NOSET, to or NOSET) for t, f, to in m], now):
        d[n or NOSET] = d.get(n or NOSET, 0) + (b - a).total_seconds() / 86400
    return {"current": cur, "days": [[n, round(v, 1)] for n, v in d.items()]}


def fields_of(r, now): return {l: field_days(r, l, now) for l in APPLIES.get(r["type"], []) if l in FIDS}


def stages(r, now, order):
    if r["moves"] is None: return None
    st = spans(r["moves"][0][1] if r["moves"] else r["status"], ts(r["created"]), r["moves"], now)
    out = {}
    for s in order:
        v = [(a, b) for n, a, b in st if n == s]
        out[s] = {"dates": [a.strftime("%Y-%m-%d %H:%M") for a, _ in v],
                  "days": round(sum((b - a).total_seconds() for a, b in v) / 86400, 1) if v else None}
    return out


INI, EPIC = "IPC Initiative", "Epic"
BIG = 1 << 60
num = lambda k: int(k.rsplit("-", 1)[1])


def place(recs):
    """key -> (initiative key, epic key) found by walking parents. A parent missing from the data (other project) is taken as an epic."""
    out = {}
    for k, r in recs.items():
        ini = epic = ""; p, hops = r["epic"]["key"], 0
        while p and hops < 4:
            pr = recs.get(p)
            if not pr:
                if not epic and r["type"] not in (EPIC, INI): epic = p
                break
            if pr["type"] == INI: ini = p
            elif pr["type"] == EPIC and not epic and r["type"] != EPIC: epic = p
            p, hops = pr["epic"]["key"], hops + 1
        out[k] = (ini, epic)
    return out


def order(k, r, ini, epic):
    """Hierarchy order: initiative, its epics (each followed by its tickets), then the initiative's no-epic tickets; no-initiative last."""
    if r["type"] == INI: return (num(k), -1, "", 0, num(k))
    i = num(ini) if ini else BIG
    if r["type"] == EPIC: return (i, num(k), k, 0, num(k))
    return (i, num(epic) if epic else BIG, epic, 1, num(k))


def snapshot():
    with lock: recs = dict(db)
    kids = {}
    for k, r in recs.items():
        if r["epic"]["key"]: kids.setdefault(r["epic"]["key"], []).append(k)
    return recs, kids, place(recs)


def select(recs, pl, q, status, rev, wi=""):
    """Matching keys in hierarchy order (initiatives and epics are items too)."""
    q = q.lower()
    def ok(r):  # rev: "1" = Reviewed by QE has a value, "0" = empty; only types that carry the field qualify
        if not rev: return True
        return QE in APPLIES.get(r["type"], []) and bool((r.get("fv") or {}).get(QE)) == (rev == "1")
    rows = [k for k, r in recs.items() if (not wi or WI.get(r["type"], r["type"]) == wi)
            and (not status or r["status"] == status) and ok(r)
            and (not q or q in f'{k} {r["summary"]} {r["epic"]["key"]} {r["epic"]["summary"]}'.lower())]
    rows.sort(key=lambda k: order(k, recs[k], *pl[k]))
    return rows


def export_csv(q, status, rev, wi=""):
    """One row per matching ticket in hierarchy order, for Excel: current field values + days per status / field value."""
    now = datetime.now(timezone.utc)
    recs, kids, pl = snapshot(); sts = ST + extra_statuses(recs)
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Key", "Work item", "Summary", "Initiative", "Epic", "Status", f"{QE} (current)", f"{RA} (current)", *[f"Days in {s}" for s in sts],
                f"Days per {QE}", f"Days per {RA}"])
    for k in select(recs, pl, q, status, rev, wi):
        r, st, fl = recs[k], stages(recs[k], now, sts), fields_of(recs[k], now)
        per = lambda l: "; ".join(f"{n}={d}" for n, d in fl[l]["days"]) if fl.get(l) else ""
        fv = r.get("fv") or {}
        w.writerow([k, WI.get(r["type"], r["type"]), r["summary"], *pl[k], r["status"], fv.get(QE) or "", fv.get(RA) or "",
                    *[(st[s]["days"] if st and st[s]["days"] is not None else "") for s in sts], per(QE), per(RA)])
    return ("\ufeff" + out.getvalue()).encode("utf-8")  # BOM so Excel reads UTF-8


def view(q, status, rev, page, size, keys_only, wi=""):
    now = datetime.now(timezone.utc)
    recs, kids, pl = snapshot()
    sts = ST + extra_statuses(recs)
    rows = select(recs, pl, q, status, rev, wi)
    if keys_only: return {"keys": rows}
    pages = max(1, -(-len(rows) // size)); page = min(max(page, 1), pages)

    def below(k):  # every descendant key (for the select-all checkbox on a header)
        out, todo = [], list(kids.get(k, []))
        while todo:
            c = todo.pop(); out.append(c); todo += kids.get(c, [])
        return out

    def head(k, via=None):  # section header for an initiative / epic; `via` = a child, used when the parent is not in the data
        r = recs.get(k)
        if not r:
            return {"key": k, "summary": via["epic"]["summary"], "status": "", "wi": "Epic", "ext": True, "keys": below(k), "stages": None, "fields": {}}
        return {"key": k, "summary": r["summary"], "status": r["status"], "wi": WI.get(r["type"], r["type"]), "keys": [k, *below(k)],
                "stages": stages(r, now, sts), "fields": fields_of(r, now)}

    groups = {}  # initiative key ("" = none) -> {"ini": header, "secs": {epic key ("" = none) -> {"epic": header, "rows": []}}}
    for k in rows[(page - 1) * size: page * size]:
        r, (ini, epic) = recs[k], pl[k]
        if r["type"] == INI: ini = k
        if r["type"] == EPIC: epic = k
        g = groups.setdefault(ini, {"ini": head(ini) if ini else None, "secs": {}})
        if r["type"] == INI: continue  # the initiative item only creates its group
        sec = g["secs"].setdefault(epic, {"epic": head(epic, r) if epic else None, "rows": []})
        if r["type"] != EPIC:
            sec["rows"].append({"key": k, "summary": r["summary"], "status": r["status"], "type": r["type"], "wi": WI.get(r["type"], r["type"]),
                                "stages": stages(r, now, sts), "fields": fields_of(r, now)})
    out = [{"ini": g["ini"], "secs": list(g["secs"].values())} for g in groups.values()]
    return {"total": len(rows), "page": page, "pages": pages, "groups": out, "all": len(recs), "statuses": sts, "qe": QE in FIDS}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path); a = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/tickets":
                r = view(a.get("q", ""), a.get("status", ""), a.get("rev", ""), int(a.get("page", 1)), min(int(a.get("size", 50)), 200), a.get("keys") == "1", a.get("wi", ""))
                return self.send(200, {**r, "sync": state, "jira_url": creds()[0]})
            if u.path == "/api/export.csv":
                return self.send(200, export_csv(a.get("q", ""), a.get("status", ""), a.get("rev", ""), a.get("wi", "")), "text/csv; charset=utf-8")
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
