"""MRPscan campaign monitor. Campaign data: local SQLite. Uploaded CSV data: Redis (removed after 30 days)
when REDIS_URL is set, else SQLite. Signups: MongoDB, read only."""
import csv, hmac, io, json, os, re, secrets, sqlite3, threading, time
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
try:
    from redis import Redis, RedisError
except ImportError:  # only needed when REDIS_URL is set
    Redis, RedisError = None, None

IST = timezone(timedelta(hours=5, minutes=30))
NUMS = ["audience", "sent", "delivered", "read_count", "clicked", "failed", "play", "appstore"]
LISTS = ["audience", "sent", "delivered", "read", "clicked", "failed"]
FIELD_OF = {"read": "read_count"}
# Only these fields are ever requested from MongoDB (no password or MPIN data).
PROJECTION = {"_id": 0, "phone": 1, "businessName": 1, "fullName": 1, "gstNumber": 1, "createdAt": 1}


def load_env_file(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    """Read KEY=VALUE lines from the .env next to this file, however the app is started (pm2, gunicorn, python).
    Settings already in the environment win. Values are taken as written, so '&' in MONGO_URI is safe here
    (a shell 'source .env' would cut MONGO_URI at the first '&')."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = (part.strip() for part in line.split("=", 1))
                key = key.removeprefix("export ").strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                if key and value and not os.environ.get(key):
                    os.environ[key] = value


load_env_file()


def env(name):
    value = os.environ.get(name, "")
    if len(value) < 10:
        raise SystemExit(f"Set {name} (at least 10 characters). See README.md")
    return value


app = Flask(__name__)
app.secret_key = env("SECRET_KEY")
PASSWORDS = {"admin": env("ADMIN_PASSWORD"), "viewer": env("VIEWER_PASSWORD")}
if PASSWORDS["admin"] == PASSWORDS["viewer"]:
    raise SystemExit("ADMIN_PASSWORD and VIEWER_PASSWORD must be different")
app.config.update(MAX_CONTENT_LENGTH=15 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
                  SESSION_COOKIE_SECURE=os.environ.get("LOCAL_HTTP") != "1")
DB_PATH = os.environ.get("DB_PATH", "monitor.db")
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS campaign(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sent_at TEXT NOT NULL,
  {', '.join(n + ' INTEGER' for n in NUMS)});
CREATE TABLE IF NOT EXISTS number(campaign_id INTEGER, kind TEXT, phone TEXT, PRIMARY KEY(campaign_id,kind,phone));
CREATE TABLE IF NOT EXISTS signup_import(phone TEXT PRIMARY KEY, business TEXT, person TEXT, gst TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS signup_meta(as_of TEXT);
CREATE TABLE IF NOT EXISTS list_meta(campaign_id INTEGER, kind TEXT, count INTEGER, uploaded TEXT,
  PRIMARY KEY(campaign_id,kind));
CREATE TABLE IF NOT EXISTS signup_saved(campaign_id INTEGER PRIMARY KEY, count INTEGER, saved TEXT);
"""
# With Redis, every uploaded CSV is removed by Redis itself this many days after upload.
# SQLite keeps each list's count and upload time (list_meta) and the last Signup count (signup_saved), so counts stay.
LIST_DAYS = 30
if os.environ.get("REDIS_URL") and Redis is None:
    raise SystemExit("REDIS_URL is set but the redis package is missing: pip install -r requirements.txt")
_redis = {"client": None, "moved": False, "tried": 0, "lock": threading.Lock()}
app.jinja_env.globals["list_days"] = LIST_DAYS if os.environ.get("REDIS_URL") else None


def redis_db():
    """Redis client when REDIS_URL is set, else None (then CSV data stays in SQLite and is never removed)."""
    url = os.environ.get("REDIS_URL")
    if not url:
        return None
    if _redis["client"] is None:
        _redis["client"] = Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5, health_check_interval=30)
    return _redis["client"]


def rkey(*parts):
    return "mrpscan-monitor:" + ":".join(str(p) for p in parts)


def redis_failed(exc, what):
    app.logger.error("Redis %s failed: %s", what, type(exc).__name__)  # never log the URL, it holds the password


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        move_to_redis(g.db)
    return g.db


def save_lists(con, cid, uploads):
    """Store uploaded number lists {kind: set}. Call inside 'with con:' so a Redis error also undoes the SQLite part."""
    if not uploads:
        return
    r, now = redis_db(), datetime.now(timezone.utc).isoformat()
    if r is not None:
        try:
            pipe = r.pipeline()
            for kind, phones in uploads.items():
                pipe.set(rkey("list", cid, kind), "\n".join(sorted(phones)), ex=LIST_DAYS * 86400)
            pipe.execute()
        except RedisError as exc:
            redis_failed(exc, "write")
            raise ValueError("Could not save the CSV files to Redis, so nothing was saved. Try again.")
    for kind, phones in uploads.items():
        con.execute("DELETE FROM number WHERE campaign_id=? AND kind=?", (cid, kind))
        if r is None:
            con.executemany("INSERT INTO number VALUES(?,?,?)", [(cid, kind, p) for p in phones])
        con.execute("INSERT OR REPLACE INTO list_meta VALUES(?,?,?,?)", (cid, kind, len(phones), now))


def save_signup_file(con, rows, as_of):
    """Store an uploaded signup file (used only without MongoDB). Call inside 'with con:'."""
    con.execute("DELETE FROM signup_import")
    con.execute("DELETE FROM signup_meta")
    r = redis_db()
    if r is not None:
        data = {"as_of": as_of.isoformat(), "rows": [{**x, "created": x["created"].isoformat()} for x in rows]}
        try:
            r.set(rkey("signups"), json.dumps(data), ex=LIST_DAYS * 86400)
        except RedisError as exc:
            redis_failed(exc, "write")
            raise ValueError("Could not save the file to Redis, so nothing was saved. Try again.")
        return
    con.execute("INSERT INTO signup_meta VALUES(?)", (as_of.isoformat(),))
    con.executemany("INSERT OR REPLACE INTO signup_import VALUES(?,?,?,?,?)",
                    [(x["phone"], x["business"], x["person"], x["gst"], x["created"].isoformat()) for x in rows])


def move_to_redis(con):
    """Once REDIS_URL is set, CSV data saved in SQLite earlier moves to Redis. Its 30 days start from the move.
    If Redis does not answer, it is tried again after 5 minutes."""
    if redis_db() is None or _redis["moved"] or time.time() - _redis["tried"] < 300:
        return
    with _redis["lock"]:
        if _redis["moved"]:
            return
        _redis["tried"] = time.time()
        try:
            old = {}
            for row in con.execute("SELECT campaign_id, kind, phone FROM number"):
                old.setdefault(row["campaign_id"], {}).setdefault(row["kind"], set()).add(row["phone"])
            with con:
                for cid, uploads in old.items():
                    save_lists(con, cid, uploads)
            rows = [{**dict(r), "created": to_utc(r["created"])} for r in con.execute("SELECT * FROM signup_import")]
            meta = con.execute("SELECT as_of FROM signup_meta").fetchone()
            if rows and meta:
                with con:
                    save_signup_file(con, rows, datetime.fromisoformat(meta["as_of"]))
            _redis["moved"] = True
        except ValueError:
            pass  # Redis error, already logged; SQLite was left as it was


def load_lists():
    """Returns (lists, info). lists: {campaign_id: {kind: set of numbers}} for lists that exist now.
    info: {campaign_id: {kind: {count, uploaded, expires, state}}} for every uploaded list. state is "ok",
    "removed" (Redis removed it after LIST_DAYS days) or "unreachable" (Redis did not answer)."""
    lists, info = {}, {}
    for row in db().execute("SELECT campaign_id, kind, phone FROM number"):
        lists.setdefault(row["campaign_id"], {}).setdefault(row["kind"], set()).add(row["phone"])
    meta = db().execute("SELECT * FROM list_meta").fetchall()
    in_redis = [m for m in meta if m["kind"] not in lists.get(m["campaign_id"], {})]
    values, missing, r = [None] * len(in_redis), "removed", redis_db()
    if r is None:
        missing = "unreachable"
    elif in_redis:
        try:
            values = r.mget([rkey("list", m["campaign_id"], m["kind"]) for m in in_redis])
        except RedisError as exc:
            redis_failed(exc, "read")
            missing = "unreachable"
    for m, value in zip(in_redis, values):
        uploaded = datetime.fromisoformat(m["uploaded"])
        if value is not None:
            lists.setdefault(m["campaign_id"], {})[m["kind"]] = set(value.decode().split())
        info.setdefault(m["campaign_id"], {})[m["kind"]] = {
            "count": m["count"], "uploaded": uploaded, "expires": uploaded + timedelta(days=LIST_DAYS),
            "state": "ok" if value is not None else missing}
    for m in meta:  # lists kept in SQLite (no Redis) are never removed
        if m["kind"] in lists.get(m["campaign_id"], {}) and m["kind"] not in info.get(m["campaign_id"], {}):
            info.setdefault(m["campaign_id"], {})[m["kind"]] = {
                "count": m["count"], "uploaded": datetime.fromisoformat(m["uploaded"]), "expires": None, "state": "ok"}
    return lists, info


@app.teardown_appcontext
def close_db(_):
    if "db" in g:
        g.db.close()


def phone10(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else None


def read_text(upload):
    raw = upload.read()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{upload.filename}: file must be a UTF-8 CSV (not Excel .xlsx)")


def parse_numbers(upload):
    reader = csv.DictReader(io.StringIO(read_text(upload)))
    cols = [c for c in (reader.fieldnames or []) if c and re.search("mobile|phone|number", c, re.I)]
    if not cols:
        raise ValueError(f"{upload.filename}: no 'Mobile Number' or 'phone' column")
    found = {p for p in (phone10(r[cols[0]]) for r in reader) if p}
    if not found:
        raise ValueError(f"{upload.filename}: no valid numbers (was it re-saved by Excel as 9.19E+11?)")
    return found


def to_utc(value):
    if isinstance(value, dict):  # Atlas JSON export: {"$date": ...}
        value = value.get("$date")
        if isinstance(value, dict):
            value = int(value["$numberLong"])
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("createdAt missing or unreadable")
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def signup_row(doc):
    return {"phone": phone10(doc.get("phone")), "business": doc.get("businessName") or "",
            "person": doc.get("fullName") or "", "gst": doc.get("gstNumber") or "",
            "created": to_utc(doc.get("createdAt"))}


_cache = {"at": 0, "rows": None}


def load_signups(force=False):
    """Returns (rows or None, source note). None means unknown, never shown as zero."""
    uri = os.environ.get("MONGO_URI")
    if not uri:
        r = redis_db()
        if r is not None:
            try:
                raw = r.get(rkey("signups"))
            except RedisError as exc:
                redis_failed(exc, "read")
                return None, "Redis connection failed"
            if raw is None:
                return None, f"no signup data (an uploaded file is removed after {LIST_DAYS} days)"
            data = json.loads(raw)
            rows, as_of = data["rows"], data["as_of"]
        else:
            rows = [dict(r) for r in db().execute("SELECT * FROM signup_import")]
            meta = db().execute("SELECT as_of FROM signup_meta").fetchone()
            if not rows or not meta:
                return None, "no signup data yet"
            as_of = meta["as_of"]
        g.as_of = datetime.fromisoformat(as_of)
        return [{**x, "created": to_utc(x["created"])} for x in rows], f"uploaded signup file, data till {fmt_ist(g.as_of)} IST"
    if not force and _cache["rows"] is not None and time.time() - _cache["at"] < 300:
        return _cache["rows"], "MongoDB (refreshes every 5 minutes)"
    try:
        from pymongo import MongoClient
        with MongoClient(uri, serverSelectionTimeoutMS=8000, tz_aware=True) as client:
            coll = client[os.environ.get("MONGO_DB", "pratham")][os.environ.get("MONGO_COLLECTION", "business_users")]
            rows, bad = [], 0
            for doc in coll.find({}, PROJECTION):
                try:
                    rows.append(signup_row(doc))
                except (ValueError, KeyError, TypeError):
                    bad += 1
    except Exception as exc:  # never leak the connection string
        app.logger.error("MongoDB read failed: %s", type(exc).__name__)
        return None, "MongoDB connection failed"
    _cache.update(at=time.time(), rows=rows)
    note = "MongoDB (refreshes every 5 minutes)"
    return rows, note + (f"; {bad} records skipped (no valid date)" if bad else "")


def report():
    signups, source = load_signups()
    camps = [dict(r) for r in db().execute("SELECT * FROM campaign ORDER BY sent_at, id")]
    all_lists, all_info = load_lists()
    saved = {r["campaign_id"]: r for r in db().execute("SELECT * FROM signup_saved")}
    for i, c in enumerate(camps):
        lists, info = all_lists.get(c["id"], {}), all_info.get(c["id"], {})
        # The uploaded CSV count wins (after Redis removes a list, the count saved at upload);
        # a typed number is only a fallback when no file was uploaded.
        for kind in LISTS:
            field = FIELD_OF.get(kind, kind)
            if kind in lists:
                c[field] = len(lists[kind])
            elif kind in info:
                c[field] = info[kind]["count"]
        start = datetime.fromisoformat(c["sent_at"])
        end = datetime.fromisoformat(camps[i + 1]["sent_at"]) if i + 1 < len(camps) else None
        c["start"], c["end"], c["files"] = start, end, {k: len(v) for k, v in lists.items()}
        c["lists"] = {k: sorted(v) for k, v in lists.items()}
        c["list_info"] = info
        total_info = info.get("audience")
        c["no_total"] = ("Not uploaded" if total_info is None else
                         "List removed" if total_info["state"] == "removed" else "Redis error")
        c["downloads"] = None if c["play"] is None or c["appstore"] is None else c["play"] + c["appstore"]
        c["signup_list"], c["signup"], c["signup_all"], c["signup_all_list"] = [], None, None, []
        c["partial_till"], c["signup_saved_at"] = None, None
        as_of = g.get("as_of")  # a window that begins after the export is unknown, not zero
        if signups is not None and (as_of is None or start < as_of):
            period = [s for s in signups if s["created"] >= start and (end is None or s["created"] < end)]
            c["signup_all"] = len(period)
            # Everyone who signed up in this window, with whether the number is in the Total list (None = no list).
            # New dicts: the signup rows are shared between campaigns and the cache.
            total = lists.get("audience")
            c["signup_all_list"] = [{**s, "in_list": None if total is None else s["phone"] in total}
                                    for s in sorted(period, key=lambda s: s["created"])]
            if as_of is not None and (end is None or end > as_of):
                c["partial_till"] = as_of  # the export does not cover the whole window
            if "audience" in lists:
                c["signup_list"] = sorted((s for s in period if s["phone"] in lists["audience"]),
                                          key=lambda s: s["created"])
                c["signup"] = len(c["signup_list"])
                if c["id"] not in saved or saved[c["id"]]["count"] != c["signup"]:
                    with db() as con:  # kept for when Redis removes the Total list
                        con.execute("INSERT OR REPLACE INTO signup_saved VALUES(?,?,?)",
                                    (c["id"], c["signup"], datetime.now(timezone.utc).isoformat()))
        if c["signup"] is None and total_info is not None and "audience" not in lists and c["id"] in saved:
            # The Total list is gone (removed after LIST_DAYS days, or Redis down): show the last Signup count.
            c["signup"] = saved[c["id"]]["count"]
            c["signup_saved_at"] = datetime.fromisoformat(saved[c["id"]]["saved"])
    return camps[::-1], source


@app.template_filter("n")
def fmt_number(value):
    return "Not available" if value is None else f"{value:,}"


@app.template_filter("ist")
def fmt_ist(value):
    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


@app.template_filter("pct")
def fmt_pct(part, whole):
    return "" if part is None or not whole else f"{part * 100 / whole:.1f}%"


def csrf_token():
    session.setdefault("csrf", secrets.token_hex(16))
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    if request.method == "POST" and not hmac.compare_digest(
            request.form.get("csrf", "").encode(), session.get("csrf", "-").encode()):
        abort(400)


@app.after_request
def headers(resp):
    if request.endpoint != "static":
        resp.headers["Cache-Control"] = "no-store"
    local_demo = os.environ.get("LOCAL_NO_AUTH") == "1"  # /phone frames the app, local demo only
    resp.headers.update({"X-Frame-Options": "SAMEORIGIN" if local_demo else "DENY","X-Content-Type-Options": "nosniff",
                         "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"})
    return resp


def need(role=None):
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            # Local demo only: LOCAL_NO_AUTH=1 skips login, and only for requests from this computer.
            if os.environ.get("LOCAL_NO_AUTH") == "1" and request.remote_addr == "127.0.0.1":
                session["role"] = os.environ.get("LOCAL_ROLE", "admin")
            if "role" not in session:
                return redirect(url_for("login"))
            if role and session["role"] != role:
                abort(403)
            return fn(*a, **kw)
        return inner
    return deco


_fails = []


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        now = time.time()
        _fails[:] = [t for t in _fails if now - t < 600]
        if len(_fails) >= 10:
            flash("Too many wrong attempts. Try again after 10 minutes.")
        else:
            given = request.form.get("password", "").encode()
            for role, password in PASSWORDS.items():
                if hmac.compare_digest(given, password.encode()):
                    session.clear()
                    session.permanent, session["role"] = True, role
                    return redirect(url_for("home"))
            _fails.append(now)
            flash("Wrong password.")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@need()
def home():
    camps, source = report()
    return render_template("home.html", camps=camps, source=source)


@app.get("/campaign/<int:cid>")
@need()
def campaign(cid):
    camps, source = report()
    c = next((c for c in camps if c["id"] == cid), None) or abort(404)
    a, b = request.args.get("a", "sent"), request.args.get("b", "delivered")
    return render_template("campaign.html", c=c, source=source, a=a, b=b, cmp=compare(c, a, b),
                           choices=CMP_LABELS)


CMP_LABELS = {"audience": "Total", "sent": "Sent", "delivered": "Delivered", "read": "Read",
              "clicked": "Clicked", "signup": "Signup"}  # Failed is tracked but hidden (in the campaign CSV only)
CMP_COUNT = {"audience": "audience", "sent": "sent", "delivered": "delivered", "read": "read_count",
             "clicked": "clicked", "failed": "failed", "signup": "signup"}


def compare(c, a, b):
    """Numbers in list A that are not in list B. Falls back to plain count difference when a list is missing."""
    if a not in CMP_LABELS or b not in CMP_LABELS:
        abort(400)
    sets = {k: set(v) for k, v in c["lists"].items()}
    live = c["signup"] is not None and c["signup_saved_at"] is None  # a saved count has no names behind it
    sets["signup"] = {s["phone"] for s in c["signup_list"]} if live else None
    who = {s["phone"]: s for s in c["signup_list"]}
    va, vb = c[CMP_COUNT[a]], c[CMP_COUNT[b]]
    count = None if va is None or vb is None else va - vb
    sa, sb = sets.get(a), sets.get(b)
    if sa is None or sb is None:
        return {"count": count, "rows": None}
    rows = [{"phone": p, "business": who.get(p, {}).get("business", ""), "person": who.get(p, {}).get("person", "")}
            for p in sorted(sa - sb)]
    return {"count": count, "rows": rows}


@app.get("/campaign/<int:cid>/compare.csv")
@need()
def compare_export(cid):
    camps, _ = report()
    c = next((c for c in camps if c["id"] == cid), None) or abort(404)
    a, b = request.args.get("a", ""), request.args.get("b", "")
    res = compare(c, a, b)
    if res["rows"] is None:
        abort(404)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["#", "Number"])
    for i, r in enumerate(res["rows"], 1):
        w.writerow([i, r["phone"]])
    name = f"{CMP_LABELS[a]}_minus_{CMP_LABELS[b]}"
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=mrpscan_{cid}_{name}.csv"})


@app.route("/new", methods=["GET", "POST"])
@app.route("/campaign/<int:cid>/edit", methods=["GET", "POST"])
@need("admin")
def edit(cid=None):
    row = db().execute("SELECT * FROM campaign WHERE id=?", (cid,)).fetchone() if cid else None
    if cid and row is None:
        abort(404)
    if request.method == "POST":
        try:
            name = request.form["name"].strip()
            if not name:
                raise ValueError("Campaign name is required")
            sent_at = datetime.fromisoformat(request.form["sent_at"]).replace(tzinfo=IST).astimezone(timezone.utc)
            values = []
            for field in NUMS:
                text = request.form.get(field, "").replace(",", "").strip()
                if text and not re.fullmatch(r"\d{1,9}", text):
                    raise ValueError(f"{field}: enter a whole number or leave it blank")
                values.append(int(text) if text else None)
            uploads = {k: parse_numbers(f) for k in LISTS
                       if (f := request.files.get("file_" + k)) and f.filename}
            cols = ["name", "sent_at", *NUMS]
            data = [name, sent_at.isoformat(), *values]
            with db() as con:
                if cid:
                    con.execute(f"UPDATE campaign SET {','.join(c + '=?' for c in cols)} WHERE id=?", [*data, cid])
                    new_id = cid
                else:
                    new_id = con.execute(f"INSERT INTO campaign({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                                         data).lastrowid
                save_lists(con, new_id, uploads)
            flash("Saved." + (f" CSV files are removed automatically after {LIST_DAYS} days; counts stay."
                              if uploads and redis_db() is not None else ""))
            return redirect(url_for("campaign", cid=new_id))
        except ValueError as exc:
            flash(str(exc))
    sent_local = datetime.fromisoformat(row["sent_at"]).astimezone(IST).strftime("%Y-%m-%dT%H:%M") if row else ""
    form = dict(row) if row else {}
    form["sent_at"] = sent_local
    if request.method == "POST":
        form.update(request.form)
    return render_template("edit.html", form=form, cid=cid, lists=LISTS)


@app.post("/campaign/<int:cid>/delete")
@need("admin")
def delete(cid):
    if request.form.get("confirm") != "yes":
        flash("Tick the box to confirm delete.")
        return redirect(url_for("edit", cid=cid))
    with db() as con:
        for table in ("number", "list_meta", "signup_saved"):
            con.execute(f"DELETE FROM {table} WHERE campaign_id=?", (cid,))
        con.execute("DELETE FROM campaign WHERE id=?", (cid,))
    r = redis_db()
    if r is not None:
        try:
            r.delete(*(rkey("list", cid, k) for k in LISTS))
        except RedisError as exc:  # not shown any more; Redis removes them within LIST_DAYS days anyway
            redis_failed(exc, "delete")
    flash("Campaign deleted.")
    return redirect(url_for("home"))


@app.route("/signups", methods=["GET", "POST"])
@need("admin")
def signups():
    """Manual fallback used only while MONGO_URI is not configured."""
    if request.method == "POST":
        try:
            upload = request.files.get("file")
            if not upload or not upload.filename:
                raise ValueError("Choose a file")
            text = read_text(upload)
            docs = json.loads(text) if text.lstrip().startswith("[") else list(csv.DictReader(io.StringIO(text)))
            rows = [signup_row(d) for d in docs]
            rows = [r for r in rows if r["phone"]]
            if not rows:
                raise ValueError("No rows with phone and createdAt")
            as_of = datetime.fromisoformat(request.form["as_of"]).replace(tzinfo=IST).astimezone(timezone.utc)
            with db() as con:
                save_signup_file(con, rows, as_of)
            flash(f"{len(rows)} signup records loaded." + (f" The file is removed automatically after {LIST_DAYS} days."
                                                           if redis_db() is not None else ""))
            return redirect(url_for("home"))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            flash(f"Could not load: {exc}")
    return render_template("signups.html", mongo=bool(os.environ.get("MONGO_URI")))


@app.get("/campaign/<int:cid>/export.csv")
@need()
def campaign_export(cid):
    camps, _ = report()
    c = next((c for c in camps if c["id"] == cid), None) or abort(404)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Campaign", safe_cell(c["name"])])
    w.writerow(["Sent on (IST)", fmt_ist(c["start"])])
    for label, v in [("Total", c["audience"]), ("Sent", c["sent"]), ("Delivered", c["delivered"]),
                     ("Read", c["read_count"]), ("Clicked", c["clicked"]), ("Failed", c["failed"]),
                     ("Signup (campaign list)", c["signup"])]:
        w.writerow([label, "Not available" if v is None else v])
    if c["signup_saved_at"]:
        w.writerow(["", f"Signup is the last count, saved {fmt_ist(c['signup_saved_at'])} IST (Total list: {c['no_total']})"])
    w.writerow([])
    w.writerow(["Signups", "Business", "Name", "Number", "GST", "Signed up (IST)"])
    for s in c["signup_list"]:
        w.writerow(["", *(safe_cell(x) for x in (s["business"], s["person"], s["phone"], s["gst"])), fmt_ist(s["created"])])
    w.writerow([])
    w.writerow(["All signups in period", "Not available" if c["signup_all"] is None else c["signup_all"]])
    if c["signup_all_list"]:
        w.writerow(["", "Business", "Name", "Number", "GST", "Signed up (IST)", "In Total list"])
        for s in c["signup_all_list"]:
            w.writerow(["", *(safe_cell(x) for x in (s["business"], s["person"], s["phone"], s["gst"])), fmt_ist(s["created"]),
                        c["no_total"] if s["in_list"] is None else ("Yes" if s["in_list"] else "No")])
    for kind, label in [("audience", "Total"), ("sent", "Sent"), ("delivered", "Delivered"), ("read", "Read"),
                        ("clicked", "Clicked"), ("failed", "Failed")]:
        if c["lists"].get(kind):
            w.writerow([])
            w.writerow([f"{label} list ({len(c['lists'][kind])})"])
            w.writerows([p] for p in c["lists"][kind])
    name = re.sub(r"[^A-Za-z0-9]+", "_", c["name"]).strip("_") or "campaign"
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=mrpscan_{name}.csv"})


DELAY_BUCKETS = [("Within 1 hour", 1), ("1 to 24 hours", 24), ("1 to 3 days", 72), ("After 3 days", None)]


@app.get("/insights")
@need()
def insights():
    camps, _ = report()
    for c in camps:
        c["delay"] = None
        if c["signup"] is not None and c["signup_saved_at"] is None:  # a saved count has no sign-up times
            c["delay"] = [0] * len(DELAY_BUCKETS)
            for s in c["signup_list"]:
                hours = (s["created"] - c["start"]).total_seconds() / 3600
                c["delay"][next(i for i, (_, top) in enumerate(DELAY_BUCKETS) if top is None or hours < top)] += 1
    best = {}
    for key in ("delivered", "read_count", "clicked", "signup"):
        rated = [(c[key] / c["audience"], c["id"]) for c in camps if c[key] is not None and c["audience"]]
        best[key] = max(rated)[1] if len(rated) > 1 else None
    known = [c["delay"] for c in camps if c["delay"] is not None]
    total = [sum(col) for col in zip(*known)] if known else None
    return render_template("insights.html", camps=camps, best=best, total=total,
                           buckets=[label for label, _ in DELAY_BUCKETS])


@app.get("/phone")
def phone():
    """Local demo: shows the app inside a phone frame."""
    if os.environ.get("LOCAL_NO_AUTH") != "1":
        abort(404)
    return render_template("phone.html")


@app.post("/refresh")
@need()
def refresh():
    load_signups(force=True)
    return redirect(url_for("home"))


def safe_cell(v):  # stop spreadsheet formula injection
    return "'" + v if isinstance(v, str) and v and v[0] in "=+-@\t\r" else v


@app.get("/export.csv")
@need()
def export():
    camps, _ = report()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Campaign", "Sent on (IST)", "Total", "Sent", "Delivered", "Read", "Clicked", "Failed",
                "Download (store total)", "Signup (from campaign list)"])
    for c in camps[::-1]:
        values = [c["name"], fmt_ist(c["start"]), c["audience"], c["sent"], c["delivered"], c["read_count"],
                  c["clicked"], c["failed"], c["downloads"], c["signup"]]
        if c["partial_till"] and c["signup"] is not None:
            values[-1] = f"{c['signup']} (data till {fmt_ist(c['partial_till'])} IST)"
        w.writerow(["Not available" if v is None else safe_cell(v) for v in values])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=mrpscan_campaigns.csv"})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)))
