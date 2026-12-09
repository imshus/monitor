"""MRPscan campaign monitor. Campaign data: local SQLite; uploaded CSV number lists are deleted 30 days after
upload (counts stay). Signups: MongoDB, read only."""
import csv, hmac, io, json, os, re, secrets, sqlite3, threading, time
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for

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
CREATE TABLE IF NOT EXISTS label(key TEXT PRIMARY KEY, name TEXT NOT NULL);
"""
# Uploaded number lists (and a signup file) are deleted this many days after upload.
# list_meta keeps each list's count and upload time and signup_saved the last Signup count, so the counts stay.
LIST_DAYS = 30
# Display names. An admin can rename them on the Names page; an empty name goes back to the default.
DEFAULT_NAMES = {"audience": "Total", "sent": "Sent", "delivered": "Delivered", "read": "Read", "clicked": "Clicked",
                 "failed": "Failed", "signup": "Register", "signup_all": "All registrations"}
app.jinja_env.globals.update(list_days=LIST_DAYS, list_fields={k: FIELD_OF.get(k, k) for k in LISTS})
_expired = {"at": 0, "lock": threading.Lock()}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        if time.time() - _expired["at"] > 600:  # first request, then at most every 10 minutes; one thread at a time
            with _expired["lock"]:
                if time.time() - _expired["at"] > 600:
                    if "uploaded" not in [c["name"] for c in g.db.execute("PRAGMA table_info(signup_meta)")]:
                        g.db.execute("ALTER TABLE signup_meta ADD COLUMN uploaded TEXT")  # older databases
                    delete_old_files(g.db)
                    _expired["at"] = time.time()
    return g.db


def delete_old_files(con):
    """Delete number lists and the signup file LIST_DAYS days after upload. Counts in list_meta stay.
    Data saved before upload times were kept gets its LIST_DAYS days from the first run of this."""
    now = now_iso()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LIST_DAYS)).isoformat(timespec="seconds")
    with con:
        con.execute("""INSERT INTO list_meta SELECT n.campaign_id, n.kind, COUNT(*), ? FROM number n
                       WHERE NOT EXISTS (SELECT 1 FROM list_meta m WHERE m.campaign_id=n.campaign_id AND m.kind=n.kind)
                       GROUP BY n.campaign_id, n.kind""", (now,))
        con.execute("""DELETE FROM number WHERE EXISTS (SELECT 1 FROM list_meta m WHERE m.campaign_id=number.campaign_id
                       AND m.kind=number.kind AND m.uploaded < ?)""", (cutoff,))
        con.execute("UPDATE signup_meta SET uploaded=? WHERE uploaded IS NULL", (now,))
        if con.execute("SELECT 1 FROM signup_meta WHERE uploaded < ?", (cutoff,)).fetchone():
            con.execute("DELETE FROM signup_import")
            con.execute("DELETE FROM signup_meta")


def save_lists(con, cid, uploads):
    """Store uploaded number lists {kind: set}; a new list replaces the old one and starts its LIST_DAYS again."""
    for kind, phones in uploads.items():
        con.execute("DELETE FROM number WHERE campaign_id=? AND kind=?", (cid, kind))
        con.executemany("INSERT INTO number VALUES(?,?,?)", [(cid, kind, p) for p in phones])
        con.execute("INSERT OR REPLACE INTO list_meta VALUES(?,?,?,?)", (cid, kind, len(phones), now_iso()))


def save_signup_file(con, rows, as_of):
    """Store an uploaded signup file (used only without MongoDB). It replaces the earlier one."""
    con.execute("DELETE FROM signup_import")
    con.execute("DELETE FROM signup_meta")
    con.execute("INSERT INTO signup_meta(as_of, uploaded) VALUES(?,?)", (as_of.isoformat(), now_iso()))
    con.executemany("INSERT OR REPLACE INTO signup_import VALUES(?,?,?,?,?)",
                    [(x["phone"], x["business"], x["person"], x["gst"], x["created"].isoformat()) for x in rows])


def load_lists():
    """Returns (lists, info). lists: {campaign_id: {kind: set of numbers}} for lists that exist now.
    info: {campaign_id: {kind: {count, uploaded, expires, state}}} for every uploaded list;
    state is "ok", or "removed" once the list was deleted LIST_DAYS days after upload."""
    lists, info = {}, {}
    for row in db().execute("SELECT campaign_id, kind, phone FROM number"):
        lists.setdefault(row["campaign_id"], {}).setdefault(row["kind"], set()).add(row["phone"])
    for m in db().execute("SELECT * FROM list_meta"):
        uploaded = datetime.fromisoformat(m["uploaded"])
        info.setdefault(m["campaign_id"], {})[m["kind"]] = {
            "count": m["count"], "uploaded": uploaded, "expires": uploaded + timedelta(days=LIST_DAYS),
            "state": "ok" if m["kind"] in lists.get(m["campaign_id"], {}) else "removed"}
    return lists, info


def list_status(cid):
    """What each list of one campaign holds now: {kind: {"source": "csv", count, uploaded, state}} for a CSV
    (state "removed" once its numbers were deleted after LIST_DAYS days), or {"source": "typed", count}."""
    if not cid:
        return {}
    out = {}
    for m in db().execute("""SELECT kind, count, uploaded, EXISTS(SELECT 1 FROM number n WHERE n.campaign_id=m.campaign_id
                             AND n.kind=m.kind) AS has FROM list_meta m WHERE campaign_id=?""", (cid,)):
        out[m["kind"]] = {"source": "csv", "count": m["count"], "uploaded": datetime.fromisoformat(m["uploaded"]),
                          "state": "ok" if m["has"] else "removed"}
    row = db().execute("SELECT * FROM campaign WHERE id=?", (cid,)).fetchone()
    for kind in LISTS:
        if kind not in out and row and row[FIELD_OF.get(kind, kind)] is not None:
            out[kind] = {"source": "typed", "count": row[FIELD_OF.get(kind, kind)]}
    return out


def names():
    """Current display names (defaults plus what was renamed on the Names page)."""
    if "names" not in g:
        g.names = {**DEFAULT_NAMES, **{r["key"]: r["name"] for r in db().execute("SELECT key, name FROM label")
                                       if r["key"] in DEFAULT_NAMES}}
    return g.names


@app.context_processor
def inject_names():
    n = names()
    return {"names": n, "labels": {k: n[k] for k in LISTS}}


@app.teardown_appcontext
def close_db(_):
    if "db" in g:
        g.db.close()


def phone10(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else None


def read_text(upload):
    """File text, whatever Excel or AiSensy saved it as. Numbers are plain digits, so a wrong guess for other
    characters (names) does not matter."""
    raw = upload.read()
    if not raw.strip():
        raise ValueError(f"{upload.filename}: empty file")
    if raw[:4] in (b"PK\x03\x04", b"\xd0\xcf\x11\xe0"):
        raise ValueError(f"{upload.filename}: Excel file. Save it as CSV UTF-8 and upload again")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def csv_rows(text):
    """Rows of a CSV saved with , ; tab or | between columns. Blank rows are dropped."""
    try:
        dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]


PHONE_HEADER = re.compile(r"mobile|phone|number|contact|whatsapp|msisdn", re.I)
LOOKS_LIKE_PHONE = re.compile(r"\+?[\d\s\-().]{10,20}")
EXCEL_E = re.compile(r"\d(\.\d+)?E\+?\d+", re.I)


def as_phone(cell):
    """10-digit number from a phone-looking cell (+91 98140 12345, 919814012345, 09814012345), else None.
    Dates and long IDs are not taken for phone numbers."""
    cell = (cell or "").strip()
    digits = re.sub(r"\D", "", cell)
    return digits[-10:] if LOOKS_LIKE_PHONE.fullmatch(cell) and 10 <= len(digits) <= 13 else None


def phone_column(rows, filename):
    """Index of the column holding the most phone numbers (a header like 'Mobile Number' wins a tie),
    so other columns and a missing header do not matter."""
    best, best_key = None, (0, False)
    for i in range(max(len(r) for r in rows)):
        hits = sum(1 for r in rows if i < len(r) and as_phone(r[i]))
        key = (hits, bool(i < len(rows[0]) and PHONE_HEADER.search(rows[0][i])))
        if hits and key > best_key:
            best, best_key = i, key
    if best is None:
        if any(EXCEL_E.fullmatch(c.strip()) for r in rows for c in r):
            raise ValueError(f"{filename}: Excel changed the numbers to 9.19E+11. Download the file again")
        raise ValueError(f"{filename}: no phone numbers found")
    return best


def parse_numbers(upload):
    """Numbers of one list file (Total, Sent, Delivered ...), exactly as in the file. The phone column is found
    by itself, so other columns, a missing header, +91 or a leading 0 do not matter."""
    rows = csv_rows(read_text(upload))
    if not rows:
        raise ValueError(f"{upload.filename}: empty file")
    p = phone_column(rows, upload.filename)
    has_header = not (p < len(rows[0]) and as_phone(rows[0][p]))
    data = rows[1:] if has_header else rows
    phones = [as_phone(r[p]) if p < len(r) else None for r in data]
    return {"phones": {x for x in phones if x}, "rows": len(data), "skipped": phones.count(None),
            "column": rows[0][p].strip() if has_header else "", "file": upload.filename}


def many(n, word):
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def read_lists():
    """The list files sent with the form, one box per list (file_audience, file_sent ...).
    Returns ({kind: parsed file}, [problems]). A file with a problem is not saved; the others are."""
    results, problems = {}, []
    for kind in LISTS:
        f = request.files.get("file_" + kind)
        if f and f.filename:
            try:
                results[kind] = parse_numbers(f)
            except ValueError as exc:
                problems.append(f"{names()[kind]} not saved: {exc}.")
    return results, problems


def save_files(con, cid, results):
    """Save the uploaded lists. Each list replaces only the same list of the campaign; the others stay."""
    save_lists(con, cid, {k: r["phones"] for k, r in results.items()})


def describe_lists(results):
    """One short line: the count of each saved list."""
    return "Saved: " + " · ".join(f"{names()[k]} {len(results[k]['phones']):,}" for k in LISTS if k in results)


SIGNUP_COLS = {"phone": r"^(phone|mobile)", "createdAt": r"^created", "businessName": r"business",
               "fullName": r"full.?name|^name$", "gstNumber": r"gst"}


def parse_signup_file(upload):
    """Signup rows from a CSV or JSON export of business_users. Rows without a phone number or a readable
    createdAt are skipped and counted. Returns (rows, skipped)."""
    text = read_text(upload)
    if text.lstrip().startswith("["):
        try:
            docs = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError(f"{upload.filename}: the JSON in this file is broken")
        docs = [d for d in docs if isinstance(d, dict)]
    else:
        rows = csv_rows(text)
        docs = [dict(zip((h.strip() for h in rows[0]), r)) for r in rows[1:]] if rows else []
    keys = {k for d in docs for k in d}
    col = {name: next((k for k in sorted(keys) if re.search(p, k, re.I)), None) for name, p in SIGNUP_COLS.items()}
    if not col["createdAt"]:
        if col["phone"] or any(as_phone(str(v)) for d in docs[:20] for v in d.values()):
            raise ValueError(f"{upload.filename} has phone numbers but no createdAt (sign-up time) column, so it is "
                             "not a signup export. If it is an AiSensy list, upload it in the list boxes above")
        raise ValueError(f"{upload.filename}: needs phone and createdAt columns. "
                         f"Columns in the file: {', '.join(sorted(keys)[:8]) or 'none'}")
    if not col["phone"]:
        raise ValueError(f"{upload.filename}: no phone column. Columns in the file: {', '.join(sorted(keys)[:8])}")
    out, skipped = [], 0
    for d in docs:
        try:
            row = {"phone": phone10(d.get(col["phone"])), "created": to_utc(d.get(col["createdAt"]))}
        except (ValueError, KeyError, TypeError, OverflowError):
            row = {"phone": None}
        if not row["phone"]:
            skipped += 1
            continue
        for key, name in (("business", "businessName"), ("person", "fullName"), ("gst", "gstNumber")):
            row[key] = str(d.get(col[name]) or "").strip() if col[name] else ""
        out.append(row)
    if not out:
        raise ValueError(f"{upload.filename}: no row has both a phone number and a readable createdAt "
                         "(like 2026-12-07T09:56:00Z)")
    return out, skipped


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
        rows = [{**dict(r), "created": to_utc(r["created"])} for r in db().execute("SELECT * FROM signup_import")]
        meta = db().execute("SELECT as_of FROM signup_meta").fetchone()
        if not rows or not meta:
            return None, "no signup data yet"
        g.as_of = datetime.fromisoformat(meta["as_of"])
        return rows, f"uploaded signup file, data till {fmt_ist(g.as_of)} IST"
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


def matched(signups, phones):
    """MongoDB accounts whose number is in phones, one per number (the first account made), newest first."""
    first, phones = {}, set(phones)
    for s in signups:
        if s["phone"] in phones and (s["phone"] not in first or s["created"] < first[s["phone"]]["created"]):
            first[s["phone"]] = s
    return sorted(first.values(), key=lambda s: s["created"], reverse=True)


def report():
    signups, source = load_signups()
    camps = [dict(r) for r in db().execute("SELECT * FROM campaign ORDER BY sent_at, id")]
    all_lists, all_info = load_lists()
    saved = {r["campaign_id"]: r for r in db().execute("SELECT * FROM signup_saved")}
    for i, c in enumerate(camps):
        lists, info = all_lists.get(c["id"], {}), all_info.get(c["id"], {})
        # The uploaded CSV count wins (once the list is deleted after LIST_DAYS days, the count saved at upload);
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
        c["no_total"] = "Not uploaded" if total_info is None else "List removed"
        c["downloads"] = None if c["play"] is None or c["appstore"] is None else c["play"] + c["appstore"]
        c["signup_list"], c["signup"], c["signup_all"], c["signup_all_list"] = [], None, None, []
        c["partial_till"], c["signup_saved_at"], c["signup_after"] = None, None, None
        if signups is not None and "audience" in lists:
            # Signup: every number of the Total list that has an account in MongoDB, whenever it was made.
            # after_send tells whether the account was made after this campaign was sent.
            c["signup_list"] = [{**s, "after_send": s["created"] >= start}
                                for s in matched(signups, lists["audience"])]
            c["signup"] = len(c["signup_list"])
            c["signup_after"] = sum(1 for s in c["signup_list"] if s["after_send"])
            if c["id"] not in saved or saved[c["id"]]["count"] != c["signup"]:
                with db() as con:  # kept for when the Total list is deleted after LIST_DAYS days
                    con.execute("INSERT OR REPLACE INTO signup_saved VALUES(?,?,?)",
                                (c["id"], c["signup"], datetime.now(timezone.utc).isoformat()))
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
        if c["signup"] is None and total_info is not None and "audience" not in lists and c["id"] in saved:
            # The Total list was deleted after LIST_DAYS days: show the last Signup count worked out with it.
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
                           choices={k: names()[k] for k in CMP_KEYS})


CMP_KEYS = ["audience", "sent", "delivered", "read", "clicked", "signup"]  # Failed is in the CSV downloads only
CMP_COUNT = {"audience": "audience", "sent": "sent", "delivered": "delivered", "read": "read_count",
             "clicked": "clicked", "failed": "failed", "signup": "signup"}


def compare(c, a, b):
    """Numbers in list A that are not in list B, worked out number by number, so the count is exact.
    Each row says which other lists the number is in, and the account details if it signed up.
    When a list is missing only the two counts are known: their difference is given and marked as an estimate."""
    if a not in CMP_KEYS or b not in CMP_KEYS:
        abort(400)
    sets = {k: set(v) for k, v in c["lists"].items()}
    live = c["signup"] is not None and c["signup_saved_at"] is None  # a saved count has no names behind it
    sets["signup"] = {s["phone"] for s in c["signup_list"]} if live else None
    who = {s["phone"]: s for s in c["signup_list"]}
    va, vb = c[CMP_COUNT[a]], c[CMP_COUNT[b]]
    sa, sb = sets.get(a), sets.get(b)
    if sa is None or sb is None:
        return {"count": None if va is None or vb is None else va - vb, "exact": False, "rows": None, "na": va, "nb": vb}
    n = names()
    others = [k for k in [*LISTS, "signup"] if k != a and sets.get(k) is not None]
    rows = [{"phone": p, "business": who.get(p, {}).get("business", ""), "person": who.get(p, {}).get("person", ""),
             "also": ", ".join(n[k] for k in others if p in sets[k])} for p in sorted(sa - sb)]
    return {"count": len(rows), "exact": True, "rows": rows, "na": len(sa), "nb": len(sb),
            "both": len(sa & sb), "only_b": len(sb - sa)}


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
    w.writerow(["#", "Number", "Business", "Name", "Also in"])
    for i, r in enumerate(res["rows"], 1):
        w.writerow([i, r["phone"], *(safe_cell(x) for x in (r["business"], r["person"])), r["also"]])
    return csv_file(out, f"{cid}_{names()[a]}_minus_{names()[b]}")


def csv_file(out, name):
    """CSV download with a BOM (Excel shows Hindi and the rupee sign right) and a safe file name."""
    name = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "data"
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=mrpscan_{name}.csv"})


@app.get("/campaign/<int:cid>/list/<kind>.csv")
@need()
def list_export(cid, kind):
    """One list of a campaign as CSV: a number list, or Register / All registrations with the account details."""
    camps, _ = report()
    c = next((c for c in camps if c["id"] == cid), None) or abort(404)
    n = names()
    out = io.StringIO()
    w = csv.writer(out)
    if kind in LISTS:
        if not c["lists"].get(kind):
            abort(404)
        who = {s["phone"]: s for s in c["signup_list"]}
        w.writerow(["#", "Number", n["signup"], "Business", "Name"])
        for i, p in enumerate(c["lists"][kind], 1):
            s = who.get(p)
            w.writerow([i, p, "Yes" if s else "", *(safe_cell(s[x]) if s else "" for x in ("business", "person"))])
    elif kind in ("signup", "signup_all"):
        rows = c["signup_list"] if kind == "signup" else c["signup_all_list"]
        if c[kind] is None:
            abort(404)
        last = "After send" if kind == "signup" else f"In {n['audience']}"
        w.writerow(["#", "Business", "Name", "Number", "GST", f"{n['signup']} time (IST)", last])
        for i, s in enumerate(rows, 1):
            flag = s["after_send"] if kind == "signup" else s["in_list"]
            w.writerow([i, *(safe_cell(s[x]) for x in ("business", "person", "phone", "gst")), fmt_ist(s["created"]),
                        "" if flag is None else ("Yes" if flag else "No")])
    else:
        abort(404)
    return csv_file(out, f"{c['name']}_{n[kind]}")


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
            results, problems = read_lists()
            cols = ["name", "sent_at", *NUMS]
            data = [name, sent_at.isoformat(), *values]
            with db() as con:
                if cid:
                    con.execute(f"UPDATE campaign SET {','.join(c + '=?' for c in cols)} WHERE id=?", [*data, cid])
                    new_id = cid
                else:
                    new_id = con.execute(f"INSERT INTO campaign({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                                         data).lastrowid
                save_files(con, new_id, results)
            flash(describe_lists(results) if results else "Saved.")
            for line in problems:
                flash(line)
            if "audience" in results:
                load_signups(force=True)  # the new Total list is matched with fresh MongoDB data
            return redirect(url_for("edit", cid=new_id) if problems else url_for("campaign", cid=new_id))
        except ValueError as exc:
            flash(str(exc))
    sent_local = datetime.fromisoformat(row["sent_at"]).astimezone(IST).strftime("%Y-%m-%dT%H:%M") if row else ""
    form = dict(row) if row else {}
    form["sent_at"] = sent_local
    if request.method == "POST":
        form.update(request.form)
    return render_template("edit.html", form=form, cid=cid, current=list_status(cid))


@app.post("/campaign/<int:cid>/delete")
@need("admin")
def delete(cid):
    if request.form.get("confirm") != "yes":
        flash("Tick the box first.")
        return redirect(url_for("edit", cid=cid))
    with db() as con:
        for table in ("number", "list_meta", "signup_saved"):
            con.execute(f"DELETE FROM {table} WHERE campaign_id=?", (cid,))
        con.execute("DELETE FROM campaign WHERE id=?", (cid,))
    flash("Campaign deleted.")
    return redirect(url_for("home"))


@app.post("/campaign/<int:cid>/list/delete")
@need("admin")
def delete_list(cid):
    """Delete one list of a campaign: its CSV numbers, its saved count and a typed count, so it shows Not available.
    Deleting Total also drops the saved Signup count, which was worked out from it."""
    kind = request.form.get("kind")
    if kind not in LISTS or not db().execute("SELECT 1 FROM campaign WHERE id=?", (cid,)).fetchone():
        abort(404)
    with db() as con:
        con.execute("DELETE FROM number WHERE campaign_id=? AND kind=?", (cid, kind))
        con.execute("DELETE FROM list_meta WHERE campaign_id=? AND kind=?", (cid, kind))
        con.execute(f"UPDATE campaign SET {FIELD_OF.get(kind, kind)}=NULL WHERE id=?", (cid,))
        if kind == "audience":
            con.execute("DELETE FROM signup_saved WHERE campaign_id=?", (cid,))
    flash(f"{names()[kind]} deleted.")
    return redirect(url_for("upload", cid=cid) if request.form.get("back") == "upload" else url_for("edit", cid=cid))


@app.route("/upload", methods=["GET", "POST"])
@need("admin")
def upload():
    """Add CSV: a separate file for each list of a campaign (Total, Sent, Delivered, Read, Clicked, Failed), and the
    signup file while MongoDB is not configured. Every POST redirects, so a page refresh never uploads twice."""
    camps = [{**dict(r), "start": datetime.fromisoformat(r["sent_at"])}
             for r in db().execute("SELECT id, name, sent_at FROM campaign ORDER BY sent_at DESC, id DESC")]
    chosen = request.values.get("cid", type=int)
    chosen = chosen if any(c["id"] == chosen for c in camps) else (camps[0]["id"] if camps else None)
    mongo = bool(os.environ.get("MONGO_URI"))
    what = request.form.get("what")
    if request.method == "POST" and what == "lists":
        results, problems = read_lists()
        if not camps or request.form.get("cid", type=int) != chosen:
            flash("Choose a campaign first.")
            return redirect(url_for("upload", cid=chosen))
        if not results and not problems:
            flash("Choose a CSV file.")
            return redirect(url_for("upload", cid=chosen))
        with db() as con:
            save_files(con, chosen, results)
        for line in ([describe_lists(results)] if results else []) + problems:
            flash(line)
        if "audience" in results:
            load_signups(force=True)
        return redirect(url_for("upload", cid=chosen) if problems else url_for("campaign", cid=chosen))
    if request.method == "POST" and what == "signups":
        try:
            if mongo:
                raise ValueError("MongoDB is connected, so signups come from there and no file is needed.")
            f = request.files.get("file")
            if not f or not f.filename:
                raise ValueError("Choose the signup file.")
            try:
                as_of = datetime.fromisoformat(request.form.get("as_of", "")).replace(tzinfo=IST).astimezone(timezone.utc)
            except ValueError:
                raise ValueError("Enter the date and time this export was taken.")
            rows, skipped = parse_signup_file(f)
            with db() as con:
                save_signup_file(con, rows, as_of)
            flash(f"Saved: {many(len(rows), 'record')}" + (f" ({skipped:,} skipped)" if skipped else "") + ".")
            return redirect(url_for("home"))
        except ValueError as exc:
            flash(f"Not saved: {exc}")
        return redirect(url_for("upload", cid=chosen))
    return render_template("upload.html", camps=camps, chosen=chosen, mongo=mongo, current=list_status(chosen))


@app.route("/names", methods=["GET", "POST"])
@need("admin")
def names_page():
    """Rename Total, Sent, Delivered, Read, Clicked, Failed, Register and All registrations. Empty = default name."""
    if request.method == "POST":
        new = {k: re.sub(r"\s+", " ", request.form.get(k, "")).strip()[:40] for k in DEFAULT_NAMES}
        with db() as con:
            for key, value in new.items():
                if value and value != DEFAULT_NAMES[key]:
                    con.execute("INSERT OR REPLACE INTO label VALUES(?,?)", (key, value))
                else:
                    con.execute("DELETE FROM label WHERE key=?", (key,))
        g.pop("names", None)
        flash("Names saved.")
        return redirect(url_for("names_page"))
    return render_template("names.html", defaults=DEFAULT_NAMES)


@app.get("/signups")
@need("admin")
def signups():
    return redirect(url_for("upload"))  # old address of the Add CSV page


@app.errorhandler(413)
def too_big(_):
    flash("Files too big (15 MB at most in one upload).")
    return redirect(request.path)


@app.get("/campaign/<int:cid>/export.csv")
@need()
def campaign_export(cid):
    camps, _ = report()
    c = next((c for c in camps if c["id"] == cid), None) or abort(404)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Campaign", safe_cell(c["name"])])
    w.writerow(["Sent on (IST)", fmt_ist(c["start"])])
    n = names()
    for kind, v in [("audience", c["audience"]), ("sent", c["sent"]), ("delivered", c["delivered"]),
                    ("read", c["read_count"]), ("clicked", c["clicked"]), ("failed", c["failed"]), ("signup", c["signup"])]:
        w.writerow([n[kind], "Not available" if v is None else v])
    if c["signup_saved_at"]:
        w.writerow(["", f"{n['signup']}: last count, saved {fmt_ist(c['signup_saved_at'])} IST"])
    w.writerow([])
    w.writerow([n["signup"], "Business", "Name", "Number", "GST", "Time (IST)", "After send"])
    for s in c["signup_list"]:
        w.writerow(["", *(safe_cell(x) for x in (s["business"], s["person"], s["phone"], s["gst"])), fmt_ist(s["created"]),
                    "Yes" if s["after_send"] else "No"])
    w.writerow([])
    w.writerow([n["signup_all"], "Not available" if c["signup_all"] is None else c["signup_all"]])
    if c["signup_all_list"]:
        w.writerow(["", "Business", "Name", "Number", "GST", "Time (IST)", f"In {n['audience']}"])
        for s in c["signup_all_list"]:
            w.writerow(["", *(safe_cell(x) for x in (s["business"], s["person"], s["phone"], s["gst"])), fmt_ist(s["created"]),
                        c["no_total"] if s["in_list"] is None else ("Yes" if s["in_list"] else "No")])
    for kind in LISTS:
        if c["lists"].get(kind):
            w.writerow([])
            w.writerow([f"{n[kind]} ({len(c['lists'][kind])})"])
            w.writerows([p] for p in c["lists"][kind])
    return csv_file(out, c["name"])


DELAY_BUCKETS = [("Within 1 hour", 1), ("1 to 24 hours", 24), ("1 to 3 days", 72), ("After 3 days", None)]


@app.get("/insights")
@need()
def insights():
    camps, _ = report()
    for c in camps:
        c["delay"] = None
        if c["signup"] is not None and c["signup_saved_at"] is None:  # a saved count has no sign-up times
            c["delay"] = [0] * len(DELAY_BUCKETS)
            for s in (s for s in c["signup_list"] if s["after_send"]):  # accounts made before the send are not delays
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
    n = names()
    w.writerow(["Campaign", "Sent on (IST)", *(n[k] for k in LISTS), "Download (store total)", n["signup"]])
    for c in camps[::-1]:
        values = [c["name"], fmt_ist(c["start"]), c["audience"], c["sent"], c["delivered"], c["read_count"],
                  c["clicked"], c["failed"], c["downloads"], c["signup"]]
        w.writerow(["Not available" if v is None else safe_cell(v) for v in values])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=mrpscan_campaigns.csv"})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)))
