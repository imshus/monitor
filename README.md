# MRPscan Campaign Monitor

Admin feeds campaign numbers and AiSensy CSVs. Register (accounts) comes from MongoDB (read only). Founder logs in as viewer.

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
- Add the server's public IP to MongoDB Atlas Network Access, or every Register shows "Not available".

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
    # .env: SECRET_KEY, ADMIN_PASSWORD, VIEWER_PASSWORD, MONGO_URI, MONGO_DB, MONGO_COLLECTION, DB_PATH
    pm2 delete mrpscan-monitor          # only if an old copy is running
    pm2 start ecosystem.server.config.js
    pm2 save && pm2 startup             # start again after a server reboot

After changing `.env`, run `pm2 delete mrpscan-monitor && pm2 start ecosystem.server.config.js && pm2 save`.
A plain `pm2 restart` keeps the old settings.

## Add CSV and the 30-day delete
- **Add CSV** (menu): choose a campaign and upload a **separate CSV for each list**: Total, Sent, Delivered,
  Read, Clicked, Failed. The same boxes are on Add campaign. Drop all files on the drop box and they are matched by
  file name (total or all, sent, delivered, read, clicked, failed), or choose each file in its own box.
  - Each list is saved exactly as its file: every valid phone number in it, nothing worked out from other lists.
    The phone column is found by itself, so other columns, `;` or tab separated files, a missing header, `+91`
    or a leading `0` do not matter.
  - A new file replaces only the same list of that campaign; the other lists stay. A list never uploaded shows
    Not available, never zero.
  - After upload one short message gives each saved list's count. A file with a problem is not saved and the
    message says why; the others are saved.
  - Each saved list has a Delete button (Edit and Add CSV). It removes the list and a typed count, so it shows
    Not available. Deleting Total also clears the saved Register count. The whole campaign is deleted at the
    bottom of Edit (tick the box, then Delete campaign).
- Excel files (.xlsx) are refused with a hint to save as "CSV UTF-8". Numbers that Excel turned into `9.19E+11`
  cannot be recovered; download the file from AiSensy again.
- The Register file form (a business_users export) is on the same page and shows only while `MONGO_URI` is empty. A file without a
  `createdAt` column is refused with a message (it is probably an AiSensy list).
- Number lists and the Register file are deleted 30 days after upload. A new upload of the same list starts its
  30 days again. Each list's count and upload time, and the last Register count, stay, so the page numbers stay;
  the page then says "List deleted after 30 days". Lists from before this version get their 30 days from the
  first start of this version.
- nginx refuses uploads over 1 MB unless the monitor's server block has `client_max_body_size 16m;`.
  `server-deploy.sh` warns when it is missing. The app itself takes up to 15 MB in one upload.

## MongoDB user (important)
`business_users` also holds password and MPIN data. Do not give this app an admin or whole-database user.
Create a read-only **view** with only the needed fields, and a custom role with `find` on that view only:

    db.createView("campaign_signups", "business_users",
      [{ $project: { _id: 0, phone: 1, businessName: 1, fullName: 1, gstNumber: 1, createdAt: 1 } }])

Then set MONGO_COLLECTION=campaign_signups. Creating the view adds a definition in the database but copies
and changes no data. The server's IP also needs to be on the Atlas network access list.

## Names and downloads
- **Names** (menu, or Rename on a campaign): rename Total, Sent, Delivered, Read, Clicked, Failed, Register and
  All registrations. The new names show on every page and in the CSV downloads. An empty box goes back to the
  default name. Signup is called Register by default.
- Every list on a campaign page has a download button: the number lists (with a Register column and the business
  name for numbers that have an account), Register and All registrations (with Business, Name, Number, GST,
  time), Compare, and the whole campaign at the top.

## How numbers are calculated
- Register (campaign list): every number of the uploaded Total list (last 10 digits) that has an account in
  MongoDB, whenever the account was made. A number with more than one account is counted once (its first
  account). Each row shows the details and whether the account was made after the send time.
- Insights (time after send) counts only the accounts made after the send time.
- All registrations: every account made from this campaign's send time until the next campaign's send time,
  from the list or not.
- Downloads: typed store totals from all sources.
- Blank means "Not available". It is never turned into zero.
