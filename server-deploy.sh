#!/usr/bin/env bash
# Run on the Linux server, from the app folder:   git pull && bash server-deploy.sh
# Moves the monitor to ecosystem.server.config.js (gunicorn, 1 worker, LOCAL_HTTP off) on the port nginx uses
# (PORT in .env, else 7000) and keeps the SAME database the running app uses. Safe to run again after each git pull.
# Before changing anything it backs up the database and .env into backups/<time>/. If the new app does not come
# up, it puts the old app back. It touches only the process listening on that port, never other apps.
set -euo pipefail
cd "$(dirname "$0")"
APP_DIR=$(pwd)
NAME=mrpscan-monitor
BACKUP="$APP_DIR/backups/$(date +%Y%m%d-%H%M%S)"
say() { printf '\n== %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

[ -f ecosystem.server.config.js ] || die "ecosystem.server.config.js not found. Run git pull first."
[ -f .env ] || die ".env not found in $APP_DIR"
command -v pm2 >/dev/null || die "pm2 is not installed"
command -v python3 >/dev/null || die "python3 is not installed"

PORT=$(grep -E '^[[:space:]]*PORT[[:space:]]*=' .env | tail -1 | cut -d= -f2- | tr -d ' \r' || true)
[[ "$PORT" =~ ^[0-9]{2,5}$ ]] || PORT=7000

find_pid() {  # process listening on 127.0.0.1/0.0.0.0:$PORT (own processes first, then via sudo)
  { ss -ltnp 2>/dev/null; sudo -n ss -ltnp 2>/dev/null; } | grep -E "[:.]$PORT[[:space:]]" \
    | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' | head -1
}

say "1. App now running on port $PORT"
OLD_PID=$(find_pid || true)
OLD_CWD="" OLD_DB="" OLD_ARGS="" OLD_PM2_ID="" OLD_PM2_NAME=""
if [ -n "$OLD_PID" ]; then
  OLD_CWD=$(readlink "/proc/$OLD_PID/cwd" 2>/dev/null || sudo -n readlink "/proc/$OLD_PID/cwd" || true)
  OLD_DB=$( { cat "/proc/$OLD_PID/environ" 2>/dev/null || sudo -n cat "/proc/$OLD_PID/environ" 2>/dev/null; } \
            | tr '\0' '\n' | sed -n 's/^DB_PATH=//p' | tail -1 || true)
  OLD_ARGS=$(ps -o args= -p "$OLD_PID" || true)
  read -r OLD_PM2_ID OLD_PM2_NAME < <(pm2 jlist 2>/dev/null | python3 -c '
import json, sys
chain = [int(sys.argv[1])]
for _ in range(3):  # the listening process may be a child of the one pm2 started
    try: chain.append(int(open("/proc/%d/stat" % chain[-1]).read().rsplit(")", 1)[1].split()[1]))
    except Exception: break
text = sys.stdin.read()
for p in json.loads(text[text.find("["):] or "[]"):
    if p.get("pid") in chain:
        print(p["pm_id"], p["name"]); break
' "$OLD_PID" 2>/dev/null) || true
  DB="${OLD_DB:-monitor.db}"
  case "$DB" in /*) ;; *) DB="${OLD_CWD:-$APP_DIR}/$DB" ;; esac
  echo "pid $OLD_PID | pm2 app: ${OLD_PM2_NAME:-none} | folder: ${OLD_CWD:-?}"
  echo "command: $OLD_ARGS"
else
  DB=$(grep -E '^[[:space:]]*DB_PATH[[:space:]]*=' .env | tail -1 | cut -d= -f2- | tr -d ' \r' || true)
  DB="${DB:-monitor.db}"
  case "$DB" in /*) ;; *) DB="$APP_DIR/$DB" ;; esac
  echo "nothing is listening on port $PORT"
fi
echo "database: $DB"
if [ -n "$OLD_PID" ] && [ -z "$OLD_CWD" ]; then
  die "could not read the running app's folder (try again with a user that has sudo). Nothing was changed."
fi
if [ -n "$OLD_PID" ] && [ ! -f "$DB" ]; then
  die "the running app's database file was not found at $DB, so nothing was changed. Send this output to the developer."
fi

say "2. Backup to $BACKUP"
mkdir -p "$BACKUP" && chmod 700 "$APP_DIR/backups" "$BACKUP"
cp -p .env "$BACKUP/.env"
if [ -f "$DB" ]; then
  python3 - "$DB" "$BACKUP/monitor.db" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close()
print("database copied:", sqlite3.connect(sys.argv[2]).execute("SELECT count(*) FROM campaign").fetchone()[0], "campaigns")
PY
else
  echo "no database yet (a new one will be created)"
fi
chmod 600 "$BACKUP/.env" "$BACKUP"/* 2>/dev/null || true

say "3. Python packages in .venv (the running app is not touched yet)"
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then PY=$c; break; fi
done
[ -n "$PY" ] || die "Python 3.9 or newer is needed (found $(python3 --version 2>&1)). Nothing was changed."
[ -x .venv/bin/python ] || "$PY" -m venv .venv || die "could not create .venv. Nothing was changed."
.venv/bin/python -m pip install -q --upgrade pip || true
.venv/bin/python -m pip install -q -r requirements.txt || die "pip install failed (see above). Nothing was changed."
.venv/bin/python -c "import flask, pymongo, gunicorn; print('packages OK, gunicorn', gunicorn.__version__)" \
  || die "packages are missing in .venv. Nothing was changed."

say "4. .env: same database, no LOCAL_ settings, Linux line endings"
python3 - "$DB" <<'PY'
import re, sys
lines = open(".env", encoding="utf-8-sig").read().replace("\r\n", "\n").split("\n")
keep = [l for l in lines if not re.match(r"\s*(DB_PATH|LOCAL_HTTP|LOCAL_NO_AUTH|LOCAL_ROLE)\s*=", l)]
while keep and not keep[-1].strip():
    keep.pop()
open(".env", "w", encoding="utf-8", newline="\n").write("\n".join(keep + ["DB_PATH=" + sys.argv[1]]) + "\n")
print("DB_PATH set; LOCAL_HTTP / LOCAL_NO_AUTH removed")
PY
chmod 600 .env

say "5. Settings check"
.venv/bin/python - <<'PY' || { cp -p "$BACKUP/.env" .env; die "the app does not start with this .env (see above). .env was put back; nothing else changed."; }
import os, subprocess, sys
env = dict(os.environ)
for l in open(".env", encoding="utf-8-sig"):
    l = l.strip()
    if "=" in l and not l.startswith("#"):
        k, v = (p.strip() for p in l.split("=", 1))
        if v:
            env[k] = v
env.update(LOCAL_HTTP="0", LOCAL_NO_AUTH="0")
r = subprocess.run([sys.executable, "-c", "import app"], env=env, capture_output=True, text=True)
if r.returncode:
    print((r.stdout + r.stderr).strip()[-400:]); sys.exit(1)
print("app loads with this .env: OK")
if env.get("REDIS_URL"):
    print("REDIS_URL in .env is not used any more (CSV lists are deleted from SQLite after 30 days). You can remove it.")
uri = env.get("MONGO_URI")
if not uri:
    print("MONGO_URI is empty: signups will only come from an Add CSV upload")
    sys.exit(0)
from pymongo import MongoClient
try:
    with MongoClient(uri, serverSelectionTimeoutMS=8000) as c:
        c.admin.command("ping")
    print("MongoDB from this server: OK")
except Exception as e:
    print("MongoDB from this server: NOT reachable (%s). Add this server's public IP in MongoDB Atlas > Network Access."
          % type(e).__name__)
PY
NGX=$(grep -rls "monitor.mrpscan.com" /etc/nginx 2>/dev/null | head -1 || true)
if [ -n "$NGX" ] && ! grep -qs "client_max_body_size" "$NGX" /etc/nginx/nginx.conf; then
  echo "NOTE: nginx refuses uploads over 1 MB (error 413) because $NGX has no client_max_body_size."
  echo "      Add the line  client_max_body_size 16m;  inside its server { } block, then run:"
  echo "      sudo nginx -t && sudo systemctl reload nginx      (this changes nothing for the other sites)"
fi

say "6. Switch to the new app"
rollback() {
  echo "New app did not come up ($1). Last log lines:"
  tail -n 25 "$HOME/.pm2/logs/$NAME-error.log" 2>/dev/null || true
  pm2 delete "$NAME" >/dev/null 2>&1 || true
  cp -p "$BACKUP/.env" .env
  if [ -n "$OLD_PM2_ID" ] && [ "$OLD_PM2_NAME" != "$NAME" ]; then
    pm2 restart "$OLD_PM2_ID" >/dev/null && echo "old pm2 app '$OLD_PM2_NAME' is running again"
  elif [ -n "$OLD_ARGS" ]; then
    echo "Start the old app again by hand:  cd '$OLD_CWD' && $OLD_ARGS"
  fi
  die "switch undone; backups are in $BACKUP"
}
if [ -n "$OLD_PM2_ID" ]; then
  if [ "$OLD_PM2_NAME" = "$NAME" ]; then pm2 delete "$OLD_PM2_ID" >/dev/null; else pm2 stop "$OLD_PM2_ID" >/dev/null; fi
  echo "stopped pm2 app '$OLD_PM2_NAME'"
elif [ -n "$OLD_PID" ]; then
  kill "$OLD_PID" 2>/dev/null || sudo -n kill "$OLD_PID"
  echo "stopped process $OLD_PID"
fi
pm2 delete "$NAME" >/dev/null 2>&1 || true
for _ in $(seq 1 20); do [ -z "$(find_pid || true)" ] && break; sleep 0.5; done
[ -z "$(find_pid || true)" ] || rollback "port $PORT is still taken by another process"
pm2 start ecosystem.server.config.js >/dev/null || rollback "pm2 could not start it"
ok=""
for _ in $(seq 1 30); do
  if curl -fsI "http://127.0.0.1:$PORT/login" 2>/dev/null | grep -qi '^set-cookie:.*secure'; then ok=1; break; fi
  sleep 1
done
[ -n "$ok" ] || rollback "no answer with a Secure login cookie on port $PORT"
if [ -n "$OLD_PM2_ID" ] && [ "$OLD_PM2_NAME" != "$NAME" ]; then pm2 delete "$OLD_PM2_ID" >/dev/null || true; fi
pm2 save >/dev/null

say "Done"
echo "monitor runs with gunicorn on 127.0.0.1:$PORT, login cookie is Secure"
echo "database: $DB   backups: $BACKUP"
pm2 list
