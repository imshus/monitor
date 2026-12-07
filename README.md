# MRPscan Campaign Monitor

Admin feeds campaign numbers and AiSensy CSVs. Signups come from MongoDB (read only). Founder logs in as viewer.

## Run on your own computer (test)
    pip install -r requirements.txt
    # set SECRET_KEY, ADMIN_PASSWORD, VIEWER_PASSWORD (10+ characters, passwords different)
    # set LOCAL_HTTP=1 for http://127.0.0.1:8000 only. Never set it on the server.
    python app.py

Or, on Windows, put the settings in files and use the launcher:

    python -m venv .venv
    .venv\Scripts\python.exe -m pip install -r requirements.txt
    # local-test.env: SECRET_KEY, LOCAL_HTTP=1, DB_PATH (dummy.db or monitor.db)
    # .env: ADMIN_PASSWORD, VIEWER_PASSWORD. Non-empty values in .env win. Both files are gitignored.
    .venv\Scripts\python.exe run_local.py

## Keep it running on your own computer (pm2)
pm2 restarts the app if it crashes and keeps it running after you close the terminal.

    npm install -g pm2
    pm2 start ecosystem.config.js     # http://127.0.0.1:8000
    pm2 save                          # remember the app list
    pm2 status / pm2 logs mrpscan-monitor / pm2 restart mrpscan-monitor / pm2 stop mrpscan-monitor

After a Windows restart run `pm2 resurrect`. pm2 cannot start itself at boot on Windows; for that use
the `pm2-installer` project, which runs pm2 as a Windows service.
This is for this computer only. On the server use Docker or the server pm2 config (below).

## Deploy (developer)
- Build the Dockerfile. Serve only over HTTPS.
- Mount a persistent disk at /data, or campaign data is lost on redeploy. Back it up.
- Set the variables from .env.example as server secrets. Do not commit them.
- Keep one worker (login rate limit and cache are in memory).
- Add the server's public IP to MongoDB Atlas Network Access, or every Signup shows "Not available".

### Deploy with pm2 instead of Docker (Linux server behind nginx + HTTPS)
Use `ecosystem.server.config.js`, not `ecosystem.config.js` (that one is for Windows) or `run_local.py`.
It reads only `.env`, always switches `LOCAL_HTTP` and `LOCAL_NO_AUTH` off, and runs gunicorn on 127.0.0.1:7000
(the port nginx uses for monitor.mrpscan.com). Set `PORT=` in `.env` to use another port.
Do not copy `local-test.env` to the server.

Easiest: from the app folder run `git pull && bash server-deploy.sh`. It finds the app on that port, backs up its
database and `.env` into `backups/`, keeps the same database, installs `.venv`, checks the settings and MongoDB,
switches to this config, and puts the old app back if the new one does not answer. Run it again after every pull.

By hand:

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    # .env: SECRET_KEY, ADMIN_PASSWORD, VIEWER_PASSWORD, MONGO_URI, MONGO_DB, MONGO_COLLECTION, DB_PATH, REDIS_URL
    pm2 delete mrpscan-monitor          # only if an old copy is running
    pm2 start ecosystem.server.config.js
    pm2 save && pm2 startup             # start again after a server reboot

After changing `.env`, run `pm2 delete mrpscan-monitor && pm2 start ecosystem.server.config.js && pm2 save`.
A plain `pm2 restart` keeps the old settings.

## Redis: uploaded CSV files are removed after 30 days
Set `REDIS_URL` in `.env` (for example an Upstash or Redis Cloud URL, `rediss://default:PASSWORD@HOST:6379`).
Then every uploaded CSV (campaign lists and the signup file) is stored in Redis, and Redis removes it by itself
30 days after upload. Uploading a file again starts its 30 days again.

- SQLite keeps each list's count and upload time, and the last Signup count, so the numbers on the pages stay.
  After removal the number lists and the signup names are gone; the page says "List removed after 30 days".
- When `REDIS_URL` is first set, lists already in SQLite move to Redis on the first page load (their 30 days start
  then) and are deleted from SQLite.
- If Redis does not answer, pages still open with the saved counts, and uploads show an error and save nothing.
- Without `REDIS_URL` the app keeps CSV data in SQLite and never removes it (as before).
- Keep `REDIS_URL` secret: it holds the password. The customer numbers are stored with that Redis provider.

## MongoDB user (important)
`business_users` also holds password and MPIN data. Do not give this app an admin or whole-database user.
Create a read-only **view** with only the needed fields, and a custom role with `find` on that view only:

    db.createView("campaign_signups", "business_users",
      [{ $project: { _id: 0, phone: 1, businessName: 1, fullName: 1, gstNumber: 1, createdAt: 1 } }])

Then set MONGO_COLLECTION=campaign_signups. Creating the view adds a definition in the database but copies
and changes no data. The server's IP also needs to be on the Atlas network access list.

## How numbers are calculated
- Signup (campaign list): accounts created from this campaign's send time until the next campaign's send time,
  whose last 10 digits are in the uploaded audience list.
- Downloads: typed store totals from all sources.
- Blank means "Not available". It is never turned into zero.
