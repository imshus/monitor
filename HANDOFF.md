# MRPscan Campaign Monitor: handoff for backend / deployment

## Kya hai
WhatsApp (AiSensy) campaigns ka funnel dikhane wali internal site: Total > Sent > Delivered > Read > Clicked > Signup.
- Stack: Python 3.12, Flask, Jinja templates, plain JS/CSS, Gunicorn. No React, no frontend build.
- Campaign data: SQLite (`/data/monitor.db`). Signups: MongoDB, read only.

## Kaise chalta hai
1. Admin "Add campaign": name, send time (IST), drag and drop CSVs. Files are matched by name
   (total/audience/all, sent, delivered, read, clicked, failed). Each needs a column with mobile/phone/number in its name.
2. Counts come from the CSVs. Typed numbers are used only when that file is missing.
3. Signup = account created between this campaign's send time and the next one's, AND last 10 digits in the Total list.
4. Campaign page: lists, search, Compare (in A but not in B), CSV downloads. Failed is stored but shown only in the campaign CSV.
5. Missing data shows "Not available", never 0.
6. Insights page (`/insights`): campaign comparison (% of Total) and time from send to signup. Header has a light/dark toggle.
Two logins: admin (edit) and viewer (read only).

## Code map
- `app.py`: all routes and logic (`report()` = numbers, `compare()`, `load_signups()` = Mongo read)
- `templates/`, `static/style.css`: UI
- `seed_dummy.py`: fake data for local testing (`DB_PATH=dummy.db python seed_dummy.py`)
- Local run: see README.md

## MongoDB (read only, do this first)
`business_users` also holds password/MPIN data. Never give the app that collection or an admin user.

    use pratham    // confirm the real database name
    db.createView("campaign_signups", "business_users",
      [{ $project: { _id: 0, phone: 1, businessName: 1, fullName: 1, gstNumber: 1, createdAt: 1 } }])

Custom role: `find` on `campaign_signups` only. New DB user with only that role. Allow the server IP in Atlas Network Access.

## Server environment variables (server secrets, never git)
    SECRET_KEY        10+ chars, long random
    ADMIN_PASSWORD    10+ chars
    VIEWER_PASSWORD   10+ chars, different from admin
    MONGO_URI         read-only user
    MONGO_DB          pratham
    MONGO_COLLECTION  campaign_signups

**Never set `LOCAL_NO_AUTH` or `LOCAL_HTTP` on the server.** LOCAL_NO_AUTH removes the password
(behind a same-machine reverse proxy every visitor looks like 127.0.0.1).

## AWS deploy (suggested: EC2 t3.small or Lightsail)
    docker build -t mrpscan-monitor .
    docker run -d --name monitor --restart unless-stopped --env-file /etc/monitor.env \
      -v monitor-data:/data -p 127.0.0.1:8000:8000 mrpscan-monitor
- HTTPS is required (login cookie is Secure). Caddy: `monitor.example.com { reverse_proxy 127.0.0.1:8000 }`
- With Nginx set `client_max_body_size 15m`.
- Keep 1 worker (login rate limit and signup cache are in memory).
- Back up `/data/monitor.db` daily. It holds customer phone numbers: keep backups private.
- Update: build again, remove the container, run the same command. The `monitor-data` volume keeps the data.
- Database table changes are not automatic (only CREATE TABLE IF NOT EXISTS). Back up before changing columns.

## NOT tested yet
Docker build, real MongoDB (only a fake one), HTTPS deploy.

## Check after deploy
1. Site asks for password; `/phone` returns 404.
2. Viewer cannot open `/new`.
3. Upload one real campaign: counts match AiSensy; a few signups match MongoDB.
4. Redeploy once and confirm the campaign is still there.
