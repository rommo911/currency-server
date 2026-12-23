#!/usr/bin/env python3
"""Currency data server: admin panel + public JSON payload for dashboards.

GET /api/payload  -> the payload (public, or Bearer token if API_TOKEN is set)
GET /admin        -> edit form (Basic auth); every save bumps `version`
GET /flags/<file> -> uploaded/fetched flag images
GET /admin/clients, /admin/backup, POST /admin/restore, POST /admin/clients/exception
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import io
import unicodedata
import urllib.request
import zipfile
import zlib

from i18n import LANGS, TEXT
from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory, url_for

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR (used by Docker) moves data.json and flags onto a volume; unset = next to the code.
DATA_DIR = os.environ.get("DATA_DIR", "")
DATA_FILE = os.path.join(DATA_DIR or APP_DIR, "data.json")
FLAGS_DIR = os.path.join(DATA_DIR, "flags") if DATA_DIR else os.path.join(APP_DIR, "static", "flags")
os.makedirs(FLAGS_DIR, exist_ok=True)
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
if not ADMIN_PASSWORD:
    raise RuntimeError("ADMIN_PASSWORD is not set (see .env.example)")
if ADMIN_PASSWORD == "changeme123":
    print("WARNING: ADMIN_PASSWORD is still the example value - change it in .env", file=sys.stderr)
PORT = int(os.environ.get("PORT", "8089"))
try:
    with open(os.path.join(APP_DIR, "VERSION"), encoding="utf-8") as _f:
        VERSION = _f.read().strip() or "unknown"
except OSError:
    VERSION = "unknown"
if not os.path.exists(DATA_FILE):
    print(f"NOTICE: no {DATA_FILE} yet - starting with default settings (first run, or the data folder/volume is not the one you expect)", file=sys.stderr, flush=True)
API_TOKEN = os.environ.get("API_TOKEN", "")  # optional: if set, /api/payload needs "Authorization: Bearer <token>"

SCHEMA = 1  # payload format; client rejects other values
PALETTES = ["midnight", "emerald", "sunset", "pearl"]
MAX_TITLE, MAX_SUBTITLE, MAX_NAME, MAX_SYMBOL, MAX_CODE, MAX_PRICE = 80, 140, 25, 3, 5, 1_000_000
ROW_MIN, ROW_MAX = 2, 4  # currencies per enabled row (dashboards show at most 4 per row)
ROWS = 2  # card layout: up to 2 independent rows
LAYOUTS = ("cards", "matrix")
MROWS, MROWS_MIN = 3, 2  # matrix layout: 2-3 rows sharing ONE currency list
MAX_CLIENTS = 1000  # cap on the in-memory client list
ADMIN_MAX_FAILURES, ADMIN_LOCK_WINDOW = 5, 300
WATCHDOG_INTERVAL = int(os.environ.get("WATCHDOG_INTERVAL", "30"))
FX = ["fx_glass", "fx_scan", "fx_flash", "fx_glow"]

CLIENT_WINDOW = 3600  # seconds a client stays listed after its last pull
clients = {}  # client id -> {name, ip, version, first_seen, last_seen, pulls}; in memory, resets on restart
_clients_lock = threading.Lock()
rejected = {}  # (ip, client id) -> same fields; unauthenticated input, so small and separate from `clients`
MAX_REJECTED, MAX_REJECTED_PER_IP = 50, 5

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
_lock = threading.Lock()
CSRF = hmac.new(secrets.token_bytes(32), b"csrf", hashlib.sha256).hexdigest()

def _default_currencies():
    return [
        {"code": "USD", "name": "US Dollar", "symbol": "$", "price": 1, "flag": None, "enabled": True},
        {"code": "EUR", "name": "Euro", "symbol": "€", "price": 1, "flag": None, "enabled": True},
        {"code": "GBP", "name": "Pound", "symbol": "£", "price": 1, "flag": None, "enabled": True},
    ]


DEFAULT = {
    "version": 1,
    "updated_at": 0,
    "settings": {"title": "Prices Dashboard", "subtitle": "Current prices", "color_palette": "midnight",
                 "show_updated_at": True, "layout": "cards", **{k: True for k in FX}},
    "rows": [
        {"enabled": True, "title": "Prices Dashboard", "subtitle": "Current prices", "currencies": _default_currencies()},
        {"enabled": False, "title": "", "subtitle": "", "currencies": _default_currencies()},
    ],
}


def _norm_currency(c):
    if not isinstance(c, dict) or not c.get("code"):
        return None
    try:
        price = norm_price(c.get("price", 0))
    except (TypeError, ValueError, OverflowError):
        price = 0
    return {"code": str(c["code"]), "name": str(c.get("name") or c["code"]), "symbol": str(c.get("symbol") or ""),
            "price": price, "flag": c.get("flag") or None, "enabled": bool(c.get("enabled", True))}


def _norm_row(r):
    r = r if isinstance(r, dict) else {}
    cur = [x for x in (_norm_currency(c) for c in (r.get("currencies") or [])) if x]
    return {"enabled": bool(r.get("enabled", False)), "title": str(r.get("title") or ""),
            "subtitle": str(r.get("subtitle") or ""), "currencies": cur}


def _copy(x):
    return json.loads(json.dumps(x))


def rows_to_matrix(rows):
    """Matrix layout data seeded from card rows: the shared currency list is row 1's, each row keeps
    the prices it had for those codes (row 3 starts as a disabled copy of row 1)."""
    defs = [{k: c[k] for k in ("code", "name", "symbol", "flag", "enabled")} for c in rows[0]["currencies"][:ROW_MAX]]
    base = {c["code"]: c["price"] for c in rows[0]["currencies"]}
    src = [rows[0], rows[1] if len(rows) > 1 else rows[0], rows[0]]
    out = []
    for n, r in enumerate(src):
        have = {c["code"]: c["price"] for c in r["currencies"]}
        out.append({"enabled": bool(r["enabled"]) and n < ROWS, "title": r["title"], "subtitle": r["subtitle"],
                    "prices": {c["code"]: have.get(c["code"], base.get(c["code"], 0)) for c in defs}})
    return {"currencies": defs, "rows": out}


def _norm_matrix(m):
    m = m if isinstance(m, dict) else {}
    defs, seen = [], set()
    for c in m.get("currencies") or []:
        x = _norm_currency({**c, "price": 0}) if isinstance(c, dict) else None
        if x and x["code"] not in seen and len(defs) < ROW_MAX:
            seen.add(x["code"])
            x.pop("price")
            defs.append(x)
    rows = []
    for r in (m.get("rows") or [])[:MROWS]:
        r = r if isinstance(r, dict) else {}
        pr = r.get("prices") if isinstance(r.get("prices"), dict) else {}
        prices = {}
        for c in defs:
            try:
                prices[c["code"]] = norm_price(pr.get(c["code"], 0))
            except (TypeError, ValueError, OverflowError):
                prices[c["code"]] = 0
        rows.append({"enabled": bool(r.get("enabled", False)), "title": str(r.get("title") or ""),
                     "subtitle": str(r.get("subtitle") or ""), "prices": prices})
    while len(rows) < MROWS:
        rows.append({"enabled": False, "title": "", "subtitle": "", "prices": {c["code"]: 0 for c in defs}})
    return {"currencies": defs, "rows": rows}


def matrix_to_rows(m):
    """Matrix as card-style rows (every row carries the shared currencies with its own prices)."""
    return [{"enabled": r["enabled"], "title": r["title"], "subtitle": r["subtitle"],
             "currencies": [{**c, "price": r["prices"].get(c["code"], 0)} for c in m["currencies"]]} for r in m["rows"]]


def ensure_min_matrix_rows(m):
    """A matrix needs at least MROWS_MIN enabled rows (with a title): switch on the first idle ones."""
    for i, r in enumerate(m["rows"]):
        if sum(x["enabled"] for x in m["rows"]) >= MROWS_MIN:
            break
        if not r["enabled"]:
            r["enabled"] = True
            r["title"] = r["title"] or f"Row {i + 1}"


def effective_rows(d):
    """The rows the dashboards actually show, whatever the layout."""
    return matrix_to_rows(d["matrix"]) if d["settings"]["layout"] == "matrix" else d["rows"]


def mirror_legacy(d):
    """Old dashboards read settings.title/subtitle + flat `currencies`: keep them equal to the first enabled row."""
    rows = effective_rows(d)
    first = next((r for r in rows if r["enabled"]), rows[0])
    d["settings"]["title"], d["settings"]["subtitle"] = first["title"], first["subtitle"]
    d["currencies"] = first["currencies"]


def _normalize(d):
    """Tolerate files from older/newer versions: fill in anything missing. Files without `rows` are migrated."""
    d = d if isinstance(d, dict) else {}
    d["version"] = d["version"] if isinstance(d.get("version"), int) else 1
    d.setdefault("updated_at", 0)
    d["settings"] = {**DEFAULT["settings"], **(d.get("settings") or {})}
    if d["settings"]["layout"] not in LAYOUTS:
        d["settings"]["layout"] = "cards"
    if not isinstance(d.get("rows"), list) or not d["rows"]:
        legacy = {"enabled": True, "title": d["settings"]["title"], "subtitle": d["settings"]["subtitle"],
                  "currencies": d.get("currencies") or []}
        # Row 2 starts as a disabled copy of row 1 (as many cards as fit), ready to edit.
        second = _copy(legacy)
        second["enabled"] = False
        second["currencies"] = second["currencies"][:ROW_MAX]
        d["rows"] = [legacy, second]
    d["rows"] = [_norm_row(r) for r in d["rows"][:ROWS]]
    while len(d["rows"]) < ROWS:
        d["rows"].append(_norm_row({}))
    if not any(r["enabled"] for r in d["rows"]):
        d["rows"][0]["enabled"] = True
    # The matrix is created on first use (seeded from the card rows) and kept separately afterwards,
    # so switching layouts never overwrites the other one's data.
    if isinstance(d.get("matrix"), dict):
        d["matrix"] = _norm_matrix(d["matrix"])
    elif d["settings"]["layout"] == "matrix":
        d["matrix"] = _norm_matrix(rows_to_matrix(d["rows"]))
    else:
        d.pop("matrix", None)
    if d["settings"]["layout"] == "matrix":
        ensure_min_matrix_rows(d["matrix"])
    mirror_legacy(d)
    return d


def load():
    """data.json -> data.json.bak -> defaults. A corrupt file is kept aside, never overwritten silently."""
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return _normalize(json.load(f))
    except FileNotFoundError:
        return _normalize(json.loads(json.dumps(DEFAULT)))  # first run
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read {DATA_FILE}: {e}", file=sys.stderr)
    try:
        with open(DATA_FILE + ".bak", encoding="utf-8") as f:
            print("Recovered from data.json.bak", file=sys.stderr)
            return _normalize(json.load(f))
    except (OSError, ValueError):
        pass
    try:
        shutil.copyfile(DATA_FILE, f"{DATA_FILE}.corrupt-{int(time.time())}")
    except OSError:
        pass
    d = _normalize(json.loads(json.dumps(DEFAULT)))
    d["version"] = int(time.time())  # keep versions increasing so dashboards accept the reset
    return d


def save(data):
    mirror_legacy(data)
    data["version"] += 1
    data["updated_at"] = int(time.time())
    tmp = DATA_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(DATA_FILE):
            shutil.copyfile(DATA_FILE, DATA_FILE + ".bak")  # last known good
        os.replace(tmp, DATA_FILE)  # atomic: readers never see a half-written file
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def clean_text(raw, max_len):
    """None if too long."""
    s = "".join(c for c in (raw or "") if c == " " or unicodedata.category(c)[0] != "C")
    s = re.sub(r"\s+", " ", s).strip()
    return None if len(s) > max_len else s


def norm_price(v):
    """Round to 2 decimals; a whole value stays an int so it prints without ".0"."""
    v = round(float(v), 2)
    return int(v) if v.is_integer() else v


def parse_price(raw):
    """Non-negative number with at most 2 decimals."""
    raw = (raw or "").strip()
    if not re.fullmatch(r"\d{1,8}(\.\d{1,2})?", raw):
        return None
    v = norm_price(raw)
    return v if v <= MAX_PRICE else None


def flag_for(code):
    """Best-effort flag download from flagcdn; filename or None."""
    cc = {"EUR": "eu"}.get(code, code[:2].lower())
    try:
        req = urllib.request.Request(f"https://flagcdn.com/w320/{cc}.png", headers={"User-Agent": "currency-server"})
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read(500_000)
        if not body.startswith(b"\x89PNG"):
            return None
        name = f"{code.lower()}.png"
        with open(os.path.join(FLAGS_DIR, name), "wb") as f:
            f.write(body)
        return name
    except Exception:  # noqa: BLE001 - any failure just means no flag
        return None


EXC_FILE = os.path.join(DATA_DIR or APP_DIR, "token_exceptions.json")  # kept out of data.json: that file is published to dashboards
CID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")  # dashboards send str(uuid4())
_exc_lock = threading.Lock()


def load_exceptions():
    """Client ids allowed to pull without the API token (set by the admin)."""
    try:
        with open(EXC_FILE, encoding="utf-8") as f:
            ids = json.load(f)
        return {i for i in ids if isinstance(i, str) and CID_RE.fullmatch(i)} if isinstance(ids, list) else set()
    except (OSError, ValueError):
        return set()


def save_exceptions(ids):
    tmp = EXC_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(ids), f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, EXC_FILE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def client_id():
    return re.sub(r"[^A-Za-z0-9-]", "", request.headers.get("X-Client-Id", ""))[:40]


def record_client(auth="token"):
    """Count this pull. Key is the client's UUID; older clients without one are keyed by IP.
    auth: "token" (valid token), "exception" (admin allowed it without a token), "rejected" (401, kept apart)."""
    ip = request.remote_addr or "?"
    cid = client_id()
    key = cid or f"ip:{ip}"
    name = clean_text(request.headers.get("X-Client-Name"), 40) or ("unknown (old client)" if not cid else "?")
    version = clean_text(request.headers.get("X-Client-Version"), 30) or "?"
    try:  # self-reported LAN address (informational only): keep it only if it is a real IP
        local_ip = str(ipaddress.ip_address((request.headers.get("X-Client-IP") or "").strip()))
    except ValueError:
        local_ip = "-"
    now = time.time()
    with _clients_lock:
        store, cap = clients, MAX_CLIENTS
        if auth == "rejected":
            store, cap, key = rejected, MAX_REJECTED, (ip, cid)
            mine = [k for k in rejected if k[0] == ip]
            if key not in rejected and len(mine) >= MAX_REJECTED_PER_IP:
                del rejected[min(mine, key=lambda k: rejected[k]["last_seen"])]
        else:
            rejected.pop((ip, cid), None)  # it got in: drop its old rejection
        if len(store) >= cap and key not in store:
            for k in [k for k, c in store.items() if now - c["last_seen"] > CLIENT_WINDOW] or [min(store, key=lambda k: store[k]["last_seen"])]:
                del store[k]
        c = store.setdefault(key, {"first_seen": now, "pulls": 0})
        c.update(name=name or "?", ip=ip, local_ip=local_ip, version=version, last_seen=now, auth=auth)
        c["pulls"] += 1


def recent_clients():
    now = time.time()
    with _clients_lock:
        for k in [k for k, c in clients.items() if now - c["last_seen"] > CLIENT_WINDOW]:
            del clients[k]
        rows = [dict(c, id=k if not k.startswith("ip:") else "-", ago=int(now - c["last_seen"])) for k, c in clients.items()]
    return sorted(rows, key=lambda r: r["ago"])


def recent_rejected():
    now = time.time()
    with _clients_lock:
        for k in [k for k, c in rejected.items() if now - c["last_seen"] > CLIENT_WINDOW]:
            del rejected[k]
        rows = [dict(c, id=k[1] or "-", ago=int(now - c["last_seen"])) for k, c in rejected.items()]
    return sorted(rows, key=lambda r: r["ago"])


def ago_text(s):
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60}s"


def lang():
    """Admin UI language: a plain cookie (kept out of data.json, which is published to dashboards)."""
    c = request.cookies.get("lang")
    return c if c in LANGS else "en"


def T(key, **kw):
    text = TEXT[lang()][key]
    return text.format(**kw) if kw else text


_fails = {}  # ip -> failure timestamps (in memory)
_fails_lock = threading.Lock()


def auth_ok():
    """True if admin credentials are valid. Repeated failures from one IP are locked out for a while."""
    ip, now = request.remote_addr or "?", time.time()
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if now - t < ADMIN_LOCK_WINDOW]
        _fails[ip] = recent
        if len(recent) >= ADMIN_MAX_FAILURES:
            return False
    a = request.authorization
    if a and hmac.compare_digest(a.password or "", ADMIN_PASSWORD):
        return True
    with _fails_lock:
        _fails.setdefault(ip, []).append(now)
        if len(_fails) > 5000:  # bound memory
            _fails.clear()
    return False


def deny():
    ip, now = request.remote_addr or "?", time.time()
    with _fails_lock:
        locked = len([t for t in _fails.get(ip, []) if now - t < ADMIN_LOCK_WINDOW]) >= ADMIN_MAX_FAILURES
    if locked:
        return Response("Too many failed logins. Try again in a few minutes.", 429, {"Retry-After": str(ADMIN_LOCK_WINDOW)})
    return Response("Authentication required.", 401, {"WWW-Authenticate": 'Basic realm="Currency Server"'})


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self'; frame-ancestors 'none'"
    return resp


@app.route("/healthz")
def healthz():
    """Liveness for Docker and the watchdog: data readable and the data dir writable. Not counted as a client."""
    if not os.access(os.path.dirname(DATA_FILE), os.W_OK):
        return Response("data dir not writable", 500)
    try:
        load()
    except Exception as e:  # noqa: BLE001
        return Response(f"data error: {e}", 500)
    return Response("ok", 200, {"Cache-Control": "no-store"})


@app.route("/api/payload")
def payload():
    auth = "token"
    if API_TOKEN:
        a = request.headers.get("Authorization", "")
        if not a.startswith("Bearer ") or not hmac.compare_digest(a[7:], API_TOKEN):
            cid = client_id()
            if CID_RE.fullmatch(cid) and cid in load_exceptions():
                auth = "exception"  # admin allowed this screen without a token
            else:
                record_client("rejected")  # listed on the clients page so the admin can allow it
                return Response("Invalid or missing token.", 401)
    record_client(auth)
    d = load()
    base = request.url_root.rstrip("/")

    def pub(c, legacy=False):
        # The flat list is what dashboards from before decimals read, and they
        # reject non-integers: round it for them, `rows` carries the exact price.
        return {**{k: c[k] for k in ("code", "name", "symbol", "enabled")},
                "price": int(round(c["price"])) if legacy else c["price"],
                "flag": f"{base}/flags/{c['flag']}" if c.get("flag") else None}

    eff = effective_rows(d)

    def pub_row(r):
        return {"enabled": r["enabled"], "title": r["title"], "subtitle": r["subtitle"],
                "currencies": [pub(c) for c in r["currencies"][:ROW_MAX]]}

    resp = jsonify({
        "schema": SCHEMA,
        "server_version": VERSION,
        "version": d["version"],
        "updated_at": d["updated_at"],
        "settings": d["settings"],  # title/subtitle = first enabled row (what old dashboards show); settings.layout = "cards"|"matrix"
        "currencies": [pub(c, True) for c in d["currencies"]],  # legacy flat list = first enabled row
        # `rows` stays at most 2 long so dashboards from before the matrix layout still accept it;
        # the matrix layout's 3rd row travels in `more_rows`. settings.layout says how to draw them.
        "rows": [pub_row(r) for r in eff[:ROWS]],
        "more_rows": [pub_row(r) for r in eff[ROWS:]],
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/flags/<path:name>")
def flags(name):
    return send_from_directory(FLAGS_DIR, name)


@app.route("/")
def root():
    return redirect(url_for("admin"))


@app.route("/admin", methods=["GET"])
def admin():
    if not auth_ok():
        return deny()
    d = load()
    return render_template("admin.html", d=d, clients=recent_clients(), ago_text=ago_text, s=d["settings"], row_max=ROW_MAX, row_min=ROW_MIN, mrows_min=MROWS_MIN, server_version=VERSION, palettes=PALETTES, csrf=CSRF, t=TEXT[lang()], lang=lang(),
                           msg=request.args.get("msg"), error=request.args.get("error"),
                           lim=dict(title=MAX_TITLE, subtitle=MAX_SUBTITLE, name=MAX_NAME, symbol=MAX_SYMBOL, code=MAX_CODE))


@app.route("/admin/save", methods=["POST"])
def admin_save():
    if not auth_ok():
        return deny()
    if not hmac.compare_digest(request.form.get("csrf", ""), CSRF):
        return redirect(url_for("admin", error=T("csrf")))
    f = request.form

    def fail(msg):
        return redirect(url_for("admin", error=msg))

    palette = f.get("color_palette")
    if palette not in PALETTES:
        return fail(T("bad_palette"))

    layout = load()["settings"]["layout"]
    if layout == "matrix":
        mv = re.fullmatch(r"m_(\d+)_(up|down)", f.get("move", ""))
        matrix, err = parse_matrix(f, (int(mv.group(1)), mv.group(2)) if mv else None)
        if err:
            return fail(err)
        rows = None
    else:
        # "r<row>_<index>_up|down" from a card's arrow button: swap that card with its neighbour.
        mv = re.fullmatch(r"r(\d+)_(\d+)_(up|down)", f.get("move", ""))
        rows = []
        for n in range(ROWS):
            row, err = parse_row(f, n, (int(mv.group(2)), mv.group(3)) if mv and int(mv.group(1)) == n else None)
            if err:
                return fail(T("row_err", n=n + 1, err=err))
            rows.append(row)
        if not any(r["enabled"] for r in rows):
            return fail(T("need_row"))

    with _lock:
        d = load()
        if d["settings"]["layout"] != layout:
            return fail(T("layout_changed"))
        d["settings"] = {**d["settings"], "color_palette": palette,
                         "show_updated_at": bool(f.get("show_updated_at")), **{k: bool(f.get(k)) for k in FX}}
        if layout == "matrix":
            d["matrix"] = matrix
        else:
            d["rows"] = rows
        save(d)
    return redirect(url_for("admin", msg=T("moved" if mv else "saved", v=d["version"])))


@app.route("/admin/lang", methods=["POST"])
def admin_lang():
    if not auth_ok():
        return deny()
    if not hmac.compare_digest(request.form.get("csrf", ""), CSRF):
        return redirect(url_for("admin", error=T("csrf")))
    resp = redirect(url_for("admin"))
    if request.form.get("lang") in LANGS:
        resp.set_cookie("lang", request.form["lang"], max_age=365 * 86400, samesite="Lax", httponly=True)
    return resp


@app.route("/admin/layout", methods=["POST"])
def admin_layout():
    """Switch between the card layout and the matrix layout. Each keeps its own data."""
    if not auth_ok():
        return deny()
    if not hmac.compare_digest(request.form.get("csrf", ""), CSRF):
        return redirect(url_for("admin", error=T("csrf")))
    mode = request.form.get("layout")
    if mode not in LAYOUTS:
        return redirect(url_for("admin", error=T("bad_layout")))
    with _lock:
        d = load()
        if mode == "matrix":
            m = d.get("matrix") or _norm_matrix(rows_to_matrix(d["rows"]))  # first time: seeded from the card rows
            if len(m["currencies"]) < ROW_MIN:
                return redirect(url_for("admin", error=T("matrix_min_cur", n=ROW_MIN)))
            ensure_min_matrix_rows(m)
            d["matrix"] = m
        d["settings"]["layout"] = mode
        save(d)
    return redirect(url_for("admin", msg=T("layout_set", mode=T(mode), v=d["version"])))


@app.route("/admin/clients")
def admin_clients():
    if not auth_ok():
        return deny()
    exc = load_exceptions()
    rows, denied = recent_clients(), recent_rejected()
    for r in rows + denied:
        r["allowed"] = r["id"] in exc
        r["can_allow"] = bool(CID_RE.fullmatch(r["id"]))
    seen = {r["id"] for r in rows + denied}
    return render_template("clients.html", clients=rows, denied=denied, stale=sorted(exc - seen), token_on=bool(API_TOKEN), ago_text=ago_text,
                           fmt_time=lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), csrf=CSRF, t=TEXT[lang()], lang=lang(),
                           server_version=VERSION, msg=request.args.get("msg"), error=request.args.get("error"))


@app.route("/admin/clients/exception", methods=["POST"])
def admin_client_exception():
    """Allow (or stop allowing) one screen to pull /api/payload without the API token."""
    if not auth_ok():
        return deny()
    if not hmac.compare_digest(request.form.get("csrf", ""), CSRF):
        return redirect(url_for("admin_clients", error=T("csrf")))
    cid = request.form.get("id", "")
    if not CID_RE.fullmatch(cid):
        return redirect(url_for("admin_clients", error=T("bad_form")))
    with _exc_lock:
        ids = load_exceptions()
        allow = request.form.get("allow") == "1"
        (ids.add if allow else ids.discard)(cid)
        try:
            save_exceptions(ids)
        except OSError as e:
            print(f"ERROR: cannot write {EXC_FILE}: {e}", file=sys.stderr)
            return redirect(url_for("admin_clients", error=T("write_failed")))
    return redirect(url_for("admin_clients", msg=T("exc_on" if allow else "exc_off", id=cid[:8])))


@app.route("/admin/backup")
def admin_backup():
    """One zip: data.json + token exceptions + flag images. Restorable with /admin/restore."""
    if not auth_ok():
        return deny()
    buf = io.BytesIO()
    with _lock, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.json", json.dumps(load(), indent=2, ensure_ascii=False))
        exc = load_exceptions()
        if exc:
            z.writestr("token_exceptions.json", json.dumps(sorted(exc)))
        for n in sorted(os.listdir(FLAGS_DIR)):
            fp = os.path.join(FLAGS_DIR, n)
            if BACKUP_FLAG_RE.fullmatch(n) and os.path.isfile(fp):
                z.write(fp, f"flags/{n}")
    name = time.strftime("currency-server-backup-%Y%m%d-%H%M%S.zip")
    return Response(buf.getvalue(), 200, {"Content-Type": "application/zip", "Cache-Control": "no-store",
                                          "Content-Disposition": f'attachment; filename="{name}"'})


BACKUP_FLAG_RE = re.compile(r"[a-z0-9]+\.png")
MAX_ZIP_ENTRIES, MAX_FLAG_BYTES, MAX_JSON_BYTES, MAX_TOTAL_BYTES = 300, 500_000, 1_000_000, 20_000_000


def _need(cond, key, **kw):
    if not cond:
        raise ValueError(T(key, **kw))


def validate_backup_data(d):
    """Strict check of an uploaded data.json (the normal loader is lenient on purpose; a restore is not)."""
    _need(isinstance(d, dict), "rs_data")
    st = d.get("settings") or {}
    _need(isinstance(st, dict), "rs_data")
    _need(st.get("color_palette", "midnight") in PALETTES, "bad_palette")
    _need(st.get("layout", "cards") in LAYOUTS, "bad_layout")
    for k, default in DEFAULT["settings"].items():
        if k in st:
            _need(isinstance(st[k], type(default)) and (not isinstance(default, str) or len(st[k]) <= MAX_SUBTITLE), "rs_data")
    d["settings"] = {k: st[k] for k in DEFAULT["settings"] if k in st}
    for k in ("version", "updated_at"):
        v = d.get(k, 0)
        _need(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10**12, "rs_data")

    def check_cur(c, limit_row):
        _need(isinstance(c, dict), "rs_data")
        code, name, sym = c.get("code"), c.get("name"), c.get("symbol", "")
        _need(isinstance(code, str) and 1 <= len(code) <= MAX_CODE and re.fullmatch(r"[A-Za-z0-9]+", code), "rs_cur", code=str(code)[:10])
        _need(isinstance(name, str) and 1 <= len(name) <= MAX_NAME and isinstance(sym, str) and len(sym) <= MAX_SYMBOL, "rs_cur", code=code)
        p = c.get("price", 0)  # matrix currencies carry no price (it lives in the matrix rows)
        _need(isinstance(p, (int, float)) and not isinstance(p, bool) and 0 <= p <= MAX_PRICE, "rs_cur", code=code)
        fl = c.get("flag")
        _need(fl is None or (isinstance(fl, str) and BACKUP_FLAG_RE.fullmatch(fl)), "rs_cur", code=code)

    def check_row(r, with_cur=True):
        _need(isinstance(r, dict), "rs_data")
        for k, mx in (("title", MAX_TITLE), ("subtitle", MAX_SUBTITLE)):
            _need(isinstance(r.get(k, ""), str) and len(r.get(k, "")) <= mx, "rs_data")
        if with_cur:
            cur = r.get("currencies", [])
            _need(isinstance(cur, list) and len(cur) <= ROW_MAX, "rs_data")
            for c in cur:
                check_cur(c, ROW_MAX)

    rows = d.get("rows")
    _need(rows is None or isinstance(rows, list), "rs_data")
    if rows:  # same test as _normalize: empty rows means the loader reads `currencies`
        _need(isinstance(rows, list) and len(rows) <= ROWS, "rs_data")
        for r in rows:
            check_row(r)
    else:  # an old single-list file
        _need(isinstance(d.get("currencies"), list) and len(d["currencies"]) <= ROW_MAX, "rs_data")
        for c in d["currencies"]:
            check_cur(c, ROW_MAX)
    m = d.get("matrix")
    if m is not None:
        _need(isinstance(m, dict) and isinstance(m.get("currencies", []), list) and len(m.get("currencies", [])) <= ROW_MAX
              and isinstance(m.get("rows", []), list) and len(m.get("rows", [])) <= MROWS, "rs_data")
        for c in m.get("currencies", []):
            check_cur(c, ROW_MAX)
        for r in m.get("rows", []):
            check_row(r, with_cur=False)
            _need(isinstance(r.get("prices", {}), dict), "rs_data")
            for v in r.get("prices", {}).values():
                _need(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= MAX_PRICE, "rs_data")


def read_backup_zip(raw):
    """Open and fully validate an uploaded zip without touching disk. Returns (data, flags, exceptions)."""
    _need(zipfile.is_zipfile(io.BytesIO(raw)), "rs_zip")
    z = zipfile.ZipFile(io.BytesIO(raw))
    infos = [i for i in z.infolist() if not i.is_dir()]
    _need(len(infos) <= MAX_ZIP_ENTRIES and len({i.filename for i in infos}) == len(infos), "rs_zip")
    total = 0

    def take(info, limit, key, **kw):
        nonlocal total
        _need(info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), "rs_zip")
        with z.open(info) as fh:
            body = fh.read(limit + 1)  # bounded: never trust the size declared in the header
        _need(len(body) <= limit, key, **kw)
        total += len(body)
        _need(total <= MAX_TOTAL_BYTES, "rs_zip")
        return body

    data = exc = None
    flags_in = {}
    for i in infos:
        n = i.filename
        if n == "data.json":
            data = take(i, MAX_JSON_BYTES, "rs_zip")
        elif n == "token_exceptions.json":
            exc = take(i, MAX_JSON_BYTES, "rs_zip")
        elif n.startswith("flags/") and BACKUP_FLAG_RE.fullmatch(n[6:]):
            body = take(i, MAX_FLAG_BYTES, "rs_flag", name=n[6:])
            _need(body.startswith(b"\x89PNG\r\n\x1a\n"), "rs_flag", name=n[6:])
            flags_in[n[6:]] = body
        else:
            raise ValueError(T("rs_entry", name=n[:60]))
    _need(data is not None, "rs_nodata")
    try:
        d = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError(T("rs_data"))
    validate_backup_data(d)
    ids = set()
    if exc is not None:
        try:
            lst = json.loads(exc.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError(T("rs_data"))
        _need(isinstance(lst, list) and len(lst) <= MAX_CLIENTS and all(isinstance(x, str) and CID_RE.fullmatch(x) for x in lst), "rs_data")
        ids = set(lst)
    return d, flags_in, ids


@app.route("/admin/restore", methods=["POST"])
def admin_restore():
    if not auth_ok():
        return deny()
    if not hmac.compare_digest(request.form.get("csrf", ""), CSRF):
        return redirect(url_for("admin", error=T("csrf")))
    up = request.files.get("backup")
    if not up or not up.filename:
        return redirect(url_for("admin", error=T("rs_none")))
    try:
        d, flags_in, ids = read_backup_zip(up.read())
        d = _normalize(d)
    except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError, RecursionError):
        return redirect(url_for("admin", error=T("rs_fail", err=T("rs_zip"))))
    except ValueError as e:
        return redirect(url_for("admin", error=T("rs_fail", err=str(e))))
    with _lock:
        cur = load()
        # Flags the data refers to must exist (in the zip or already on disk), otherwise drop the reference.
        have = set(flags_in) | {n for n in os.listdir(FLAGS_DIR) if BACKUP_FLAG_RE.fullmatch(n)}

        def fix(c):
            if c.get("flag") and c["flag"] not in have:
                c["flag"] = None
        for r in d["rows"]:
            for c in r["currencies"]:
                fix(c)
        for c in (d.get("matrix") or {}).get("currencies", []):
            fix(c)
        try:
            if os.path.exists(DATA_FILE):
                shutil.copyfile(DATA_FILE, DATA_FILE + ".pre-restore")  # one step back if the restore was a mistake
            for n, body in flags_in.items():
                tmp = os.path.join(FLAGS_DIR, n + ".tmp")
                with open(tmp, "wb") as fh:
                    fh.write(body)
                os.replace(tmp, os.path.join(FLAGS_DIR, n))
            d["version"] = max(d["version"], cur["version"])  # save() adds 1: dashboards only accept increasing versions
            save(d)
            if ids or os.path.exists(EXC_FILE):
                with _exc_lock:
                    save_exceptions(ids)
        except OSError as e:
            print(f"ERROR: restore failed: {e}", file=sys.stderr)
            return redirect(url_for("admin", error=T("write_failed")))
    return redirect(url_for("admin", msg=T("rs_ok", v=d["version"])))


def parse_matrix(f, move=None):
    """Matrix form (m_* = shared currencies, mr{n}_* = rows) -> (matrix, None) or (None, error)."""
    defs, form_idx, seen = [], [], set()
    try:
        count = min(max(int(f.get("m_rows", "0")), 0), 200)
    except ValueError:
        return None, T("bad_form")
    for i in range(count + 1):  # +1 = the blank "add" slot
        code = re.sub(r"[^A-Za-z0-9]", "", f.get(f"m_code_{i}", "")).upper()[:MAX_CODE]
        if not code or f.get("remove") == f"m_{i}":
            continue
        if code in seen:
            return None, T("dup", code=code)
        seen.add(code)
        name = clean_text(f.get(f"m_name_{i}"), MAX_NAME)
        symbol = clean_text(f.get(f"m_symbol_{i}"), MAX_SYMBOL)
        if not name or symbol is None:
            return None, T("name_req", code=code, name=MAX_NAME, sym=MAX_SYMBOL)
        flag = f.get(f"m_flag_{i}") or None
        if flag and not re.fullmatch(r"[a-z0-9]+\.png", flag):
            flag = None
        up = request.files.get(f"m_upload_{i}")
        if up and up.filename:
            body = up.read(500_001)
            if not body.startswith(b"\x89PNG") or len(body) > 500_000:
                return None, T("flag_png", code=code)
            flag = f"{code.lower()}.png"
            with open(os.path.join(FLAGS_DIR, flag), "wb") as out:
                out.write(body)
        elif not flag:
            flag = flag_for(code)
        defs.append({"code": code, "name": name, "symbol": symbol, "flag": flag, "enabled": bool(f.get(f"m_enabled_{i}"))})
        form_idx.append(i)
    if not ROW_MIN <= len(defs) <= ROW_MAX:
        return None, T("matrix_range", a=ROW_MIN, b=ROW_MAX)
    rows = []
    for n in range(MROWS):
        p = f"mr{n}_"
        label = f"Row {n + 1}: "
        title = clean_text(f.get(p + "title"), MAX_TITLE)
        subtitle = clean_text(f.get(p + "subtitle"), MAX_SUBTITLE)
        enabled = bool(f.get(p + "enabled"))
        if title is None:
            return None, label + f"title too long (max {MAX_TITLE})"
        if subtitle is None:
            return None, label + f"subtitle too long (max {MAX_SUBTITLE})"
        if enabled and not title:
            return None, label + "title is required when the row is enabled"
        prices = {}
        for d_, i in zip(defs, form_idx):
            raw = (f.get(f"{p}price_{i}") or "").strip()
            price = parse_price(raw) if raw or enabled else 0  # a switched-off row may leave prices empty
            if price is None or (not raw and enabled):
                return None, label + f"{d_['code']}: invalid price (number 0..{MAX_PRICE:,}, up to 2 decimals)"
            prices[d_["code"]] = price
        rows.append({"enabled": enabled, "title": title, "subtitle": subtitle, "prices": prices})
    if move and move[0] in form_idx:
        k = form_idx.index(move[0])
        j = k - 1 if move[1] == "up" else k + 1
        if 0 <= j < len(defs):
            defs[k], defs[j] = defs[j], defs[k]  # prices are keyed by code: they follow their currency
    if sum(r["enabled"] for r in rows) < MROWS_MIN:
        return None, T("min_rows", n=MROWS_MIN)
    return {"currencies": defs, "rows": rows}, None


def parse_row(f, n, move=None):
    """Validate form fields r{n}_* -> (row, None) or (None, error message).
    move = (form index, "up"|"down") swaps that card with its neighbour."""
    p = f"r{n}_"
    title = clean_text(f.get(p + "title"), MAX_TITLE)
    subtitle = clean_text(f.get(p + "subtitle"), MAX_SUBTITLE)
    enabled = bool(f.get(p + "enabled"))
    if title is None:
        return None, T("title_long", n=MAX_TITLE)
    if subtitle is None:
        return None, T("sub_long", n=MAX_SUBTITLE)
    if enabled and not title:
        return None, T("title_req", n=MAX_TITLE)
    currencies, seen, form_idx = [], set(), []
    try:
        count = min(max(int(f.get(p + "rows", "0")), 0), 200)
    except ValueError:
        return None, T("bad_form")
    for i in range(count + 1):  # +1 = the blank "add" row
        code = re.sub(r"[^A-Za-z0-9]", "", f.get(f"{p}code_{i}", "")).upper()[:MAX_CODE]
        if not code or f.get("remove") == f"{p}{i}":
            continue
        if code in seen:
            return None, T("dup", code=code)
        seen.add(code)
        name = clean_text(f.get(f"{p}name_{i}"), MAX_NAME)
        symbol = clean_text(f.get(f"{p}symbol_{i}"), MAX_SYMBOL)
        price = parse_price(f.get(f"{p}price_{i}"))
        if not name or symbol is None:
            return None, T("name_req", code=code, name=MAX_NAME, sym=MAX_SYMBOL)
        if price is None:
            return None, T("bad_price", code=code, max=f"{MAX_PRICE:,}")
        flag = f.get(f"{p}flag_{i}") or None
        if flag and not re.fullmatch(r"[a-z0-9]+\.png", flag):
            flag = None
        up = request.files.get(f"{p}upload_{i}")
        if up and up.filename:
            body = up.read(500_001)
            if not body.startswith(b"\x89PNG") or len(body) > 500_000:
                return None, T("flag_png", code=code)
            flag = f"{code.lower()}.png"
            with open(os.path.join(FLAGS_DIR, flag), "wb") as out:
                out.write(body)
        elif not flag:
            flag = flag_for(code)
        currencies.append({"code": code, "name": name, "symbol": symbol, "price": price,
                           "flag": flag, "enabled": bool(f.get(f"{p}enabled_{i}"))})
        form_idx.append(i)
    if move and move[0] in form_idx:
        k = form_idx.index(move[0])
        j = k - 1 if move[1] == "up" else k + 1
        if 0 <= j < len(currencies):
            currencies[k], currencies[j] = currencies[j], currencies[k]
    if len(currencies) > ROW_MAX:
        return None, T("max_cur", n=ROW_MAX)
    if enabled and len(currencies) < ROW_MIN:
        return None, T("row_min_cur", n=ROW_MIN)
    return {"enabled": enabled, "title": title, "subtitle": subtitle, "currencies": currencies}, None


def watchdog():
    """Self-check /healthz; after 3 failures in a row exit so Docker (restart: unless-stopped) restarts us."""
    fails = 0
    while True:
        time.sleep(WATCHDOG_INTERVAL)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=5).read()
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            print(f"watchdog: health check failed ({fails}/3): {e}", file=sys.stderr, flush=True)
            if fails >= 3:
                os._exit(1)


def lan_ip():
    """Best-effort LAN address (UDP connect sends nothing); None if unknown."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


if __name__ == "__main__":
    ip = lan_ip()
    print(f"Currency server v{VERSION} listening on port {PORT}", flush=True)
    print(f"  admin:   http://localhost:{PORT}/admin" + (f"   or   http://{ip}:{PORT}/admin" if ip else ""), flush=True)
    print(f"  payload: http://localhost:{PORT}/api/payload" + (" (Bearer token required)" if API_TOKEN else ""), flush=True)
    print(f"  data:    {DATA_FILE}", flush=True)
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        from waitress import serve  # production server (in requirements.txt)
        serve(app, host="0.0.0.0", port=PORT, threads=8)
    except ImportError:  # e.g. an old ./run.sh venv without waitress
        app.run(host="0.0.0.0", port=PORT, threaded=True)
