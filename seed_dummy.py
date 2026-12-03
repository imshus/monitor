"""Fill a SEPARATE demo database with fake campaigns and signups. Never point this at real data.
Usage: DB_PATH=dummy.db python seed_dummy.py"""
import os, random, sqlite3
from datetime import datetime, timedelta, timezone

path = os.environ.get("DB_PATH", "dummy.db")
if path == "monitor.db":
    raise SystemExit("Refusing to seed monitor.db; use DB_PATH=dummy.db")
random.seed(7)
IST = timezone(timedelta(hours=5, minutes=30))
con = sqlite3.connect(path)
con.executescript("""
DROP TABLE IF EXISTS campaign; DROP TABLE IF EXISTS number; DROP TABLE IF EXISTS signup_import; DROP TABLE IF EXISTS signup_meta;
CREATE TABLE campaign(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sent_at TEXT NOT NULL, audience INTEGER, sent INTEGER,
  delivered INTEGER, read_count INTEGER, clicked INTEGER, failed INTEGER, play INTEGER, appstore INTEGER);
CREATE TABLE number(campaign_id INTEGER, kind TEXT, phone TEXT, PRIMARY KEY(campaign_id,kind,phone));
CREATE TABLE signup_import(phone TEXT PRIMARY KEY, business TEXT, person TEXT, gst TEXT, created TEXT);
CREATE TABLE signup_meta(as_of TEXT);
""")
shops = ["Sharma Kirana", "Gupta General Store", "Balaji Traders", "Om Medicos", "Krishna Mart", "Jain Provision",
         "Shiv Shakti Stores", "Royal Dairy", "Patel Super Bazaar", "New Laxmi Store", "Annapurna Kirana", "Hari Om Traders"]
people = ["Ramesh Kumar", "Suresh Gupta", "Anita Sharma", "Vikas Jain", "Pooja Patel", "Amit Verma",
          "Neha Singh", "Rahul Yadav", "Kavita Mishra", "Deepak Arora", "Sunita Devi", "Manoj Tiwari"]
plan = [("02 Nov (3.1K)", datetime(2026, 11, 2, 11, 0, tzinfo=IST), 3100, 1850, 120, 90),
        ("09 Nov (5.4K)", datetime(2026, 11, 9, 18, 30, tzinfo=IST), 5400, 2210, 140, None),
        ("15 Nov (7.6K)", datetime(2026, 11, 15, 10, 0, tzinfo=IST), 7600, 2690, 160, 128),
        ("22 Nov (2.6K)", datetime(2026, 11, 22, 12, 15, tzinfo=IST), 2600, 3020, 171, 141)]
signups, next_phone = [], 9000010000  # fake 90000xxxxx range
for i, (name, at, aud, play, app_, extra) in enumerate(plan, 1):
    sent = aud - random.randint(20, 60); delivered = int(sent * random.uniform(.88, .95))
    read = int(delivered * random.uniform(.55, .7)); clicked = int(read * random.uniform(.08, .15))
    con.execute("INSERT INTO campaign VALUES(?,?,?,?,?,?,?,?,?,?,?)", (i, name, at.astimezone(timezone.utc).isoformat(),
                aud, sent, delivered, read, clicked, aud - sent, play, app_))
    phones = [str(next_phone + k) for k in range(aud)]; next_phone += aud
    con.executemany("INSERT INTO number VALUES(?,?,?)", [(i, "audience", p) for p in phones])
    pool = phones
    for kind, n in [("sent", sent), ("delivered", delivered), ("read", read), ("clicked", clicked)]:
        pool = random.sample(pool, n)
        con.executemany("INSERT INTO number VALUES(?,?,?)", [(i, kind, p) for p in pool])
    end = plan[i][1] if i < len(plan) else datetime(2026, 11, 30, 9, 0, tzinfo=IST)
    for p in random.sample(phones, random.randint(8, 25)) + [str(9100000000 + i * 100 + k) for k in range(random.randint(3, 9))]:
        t = at + (end - at) * random.random() ** 2
        signups.append((p, random.choice(shops), random.choice(people),
                        random.choice(["", f"07ABCDE{random.randint(1000, 9999)}F1Z{random.randint(1, 9)}"]),
                        t.astimezone(timezone.utc).isoformat()))
con.executemany("INSERT OR REPLACE INTO signup_import VALUES(?,?,?,?,?)", signups)
con.execute("INSERT INTO signup_meta VALUES(?)", (datetime(2026, 11, 30, 9, 0, tzinfo=IST).astimezone(timezone.utc).isoformat(),))
con.commit()
print(f"{path}: {len(plan)} campaigns, {len(signups)} fake signups")
