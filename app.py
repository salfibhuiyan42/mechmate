"""Mechmate: roadside mechanic marketplace for Dhaka (MKT330 Group 6 demo app).

Riders book a mechanic at a low price, shown up front; the nearest verified mechanic is dispatched;
the rider tracks the job, gets a digital receipt with a 7-day warranty and rates the mechanic.
Mechanics accept and update jobs; the operations team watches everything from /ops.
Rules follow the e-business plan: price list, ৳20/km beyond 5 km, ৳150 night charge (10 pm–6 am),
15% commission / 85% to the mechanic, MECH100, ৳50 referrals and the Rider Pass.
"""
import math
import os
import random
import re
import secrets
import sqlite3
import string
import json
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps

from markupsafe import Markup
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE, "data", "mechmate.db"))
# On Render, set DATABASE_URL to the Neon (Postgres) connection string so data survives deploys and restarts.
# Without it the app uses the local SQLite file above.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip().replace("postgres://", "postgresql://", 1)
PG = DATABASE_URL.startswith("postgresql://")
OPS_PASSWORD = os.environ.get("OPS_PASSWORD", "mechmate-ops")
WHATSAPP = os.environ.get("MECHMATE_WHATSAPP", "")          # e.g. 8801XXXXXXXXX; button hidden when empty
# Cloudflare Turnstile ("I'm not a robot" check) on the booking, Rider Pass, sign-up and login forms.
# Set both keys in Render; with either one missing the check is switched off.
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "").strip()
TURNSTILE_ON = bool(TURNSTILE_SITE_KEY and TURNSTILE_SECRET)
TURNSTILE_ENDPOINTS = {"book", "rider_pass", "signup", "login", "mech_login", "ops_login"}
DHAKA = timezone(timedelta(hours=6))                         # Bangladesh has no daylight saving

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

# ---------------------------------------------------------------- business rules (from the plan)
SERVICES = [  # code, name, bike price, car price, Bangla name
    ("plug", "Tubeless puncture plug", 200, 450, "টিউবলেস পাংচার"),
    ("tube", "Tube puncture repair", 250, None, "টিউব পাংচার"),
    ("spare", "Spare tyre fitting", None, 400, "স্পেয়ার টায়ার"),
    ("jump", "Jump-start", 300, 600, "জাম্প স্টার্ট"),
    ("battery", "Battery check and terminal cleaning", 250, 500, "ব্যাটারি চেক"),
    ("minor", "Minor roadside repair (first 30 minutes)", 350, 700, "ছোট মেরামত"),
    ("fuel", "Fuel delivery (fuel extra at pump price)", 200, 200, "জ্বালানি ডেলিভারি"),
    ("diag", "Diagnosis only (if you decline the repair)", 150, 300, "শুধু সমস্যা নির্ণয়"),
]
SVC = {s[0]: s for s in SERVICES}
PASS_FREE = {"plug", "tube", "jump"}                         # Rider Pass: 2 free jump starts or flat repairs
PASS_PRICE = {"bike": 499, "car": 999}
TOW_APPROX = {"bike": 1200, "car": 2500}
AREAS = {  # name: (lat, lng, live?)
    "Uttara": (23.8759, 90.3795, True), "Mirpur": (23.8223, 90.3654, True), "Mohammadpur": (23.7662, 90.3589, True),
    "Dhanmondi": (23.7461, 90.3742, False), "Tejgaon": (23.7639, 90.3925, False),
}
FREE_KM, PER_KM, NIGHT_FEE, COMMISSION = 5, 20, 150, 0.15
STATUS_LABEL = {
    "searching": "Finding a mechanic", "assigned": "Mechanic assigned", "on_the_way": "Mechanic on the way",
    "arrived": "Mechanic has arrived", "working": "Repair in progress", "done": "Job complete", "cancelled": "Cancelled",
}
FLOW = ["searching", "assigned", "on_the_way", "arrived", "working", "done"]


def now():
    return datetime.now(DHAKA)


def iso(dt):
    return dt.isoformat(timespec="seconds") if dt else None


def parse(s):
    return datetime.fromisoformat(s) if s else None


def is_night(t):
    return t.hour >= 22 or t.hour < 6


def km_between(a, b):
    (la1, lo1), (la2, lo2) = a, b
    r = 6371.0
    p1, p2 = math.radians(la1), math.radians(la2)
    d = math.sin(math.radians(la2 - la1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(d)) * 1.3       # road distance is longer than a straight line


def taka(v):
    return f"৳{int(round(v)):,}"


app.jinja_env.filters["taka"] = taka


@app.template_filter("dt")
def fmt_dt(s, f="%d %b %Y, %I:%M %p"):
    return parse(s).strftime(f) if s else "—"


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS mechanics (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL, pin_hash TEXT NOT NULL,
  area TEXT NOT NULL, vehicles TEXT NOT NULL DEFAULT 'bike,car', lat REAL, lng REAL,
  verified INTEGER NOT NULL DEFAULT 1, online INTEGER NOT NULL DEFAULT 1,
  rating_sum INTEGER NOT NULL DEFAULT 0, rating_count INTEGER NOT NULL DEFAULT 0, jobs_done INTEGER NOT NULL DEFAULT 0,
  joined_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS customers (
  phone TEXT PRIMARY KEY, name TEXT NOT NULL, ref_code TEXT UNIQUE NOT NULL, credit INTEGER NOT NULL DEFAULT 0,
  referred_by TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS passes (
  id INTEGER PRIMARY KEY, phone TEXT NOT NULL, vehicle TEXT NOT NULL, price INTEGER NOT NULL,
  bought_at TEXT NOT NULL, expires_at TEXT NOT NULL, free_left INTEGER NOT NULL DEFAULT 2, pay_method TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL,
  name TEXT NOT NULL, phone TEXT NOT NULL, vehicle TEXT NOT NULL, service TEXT NOT NULL,
  area TEXT NOT NULL, landmark TEXT, lat REAL, lng REAL, km REAL NOT NULL,
  labour INTEGER NOT NULL, travel INTEGER NOT NULL, night INTEGER NOT NULL, discount INTEGER NOT NULL,
  discount_note TEXT, parts INTEGER NOT NULL DEFAULT 0, parts_note TEXT, pay_method TEXT NOT NULL,
  status TEXT NOT NULL, mechanic_id INTEGER, eta_min INTEGER, declined TEXT NOT NULL DEFAULT '',
  assigned_at TEXT, accepted_at TEXT, arrived_at TEXT, started_at TEXT, done_at TEXT, cancelled_at TEXT,
  rating INTEGER, review TEXT, warranty_of INTEGER, pass_id INTEGER, promo TEXT, manual INTEGER NOT NULL DEFAULT 0,
  demo INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""


_pool = None


class PGCursor:
    def __init__(self, cur, lastrowid):
        self.cur, self.lastrowid, self.rowcount = cur, lastrowid, cur.rowcount

    def fetchall(self):
        return self.cur.fetchall() if self.cur.description else []


class PGConn:
    """Gives a Postgres connection the small part of the sqlite3 interface this app uses (? placeholders, lastrowid)."""
    RETURNS_ID = re.compile(r"^\s*INSERT INTO (jobs|passes|mechanics)\b", re.I)

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, args=()):
        sql = sql.replace("%", "%%").replace("?", "%s")
        returning = bool(self.RETURNS_ID.match(sql)) and "RETURNING" not in sql.upper()
        if returning:
            sql += " RETURNING id"
        cur = self.conn.execute(sql, tuple(args))
        return PGCursor(cur, (cur.fetchone() or {}).get("id") if returning else None)

    def executescript(self, script):
        self.conn.execute(script)

    def commit(self):
        pass                                     # autocommit: every statement is saved at once

    def close(self):
        _pool.putconn(self.conn)


def _pg_row(cursor):
    from decimal import Decimal
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: {k: float(v) if isinstance(v, Decimal) else v for k, v in zip(names, values)}


def db():
    global _pool
    if "db" not in g:
        if PG:
            if _pool is None:
                from psycopg_pool import ConnectionPool
                _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=6, check=ConnectionPool.check_connection,
                                       kwargs={"autocommit": True, "row_factory": _pg_row}, open=True)
            g.db = PGConn(_pool.getconn())
        else:
            os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
            g.db = sqlite3.connect(DB_PATH, timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def q(sql, args=(), one=False):
    cur = db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def ex(sql, args=()):
    cur = db().execute(sql, args)
    db().commit()
    return cur.lastrowid


def setting(key, default=None):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r else default


def new_code(n=8):
    alphabet = string.ascii_uppercase.replace("O", "").replace("I", "") + "23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


MECH_SEED = [  # fictional demo mechanics
    ("Rafiq Hossain", "01700000001", "Mirpur"), ("Shahin Alam", "01700000002", "Mirpur"), ("Jamal Uddin", "01700000003", "Mirpur"),
    ("Kamrul Islam", "01700000004", "Mirpur"), ("Arif Mia", "01700000005", "Uttara"), ("Sohel Rana", "01700000006", "Uttara"),
    ("Babul Akter", "01700000007", "Uttara"), ("Nasir Ahmed", "01700000008", "Uttara"), ("Mizanur Rahman", "01700000009", "Mohammadpur"),
    ("Habib Sarker", "01700000010", "Mohammadpur"), ("Faruk Hasan", "01700000011", "Mohammadpur"), ("Tanvir Khan", "01700000012", "Mohammadpur"),
]
TEAM_MECHS = [  # Group 6 members, added on every start if missing (PIN 1234)
    ("S.A.M Shanjida Alam Neela", "01911753270", "Uttara"), ("Nelom Sarker", "01742382273", "Mirpur"),
    ("MM Ibnul Amin", "01679709819", "Mohammadpur"), ("Sadia Sabrin", "01776790096", "Mirpur"),
]


def init_db():
    with app.app_context():
        d = db()
        d.executescript(SCHEMA.replace("id INTEGER PRIMARY KEY", "id SERIAL PRIMARY KEY").replace(" REAL", " DOUBLE PRECISION") if PG else SCHEMA)
        cols = ({r["column_name"] for r in q("SELECT column_name FROM information_schema.columns WHERE table_name='customers'")} if PG
                else {r["name"] for r in q("PRAGMA table_info(customers)")})
        for col, typ in (("password_hash", "TEXT"), ("saved_vehicle", "TEXT"), ("saved_area", "TEXT")):
            if col not in cols:
                ex(f"ALTER TABLE customers ADD COLUMN {col} {typ}")
        if q("SELECT COUNT(*) c FROM mechanics", one=True)["c"] == 0:
            rnd = random.Random(6)
            pin = generate_password_hash("1234")
            for k, (name, phone, area) in enumerate(MECH_SEED):
                la, lo, _ = AREAS[area]
                ex("INSERT INTO mechanics (name, phone, pin_hash, area, vehicles, lat, lng, verified, online, rating_sum, rating_count, jobs_done, joined_at)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (name, phone, pin, area, "bike" if k % 4 == 3 else "bike,car", la + rnd.uniform(-0.012, 0.012), lo + rnd.uniform(-0.012, 0.012),
                    1, 1, 0, 0, 0, iso(now() - timedelta(days=40 + k))))
            seed_history(rnd)
        team_pin = generate_password_hash("1234")
        for k, (name, phone, area) in enumerate(TEAM_MECHS):
            la, lo, _ = AREAS[area]
            ex("INSERT INTO mechanics (name, phone, pin_hash, area, vehicles, lat, lng, verified, online, rating_sum, rating_count, jobs_done, joined_at)"
               " VALUES (?,?,?,?,?,?,?,1,1,0,0,0,?) ON CONFLICT (phone) DO NOTHING",
               (name, phone, team_pin, area, "bike,car", la + 0.004 * (k - 1.5), lo - 0.003 * (k - 1.5), iso(now() - timedelta(days=30))))
        if setting("autopilot") is None:
            ex("INSERT INTO settings VALUES ('autopilot', '1')")


def seed_history(rnd):
    """A few weeks of completed demo jobs so the dashboards have numbers on first run."""
    mechs = q("SELECT * FROM mechanics")
    names = ["Demo rider"] * 3
    for k in range(48):
        m = rnd.choice(mechs)
        vehicle = "bike" if rnd.random() < 0.78 else "car"
        svc = rnd.choice([s for s in SERVICES if (s[2] if vehicle == "bike" else s[3])])
        labour = svc[2] if vehicle == "bike" else svc[3]
        t0 = now() - timedelta(days=rnd.uniform(0.3, 27), hours=rnd.uniform(0, 3))
        km = round(rnd.uniform(1, 7), 1)
        travel = max(0, math.ceil(km - FREE_KM)) * PER_KM
        night = NIGHT_FEE if is_night(t0) else 0
        arrive = rnd.randint(14, 42)
        rating = rnd.choices([5, 4, 3], [70, 24, 6])[0]
        ex("""INSERT INTO jobs (code, created_at, name, phone, vehicle, service, area, landmark, lat, lng, km, labour, travel, night, discount,
              parts, pay_method, status, mechanic_id, eta_min, assigned_at, accepted_at, arrived_at, started_at, done_at, rating, demo)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?, 'done', ?,?,?,?,?,?,?,?,1)""",
           (new_code(), iso(t0), rnd.choice(names), "0180000" + f"{k:04d}", vehicle, svc[0], m["area"], "", m["lat"], m["lng"], km,
            labour, travel, night, rnd.choice([0, 0, 0, 120, 350]), rnd.choice(["Cash", "bKash", "Nagad"]), m["id"], arrive,
            iso(t0 + timedelta(minutes=1)), iso(t0 + timedelta(minutes=2)), iso(t0 + timedelta(minutes=arrive)),
            iso(t0 + timedelta(minutes=arrive + 2)), iso(t0 + timedelta(minutes=arrive + 25)), rating))
        ex("UPDATE mechanics SET jobs_done = jobs_done + 1, rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE id=?", (rating, m["id"]))


# ---------------------------------------------------------------- helpers
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals.update(csrf_token=csrf_token, SERVICES=SERVICES, AREAS=AREAS, STATUS_LABEL=STATUS_LABEL,
                             PASS_PRICE=PASS_PRICE, WHATSAPP=WHATSAPP, TOW_APPROX=TOW_APPROX, FLOW=FLOW)


TEAM = ["S.A.M Shanjida Alam Neela", "Rahbar Ali Khan", "MM Ibnul Amin", "Nelom Sarker", "Sadia Sabrin"]
app.jinja_env.globals["TEAM"] = TEAM


def current_customer():
    p = session.get("cust_phone")
    return q("SELECT * FROM customers WHERE phone=?", (p,), one=True) if p else None


@app.context_processor
def inject_customer():
    return {"me": current_customer()}


@app.before_request
def check_csrf():
    if request.method == "POST" and not request.path.startswith("/api/"):
        if request.form.get("csrf") != session.get("csrf"):
            abort(400, "Form expired. Please go back and try again.")


def turnstile_widget():
    if not TURNSTILE_ON:
        return ""
    return Markup('<div class="cf-turnstile" data-sitekey="%s" data-theme="light" data-size="flexible"></div>'
                  '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
                  % Markup.escape(TURNSTILE_SITE_KEY))


app.jinja_env.globals["turnstile"] = turnstile_widget


def turnstile_passed():
    token = request.form.get("cf-turnstile-response", "")
    if not token:
        return False
    data = urllib.parse.urlencode({"secret": TURNSTILE_SECRET, "response": token,
                                   "remoteip": request.headers.get("CF-Connecting-IP") or request.remote_addr or ""}).encode()
    try:
        with urllib.request.urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify", data, timeout=8) as r:
            return bool(json.load(r).get("success"))
    except Exception as e:      # Cloudflare unreachable: let the person through rather than block every booking
        app.logger.warning("Turnstile check skipped: %s", e)
        return True


@app.before_request
def check_turnstile():
    if TURNSTILE_ON and request.method == "POST" and request.endpoint in TURNSTILE_ENDPOINTS and not turnstile_passed():
        flash("Please complete the security check (the Cloudflare box) and try again.", "error")
        return redirect(request.full_path if request.query_string else request.path)


def clean_phone(p):
    p = "".join(ch for ch in (p or "") if ch.isdigit())
    if p.startswith("880"):
        p = p[2:]
    return p if len(p) == 11 and p.startswith("01") else None


def active_pass(phone, vehicle):
    return q("SELECT * FROM passes WHERE phone=? AND vehicle=? AND expires_at > ? ORDER BY id DESC LIMIT 1",
             (phone, vehicle, iso(now())), one=True)


def first_job(phone):
    return q("SELECT COUNT(*) c FROM jobs WHERE phone=? AND status != 'cancelled'", (phone,), one=True)["c"] == 0


def candidates(vehicle, point, exclude=()):
    rows = q("""SELECT m.*, (SELECT COUNT(*) FROM jobs j WHERE j.mechanic_id=m.id AND j.status IN ('assigned','on_the_way','arrived','working')) busy
                FROM mechanics m WHERE m.verified=1 AND m.online=1""")
    out = []
    for m in rows:
        if m["busy"] or str(m["id"]) in exclude or vehicle not in m["vehicles"].split(","):
            continue
        out.append((km_between(point, (m["lat"], m["lng"])), m))
    return sorted(out, key=lambda x: x[0])


def location_of(area, lat, lng):
    if lat is not None and lng is not None:
        return lat, lng
    la, lo, _ = AREAS[area]
    return la, lo


def quote(vehicle, service, area, lat=None, lng=None, phone=None, code="", at=None):
    at = at or now()
    s = SVC.get(service)
    if vehicle not in ("bike", "car") or not s or area not in AREAS:
        return {"ok": False, "error": "Choose your vehicle, problem and area."}
    if not AREAS[area][2]:
        return {"ok": False, "error": f"{area} opens in Month 9. We serve Uttara, Mirpur and Mohammadpur now."}
    labour = s[2] if vehicle == "bike" else s[3]
    if labour is None:
        return {"ok": False, "error": f"{s[1]} is not offered for a {'motorcycle' if vehicle == 'bike' else 'car'}."}
    point = location_of(area, lat, lng)
    near = candidates(vehicle, point)
    km = round(near[0][0], 1) if near else 3.0
    travel = max(0, math.ceil(km - FREE_KM)) * PER_KM
    night = NIGHT_FEE if is_night(at) else 0
    discount, note, pass_id = 0, "", None
    phone = clean_phone(phone) if phone else None
    code = (code or "").strip().upper()
    rp = active_pass(phone, vehicle) if phone else None
    if rp:
        night = 0
        if service in PASS_FREE and rp["free_left"] > 0:
            discount, note, pass_id = labour, f"Rider Pass free service ({rp['free_left']} left)", rp["id"]
    if not discount and code:
        if code == "MECH100":
            if phone and not first_job(phone):
                note = "MECH100 is for your first job only"
            else:
                discount, note = min(100, labour), "MECH100: ৳100 off your first job"
        else:
            ref = q("SELECT * FROM customers WHERE ref_code=?", (code,), one=True)
            if not ref:
                note = "Code not recognised"
            elif phone and ref["phone"] == phone:
                note = "You can't use your own referral code"
            elif phone and not first_job(phone):
                note = "Referral codes are for a first job"
            else:
                discount, note = 50, f"Referral from {ref['name'].split()[0]}: ৳50 off"
    if not discount and phone:
        c = q("SELECT credit FROM customers WHERE phone=?", (phone,), one=True)
        if c and c["credit"] > 0:
            discount, note = min(c["credit"], labour), "Referral credit applied"
    total = labour + travel + night - discount
    return {"ok": True, "labour": labour, "travel": travel, "night": night, "discount": discount, "note": note,
            "total": total, "km": km, "eta": eta_minutes(km) if near else None, "available": len(near),
            "pass": bool(rp), "pass_id": pass_id, "service": s[1]}


def eta_minutes(km):
    return int(round(4 + km / 18 * 60))          # ~18 km/h in Dhaka traffic, plus a few minutes to set off


def dispatch(job_id):
    """Assign the nearest free verified mechanic who has not declined this job."""
    j = q("SELECT * FROM jobs WHERE id=?", (job_id,), one=True)
    near = candidates(j["vehicle"], (j["lat"], j["lng"]), exclude=[x for x in j["declined"].split(",") if x])
    if not near:
        ex("UPDATE jobs SET status='searching', mechanic_id=NULL WHERE id=?", (job_id,))
        return None
    km, m = near[0]
    ex("UPDATE jobs SET status='assigned', mechanic_id=?, assigned_at=?, eta_min=?, km=? WHERE id=?",
       (m["id"], iso(now()), eta_minutes(km), round(km, 1), job_id))
    return m


OPEN_SECONDS = 180    # a new request is shown to every mechanic, all at once, for this long before it is auto-assigned


def open_left(j):
    """Seconds left for mechanics to accept an open request by hand."""
    return max(0, OPEN_SECONDS - int((now() - parse(j["created_at"])).total_seconds()))


def open_requests(m):
    """Every request still waiting, shown to every mechanic at the same time (no priority), nearest first."""
    out = []
    for j in q("SELECT * FROM jobs WHERE status='searching' AND mechanic_id IS NULL ORDER BY id"):
        j = autopilot(j)
        if j["status"] != "searching" or str(m["id"]) in j["declined"].split(","):
            continue
        out.append((round(km_between((j["lat"], j["lng"]), (m["lat"], m["lng"])), 1), open_left(j), j))
    return sorted(out, key=lambda x: x[0])


def take_job(job_id, m):
    """A mechanic accepts an open request. Only the first to tap Accept gets it."""
    j = q("SELECT * FROM jobs WHERE id=?", (job_id,), one=True)
    if not j:
        return False
    km = km_between((j["lat"], j["lng"]), (m["lat"], m["lng"]))
    t = iso(now())
    cur = db().execute("""UPDATE jobs SET status='on_the_way', mechanic_id=?, assigned_at=?, accepted_at=?, eta_min=?, km=?, manual=1
                          WHERE id=? AND status='searching' AND mechanic_id IS NULL""",
                       (m["id"], t, t, eta_minutes(km), round(km, 1), job_id))
    db().commit()
    return cur.rowcount == 1


def autopilot(j):
    """Keeps jobs moving. An open request nobody accepts within a minute goes to the nearest free mechanic;
    in demo mode, a job nobody is handling by hand then moves along by itself."""
    if j["status"] == "searching":
        if open_left(j) > 0:
            return j
        if dispatch(j["id"]) is None:          # still nobody free: keep searching
            return q("SELECT * FROM jobs WHERE id=?", (j["id"],), one=True)
        j = q("SELECT * FROM jobs WHERE id=?", (j["id"],), one=True)
    if setting("autopilot") != "1" or j["manual"] or j["status"] in ("done", "cancelled"):
        return j
    t = now()
    created = parse(j["created_at"])
    steps = [("on_the_way", "accepted_at", 12), ("arrived", "arrived_at", 50), ("working", "started_at", 60), ("done", "done_at", 100)]
    base = parse(j["assigned_at"]) or created
    for status, col, sec in steps:
        if FLOW.index(j["status"]) < FLOW.index(status) and t >= base + timedelta(seconds=sec):
            ex(f"UPDATE jobs SET status=?, {col}=? WHERE id=?", (status, iso(base + timedelta(seconds=sec)), j["id"]))
            if status == "done":
                finish(j["id"])
            j = q("SELECT * FROM jobs WHERE id=?", (j["id"],), one=True)
    return j


def finish(job_id):
    j = q("SELECT * FROM jobs WHERE id=?", (job_id,), one=True)
    # the mechanic is now where the job was, so the next nearest mechanic is someone else
    ex("UPDATE mechanics SET jobs_done = jobs_done + 1, lat=?, lng=? WHERE id=?", (j["lat"], j["lng"], j["mechanic_id"]))
    if j["pass_id"]:
        ex("UPDATE passes SET free_left = CASE WHEN free_left > 1 THEN free_left - 1 ELSE 0 END WHERE id=?", (j["pass_id"],))
    if j["discount_note"] == "Referral credit applied":
        ex("UPDATE customers SET credit = CASE WHEN credit > ? THEN credit - ? ELSE 0 END WHERE phone=?", (j["discount"], j["discount"], j["phone"]))
    c = q("SELECT * FROM customers WHERE phone=?", (j["phone"],), one=True)
    if c and c["referred_by"] and q("SELECT COUNT(*) n FROM jobs WHERE phone=? AND status='done'", (j["phone"],), one=True)["n"] == 1:
        ex("UPDATE customers SET credit = credit + 50 WHERE ref_code=?", (c["referred_by"],))   # the friend who referred also saves ৳50


def money(j):
    gross = j["labour"] + j["travel"] + j["night"]
    mech = round(gross * (1 - COMMISSION))
    return {"gross": gross, "mechanic": mech, "mechmate": gross - mech - j["discount"],
            "customer": gross - j["discount"] + j["parts"]}


def job_view(j):
    m = q("SELECT * FROM mechanics WHERE id=?", (j["mechanic_id"],), one=True) if j["mechanic_id"] else None
    rating = round(m["rating_sum"] / m["rating_count"], 1) if m and m["rating_count"] else None
    done = parse(j["done_at"])
    return {"code": j["code"], "status": j["status"], "label": STATUS_LABEL[j["status"]], "step": FLOW.index(j["status"]) if j["status"] in FLOW else -1,
            "mechanic": {"name": m["name"], "rating": rating, "jobs": m["jobs_done"], "phone": m["phone"]} if m else None,
            "eta": j["eta_min"], "assigned_at": j["assigned_at"], "money": money(j),
            "open_left": open_left(j) if j["status"] == "searching" else 0,
            "warranty_until": iso(done + timedelta(days=7)) if done else None}


# ---------------------------------------------------------------- customer pages
@app.route("/")
def home():
    stats = q("""SELECT COUNT(*) n, ROUND(AVG(rating),1) r FROM jobs WHERE status='done'""", one=True)
    online = q("SELECT COUNT(*) c FROM mechanics WHERE verified=1 AND online=1", one=True)["c"]
    return render_template("home.html", stats=stats, online=online)


@app.route("/book", methods=["GET", "POST"])
def book():
    me = current_customer()
    if request.method == "GET":
        v = request.args.get("v") or (me["saved_vehicle"] if me and me["saved_vehicle"] else "bike")
        return render_template("book.html", v=v, s=request.args.get("s", "plug"),
                               area=request.args.get("a") or (me["saved_area"] if me else None))
    f = request.form
    phone = me["phone"] if me else clean_phone(f.get("phone"))
    name = (f.get("name") or "").strip()[:60]
    lat = f.get("lat", type=float)
    lng = f.get("lng", type=float)
    if not phone or not name:
        flash("Please give your name and an 11-digit mobile number (01XXXXXXXXX).", "error")
        return redirect(url_for("book", v=f.get("vehicle"), s=f.get("service")))
    qt = quote(f.get("vehicle"), f.get("service"), f.get("area"), lat, lng, phone, f.get("code"))
    if not qt["ok"]:
        flash(qt["error"], "error")
        return redirect(url_for("book"))
    cust = q("SELECT * FROM customers WHERE phone=?", (phone,), one=True)
    code_in = (f.get("code") or "").strip().upper()
    if not cust:
        referred = code_in if (qt["note"] or "").startswith("Referral from") else None
        ex("INSERT INTO customers (phone, name, ref_code, referred_by, created_at) VALUES (?,?,?,?,?)",
           (phone, name, "RIDER-" + new_code(5), referred, iso(now())))
    point = location_of(f.get("area"), lat, lng)
    code = new_code()
    jid = ex("""INSERT INTO jobs (code, created_at, name, phone, vehicle, service, area, landmark, lat, lng, km, labour, travel, night,
                 discount, discount_note, pay_method, status, pass_id, promo) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'searching', ?,?)""",
             (code, iso(now()), name, phone, f["vehicle"], f["service"], f["area"], (f.get("landmark") or "")[:120], point[0], point[1],
              qt["km"], qt["labour"], qt["travel"], qt["night"], qt["discount"], qt["note"] if qt["discount"] else None,
              f.get("pay") if f.get("pay") in ("Cash", "bKash", "Nagad", "Bangla QR") else "Cash", qt["pass_id"], code_in or None))
    # the request now shows to every free mechanic; if nobody accepts within OPEN_SECONDS it is auto-assigned
    if me:
        ex("UPDATE customers SET saved_vehicle=?, saved_area=? WHERE phone=?", (f["vehicle"], f["area"], phone))
    session.setdefault("my_jobs", [])
    session["my_jobs"] = ([code] + session["my_jobs"])[:10]
    return redirect(url_for("job", code=code))


@app.route("/job/<code>")
def job(code):
    j = q("SELECT * FROM jobs WHERE code=?", (code.upper(),), one=True) or abort(404)
    j = autopilot(j)
    return render_template("job.html", j=j, v=job_view(j), svc=SVC[j["service"]],
                           cust=q("SELECT * FROM customers WHERE phone=?", (j["phone"],), one=True),
                           warranty_ok=j["status"] == "done" and not j["warranty_of"] and parse(j["done_at"]) + timedelta(days=7) > now())


@app.route("/job/<code>/cancel", methods=["POST"])
def cancel(code):
    j = q("SELECT * FROM jobs WHERE code=?", (code,), one=True) or abort(404)
    if j["status"] in ("searching", "assigned", "on_the_way"):
        ex("UPDATE jobs SET status='cancelled', cancelled_at=? WHERE id=?", (iso(now()), j["id"]))
        flash("Your request was cancelled. No charge.", "ok")
    return redirect(url_for("job", code=code))


@app.route("/job/<code>/rate", methods=["POST"])
def rate(code):
    j = q("SELECT * FROM jobs WHERE code=?", (code,), one=True) or abort(404)
    r = request.form.get("rating", type=int)
    if j["status"] == "done" and not j["rating"] and r in (1, 2, 3, 4, 5):
        ex("UPDATE jobs SET rating=?, review=? WHERE id=?", (r, (request.form.get("review") or "")[:300], j["id"]))
        ex("UPDATE mechanics SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE id=?", (r, j["mechanic_id"]))
        flash("Thank you for rating your mechanic.", "ok")
    return redirect(url_for("job", code=code))


@app.route("/job/<code>/warranty", methods=["POST"])
def warranty(code):
    j = q("SELECT * FROM jobs WHERE code=?", (code,), one=True) or abort(404)
    if j["status"] != "done" or j["warranty_of"] or parse(j["done_at"]) + timedelta(days=7) < now():
        flash("This job is not covered by the 7-day warranty.", "error")
        return redirect(url_for("job", code=code))
    new = new_code()
    jid = ex("""INSERT INTO jobs (code, created_at, name, phone, vehicle, service, area, landmark, lat, lng, km, labour, travel, night,
                 discount, discount_note, pay_method, status, warranty_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,0,0,'7-day warranty: free redo',?, 'searching', ?)""",
             (new, iso(now()), j["name"], j["phone"], j["vehicle"], j["service"], j["area"], j["landmark"], j["lat"], j["lng"], j["km"], j["pay_method"], j["id"]))
    m = q("SELECT * FROM mechanics WHERE id=? AND online=1 AND verified=1", (j["mechanic_id"],), one=True)
    if m:
        ex("UPDATE jobs SET status='assigned', mechanic_id=?, assigned_at=?, eta_min=? WHERE id=?", (m["id"], iso(now()), eta_minutes(j["km"]), jid))
    else:
        dispatch(jid)
    flash("Warranty claim opened. The repair will be redone free of charge.", "ok")
    return redirect(url_for("job", code=new))


@app.route("/track", methods=["GET", "POST"])
def track():
    if request.method == "POST":
        code = (request.form.get("code") or "").strip().upper()
        if q("SELECT 1 FROM jobs WHERE code=?", (code,), one=True):
            return redirect(url_for("job", code=code))
        flash("No job found with that code.", "error")
    mine = [q("SELECT * FROM jobs WHERE code=?", (c,), one=True) for c in session.get("my_jobs", [])]
    return render_template("track.html", mine=[m for m in mine if m])


@app.route("/pass", methods=["GET", "POST"])
def rider_pass():
    if request.method == "POST":
        f = request.form
        phone, name, vehicle = clean_phone(f.get("phone")), (f.get("name") or "").strip()[:60], f.get("vehicle")
        if not phone or not name or vehicle not in PASS_PRICE:
            flash("Please fill in your name, mobile number and vehicle.", "error")
            return redirect(url_for("rider_pass"))
        if active_pass(phone, vehicle):
            flash("You already have an active Rider Pass for this vehicle.", "error")
            return redirect(url_for("rider_pass"))
        if not q("SELECT 1 FROM customers WHERE phone=?", (phone,), one=True):
            ex("INSERT INTO customers (phone, name, ref_code, created_at) VALUES (?,?,?,?)", (phone, name, "RIDER-" + new_code(5), iso(now())))
        pid = ex("INSERT INTO passes (phone, vehicle, price, bought_at, expires_at, free_left, pay_method) VALUES (?,?,?,?,?,2,?)",
                 (phone, vehicle, PASS_PRICE[vehicle], iso(now()), iso(now() + timedelta(days=365)), f.get("pay", "bKash")))
        session["pass_id"] = pid
        return redirect(url_for("rider_pass", done=1))
    p = q("SELECT * FROM passes WHERE id=?", (session.get("pass_id"),), one=True) if request.args.get("done") else None
    return render_template("pass.html", p=p)


# ---------------------------------------------------------------- optional customer accounts
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        f = request.form
        phone, name, pw = clean_phone(f.get("phone")), (f.get("name") or "").strip()[:60], f.get("password") or ""
        if not phone or not name or len(pw) < 6:
            flash("Please give your name, an 11-digit mobile number and a password of at least 6 characters.", "error")
            return redirect(url_for("signup"))
        c = q("SELECT * FROM customers WHERE phone=?", (phone,), one=True)
        if c and c["password_hash"]:
            flash("That number already has an account. Please log in.", "error")
            return redirect(url_for("login"))
        if c:   # a rider who booked as a guest before: their jobs, pass and referral credit carry over
            ex("UPDATE customers SET name=?, password_hash=? WHERE phone=?", (name, generate_password_hash(pw), phone))
        else:
            ex("INSERT INTO customers (phone, name, ref_code, created_at, password_hash) VALUES (?,?,?,?,?)",
               (phone, name, "RIDER-" + new_code(5), iso(now()), generate_password_hash(pw)))
        last = q("SELECT vehicle, area FROM jobs WHERE phone=? ORDER BY id DESC LIMIT 1", (phone,), one=True)
        if last:
            ex("UPDATE customers SET saved_vehicle=?, saved_area=? WHERE phone=?", (last["vehicle"], last["area"], phone))
        session["cust_phone"] = phone
        flash(f"Welcome to Mechmate, {name.split()[0]}!", "ok")
        nxt = request.args.get("next", "")
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("account"))
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        c = q("SELECT * FROM customers WHERE phone=?", (clean_phone(request.form.get("phone")),), one=True)
        if c and c["password_hash"] and check_password_hash(c["password_hash"], request.form.get("password", "")):
            session["cust_phone"] = c["phone"]
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("account"))
        flash("Wrong mobile number or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.pop("cust_phone", None)
    return redirect(url_for("home"))


@app.route("/account")
def account():
    me = current_customer()
    if not me:
        return redirect(url_for("login", next=url_for("account")))
    jobs = q("SELECT * FROM jobs WHERE phone=? ORDER BY id DESC LIMIT 30", (me["phone"],))
    jobs = [autopilot(j) if j["status"] not in ("done", "cancelled") else j for j in jobs]
    passes = q("SELECT * FROM passes WHERE phone=? AND expires_at > ? ORDER BY id DESC", (me["phone"], iso(now())))
    done = [j for j in jobs if j["status"] == "done"]
    spent = sum(money(j)["customer"] for j in done)
    friends = q("SELECT COUNT(*) n FROM customers WHERE referred_by=?", (me["ref_code"],), one=True)["n"]
    return render_template("account.html", jobs=jobs, passes=passes, done=len(done), spent=spent, friends=friends, SVC=SVC, money=money)


# ---------------------------------------------------------------- JSON API (used by the pages)
@app.route("/api/quote", methods=["POST"])
def api_quote():
    d = request.get_json(silent=True) or {}
    lat, lng = d.get("lat"), d.get("lng")
    try:
        lat = float(lat) if lat not in (None, "") else None
        lng = float(lng) if lng not in (None, "") else None
    except ValueError:
        lat = lng = None
    return jsonify(quote(d.get("vehicle"), d.get("service"), d.get("area"), lat, lng, d.get("phone"), d.get("code")))


@app.route("/api/job/<code>")
def api_job(code):
    j = q("SELECT * FROM jobs WHERE code=?", (code.upper(),), one=True) or abort(404)
    return jsonify(job_view(autopilot(j)))


@app.route("/healthz")
def healthz():
    q("SELECT 1")
    return {"ok": True, "time": iso(now())}


# ---------------------------------------------------------------- mechanic app
def mech_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("mech_id"):
            return redirect(url_for("mech_login"))
        return f(*a, **k)
    return w


@app.route("/mechanic/login", methods=["GET", "POST"])
def mech_login():
    if request.method == "POST":
        m = q("SELECT * FROM mechanics WHERE phone=?", (clean_phone(request.form.get("phone")),), one=True)
        if m and check_password_hash(m["pin_hash"], request.form.get("pin", "")):
            session["mech_id"] = m["id"]
            return redirect(url_for("mech_home"))
        flash("Wrong mobile number or PIN.", "error")
    return render_template("mech_login.html")


@app.route("/mechanic/logout", methods=["POST"])
def mech_logout():
    session.pop("mech_id", None)
    return redirect(url_for("home"))


@app.route("/mechanic")
@mech_required
def mech_home():
    m = q("SELECT * FROM mechanics WHERE id=?", (session["mech_id"],), one=True)
    current = q("SELECT * FROM jobs WHERE mechanic_id=? AND status IN ('assigned','on_the_way','arrived','working') ORDER BY id DESC", (m["id"],))
    current = [autopilot(j) for j in current]
    current = [j for j in current if j["status"] not in ("done", "cancelled")]
    history = q("SELECT * FROM jobs WHERE mechanic_id=? AND status='done' ORDER BY done_at DESC LIMIT 15", (m["id"],))
    week_start = (now() - timedelta(days=(now().weekday() + 1) % 7)).replace(hour=0, minute=0, second=0)   # weeks run to Sunday payday
    week = [j for j in q("SELECT * FROM jobs WHERE mechanic_id=? AND status='done'", (m["id"],)) if parse(j["done_at"]) >= week_start]
    earn = sum(money(j)["mechanic"] for j in week)
    offers = open_requests(m)
    return render_template("mech.html", m=m, current=current, history=history, week=len(week), earn=earn, money=money, SVC=SVC,
                           offers=offers, OPEN_SECONDS=OPEN_SECONDS)


@app.route("/mechanic/feed")
@mech_required
def mech_feed():
    """Small poll for the mechanic page: it reloads when the set of open requests or its own job changes."""
    m = q("SELECT * FROM mechanics WHERE id=?", (session["mech_id"],), one=True)
    mine = q("SELECT id, status FROM jobs WHERE mechanic_id=? AND status IN ('assigned','on_the_way','arrived','working')", (m["id"],))
    for j in mine:
        autopilot(q("SELECT * FROM jobs WHERE id=?", (j["id"],), one=True))
    mine = q("SELECT id, status FROM jobs WHERE mechanic_id=? AND status IN ('assigned','on_the_way','arrived','working')", (m["id"],))
    offers = open_requests(m)
    key = ",".join(f"{j['id']}:{j['status']}" for j in mine) + "|" + ",".join(str(j["id"]) for _, _, j in offers)
    return jsonify({"key": key, "offers": len(offers)})


@app.route("/mechanic/request/<int:jid>/<action>", methods=["POST"])
@mech_required
def mech_request(jid, action):
    m = q("SELECT * FROM mechanics WHERE id=?", (session["mech_id"],), one=True)
    j = q("SELECT * FROM jobs WHERE id=?", (jid,), one=True) or abort(404)
    if action == "accept":
        if not m["online"]:
            ex("UPDATE mechanics SET online=1 WHERE id=?", (m["id"],))   # accepting a job puts the mechanic online
            m = q("SELECT * FROM mechanics WHERE id=?", (m["id"],), one=True)
        if q("SELECT 1 FROM jobs WHERE mechanic_id=? AND status IN ('assigned','on_the_way','arrived','working')", (m["id"],), one=True):
            flash("Finish your current job first.", "error")
        elif j["vehicle"] not in m["vehicles"].split(","):
            flash("This job is for a vehicle you don't service.", "error")
        elif take_job(jid, m):
            flash(f"Job {j['code']} is yours. Head to {j['area']}{', ' + j['landmark'] if j['landmark'] else ''}. The customer has your name and number.", "ok")
        else:
            flash("Another mechanic accepted this job first.", "error")
    elif action == "skip" and j["status"] == "searching":
        ex("UPDATE jobs SET declined = declined || CAST(? AS TEXT) || ',' WHERE id=?", (str(m["id"]), jid))
    return redirect(url_for("mech_home"))


@app.route("/mechanic/online", methods=["POST"])
@mech_required
def mech_online():
    ex("UPDATE mechanics SET online = 1 - online WHERE id=?", (session["mech_id"],))
    return redirect(url_for("mech_home"))


@app.route("/mechanic/job/<int:jid>/<action>", methods=["POST"])
@mech_required
def mech_action(jid, action):
    j = q("SELECT * FROM jobs WHERE id=? AND mechanic_id=?", (jid, session["mech_id"]), one=True) or abort(404)
    t = iso(now())
    moves = {"accept": ("assigned", "on_the_way", "accepted_at"), "arrive": ("on_the_way", "arrived", "arrived_at"),
             "start": ("arrived", "working", "started_at"), "finish": ("working", "done", "done_at")}
    if action == "decline" and j["status"] == "assigned":
        ex("UPDATE jobs SET declined = declined || CAST(? AS TEXT) || ',', manual=1 WHERE id=?", (str(session["mech_id"]), jid))
        dispatch(jid)
        flash("Job passed to the next nearest mechanic.", "ok")
    elif action in moves and j["status"] == moves[action][0]:
        if action == "finish":
            parts = max(0, request.form.get("parts", 0, type=int) or 0)
            ex("UPDATE jobs SET parts=?, parts_note=? WHERE id=?", (parts, (request.form.get("parts_note") or "")[:120], jid))
        ex(f"UPDATE jobs SET status=?, {moves[action][2]}=?, manual=1 WHERE id=?", (moves[action][1], t, jid))
        if action == "finish":
            finish(jid)
            flash("Service done. The customer has their receipt and 7-day warranty.", "ok")
    return redirect(url_for("mech_home"))


# ---------------------------------------------------------------- admin dashboard (formerly "ops"; old /ops links still work)
@app.route("/ops")
@app.route("/ops/<path:rest>")
def ops_old(rest=""):
    return redirect(url_for("ops"))


def ops_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("ops"):
            return redirect(url_for("ops_login"))
        return f(*a, **k)
    return w


@app.route("/admin/login", methods=["GET", "POST"])
def ops_login():
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""), OPS_PASSWORD):
            session["ops"] = True
            return redirect(url_for("ops"))
        flash("Wrong password.", "error")
    return render_template("ops_login.html", demo=os.environ.get("OPS_PASSWORD") is None)


@app.route("/admin/logout", methods=["POST"])
def ops_logout():
    session.pop("ops", None)
    return redirect(url_for("home"))


@app.route("/admin")
@ops_required
def ops():
    for j in q("SELECT * FROM jobs WHERE status NOT IN ('done','cancelled')"):
        autopilot(j)
    jobs = q("""SELECT j.*, m.name mname FROM jobs j LEFT JOIN mechanics m ON m.id=j.mechanic_id ORDER BY j.id DESC LIMIT 40""")
    live = [j for j in jobs if j["status"] not in ("done", "cancelled")]
    done = q("SELECT * FROM jobs WHERE status='done'")
    gross = sum(money(j)["gross"] for j in done)
    mm = sum(money(j)["mechmate"] for j in done)
    arr = [(parse(j["arrived_at"]) - parse(j["created_at"])).total_seconds() / 60 for j in done if j["arrived_at"]]
    rated = [j["rating"] for j in done if j["rating"]]
    within30 = sum(1 for a in arr if a <= 30)
    passes = q("SELECT COUNT(*) n, COALESCE(SUM(price),0) s FROM passes", one=True)
    by_area = q("SELECT area, COUNT(*) n FROM jobs WHERE status='done' GROUP BY area ORDER BY n DESC")
    by_svc = q("SELECT service, COUNT(*) n FROM jobs WHERE status='done' GROUP BY service ORDER BY n DESC")
    mechs = q("""SELECT m.*, (SELECT COUNT(*) FROM jobs j WHERE j.mechanic_id=m.id AND j.status IN ('assigned','on_the_way','arrived','working')) busy
                 FROM mechanics m ORDER BY m.area, m.name""")
    k = {"jobs": len(done), "live": len(live), "gross": gross, "mechmate": mm, "payout": sum(money(j)["mechanic"] for j in done),
         "rating": round(sum(rated) / len(rated), 2) if rated else None, "arrive": round(sum(arr) / len(arr)) if arr else None,
         "within30": round(100 * within30 / len(arr)) if arr else None, "passes": passes["n"], "pass_rev": passes["s"],
         "customers": q("SELECT COUNT(*) c FROM customers", one=True)["c"], "online": sum(1 for m in mechs if m["online"] and m["verified"])}
    return render_template("ops.html", k=k, jobs=jobs, live=live, mechs=mechs, by_area=by_area, by_svc=by_svc, SVC=SVC,
                           autopilot=setting("autopilot") == "1", money=money)


@app.route("/admin/job/<int:jid>", methods=["POST"])
@ops_required
def ops_job(jid):
    j = q("SELECT * FROM jobs WHERE id=?", (jid,), one=True) or abort(404)
    act = request.form.get("action")
    if act == "assign" and j["status"] in ("searching", "assigned", "on_the_way"):
        m = q("SELECT * FROM mechanics WHERE id=?", (request.form.get("mechanic_id", type=int),), one=True)
        if m:
            ex("UPDATE jobs SET status='assigned', mechanic_id=?, assigned_at=?, eta_min=?, manual=0 WHERE id=?",
               (m["id"], iso(now()), eta_minutes(km_between((j["lat"], j["lng"]), (m["lat"], m["lng"]))), jid))
    elif act == "cancel" and j["status"] not in ("done", "cancelled"):
        ex("UPDATE jobs SET status='cancelled', cancelled_at=? WHERE id=?", (iso(now()), jid))
    return redirect(url_for("ops"))


@app.route("/admin/mechanic", methods=["POST"])
@ops_required
def ops_mechanic():
    f = request.form
    if f.get("action") == "add":
        phone = clean_phone(f.get("phone"))
        if not phone or not f.get("name") or f.get("area") not in AREAS or len(f.get("pin", "")) < 4:
            flash("Name, a valid mobile number, an area and a 4+ digit PIN are needed.", "error")
        elif q("SELECT 1 FROM mechanics WHERE phone=?", (phone,), one=True):
            flash("A mechanic with that number already exists.", "error")
        else:
            la, lo, _ = AREAS[f["area"]]
            ex("INSERT INTO mechanics (name, phone, pin_hash, area, vehicles, lat, lng, verified, online, joined_at) VALUES (?,?,?,?,?,?,?,1,1,?)",
               (f["name"].strip()[:60], phone, generate_password_hash(f["pin"]), f["area"], f.get("vehicles", "bike,car"), la, lo, iso(now())))
            flash("Mechanic added. They can log in now and will see every new request.", "ok")
    else:
        mid = f.get("id", type=int)
        if f.get("action") == "verify":
            ex("UPDATE mechanics SET verified = 1 - verified WHERE id=?", (mid,))
        elif f.get("action") == "online":
            ex("UPDATE mechanics SET online = 1 - online WHERE id=?", (mid,))
    return redirect(url_for("ops") + "#mechanics")


@app.route("/admin/autopilot", methods=["POST"])
@ops_required
def ops_autopilot():
    ex("INSERT INTO settings (key, value) VALUES ('autopilot', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", ("0" if setting("autopilot") == "1" else "1",))
    return redirect(url_for("ops"))


@app.errorhandler(404)
def not_found(_):
    return render_template("message.html", title="Not found", text="We couldn't find that page or job code."), 404


@app.errorhandler(400)
def bad(e):
    return render_template("message.html", title="Please try again", text=getattr(e, "description", "Bad request")), 400


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=False)
