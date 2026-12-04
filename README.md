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
This is for this computer only. On the server use Docker (below).

## Deploy (developer)
- Build the Dockerfile. Serve only over HTTPS.
- Mount a persistent disk at /data, or campaign data is lost on redeploy. Back it up.
- Set the variables from .env.example as server secrets. Do not commit them.
- Keep one worker (login rate limit and cache are in memory).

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
