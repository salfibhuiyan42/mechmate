# Mechmate

Roadside mechanic marketplace for Dhaka, built from the MKT330 (Group 6, North South University) e-business plan.
A rider tells Mechmate what's wrong and where they are, sees a low price before booking, and the nearest verified
mechanic is sent. This is a demo: no real payments are taken and the mechanics are fictional.

## What it does

- **Riders** (`/book`): choose motorcycle or car, the problem, the area and a map pin. The price is shown live:
  - labour comes from the plan's price list;
  - travel is free up to 5 km, then ৳20/km;
  - there is a ৳150 night charge from 10 pm to 6 am;
  - MECH100 takes ৳100 off a first job, and a referral code takes ৳50 off.
- **Tracking** (`/job/<code>`): shows the mechanic's name, rating and arrival time, updating live. When the job is done it shows:
  - a digital receipt with any parts used;
  - a 7-day warranty with a one-tap free redo;
  - a star rating and the rider's own referral code.
- **Optional rider accounts** (`/signup`, `/login`, `/account`):
  - booking never requires an account;
  - an account saves the vehicle and area, keeps job history with "Book again", and shows the Rider Pass, referral code and credit;
  - signing up with a number already used as a guest brings that number's past jobs into the account.
- **Rider Pass** (`/pass`): ৳499 a year for a motorcycle or ৳999 for a car. It gives 2 free jump-starts or flat repairs and removes the night charge.
- **Mechanics** (`/mechanic`):
  - go online or offline;
  - a new booking shows on every mechanic's screen at the same time with a 3-minute countdown; they can Accept or Skip, and the first to accept gets the job;
  - if nobody accepts within 3 minutes, the nearest free mechanic is assigned automatically, and in demo mode autopilot then completes the job;
  - a job accepted by hand never moves by itself: the mechanic taps I've arrived, Start repair, then **Service done** (with the parts cost);
  - see their 85% earnings for the week.
  - Demo logins are 01700000001 to 01700000012, PIN 1234.
- **Admin** (`/admin`):
  - live jobs, with manual assign and cancel;
  - KPIs from the plan: average rating, arrival time, % reached within 30 minutes, labour billed, the 85% payout, and commission after promos;
  - add, verify or take mechanics offline;
  - a "demo autopilot" switch that moves jobs along by themselves when no mechanic is logged in.

## Run locally

```
pip install -r requirements.txt
python app.py            # http://127.0.0.1:5050, admin password: mechmate-ops
```

## Deploy (Render)

`render.yaml` sets up a free Python web service:
- it runs `gunicorn` with a `/healthz` health check;
- it generates `SECRET_KEY` and `OPS_PASSWORD` itself; the admin password can be read in Render under Environment.

Set `MECHMATE_WHATSAPP` (for example `8801XXXXXXXXX`) to show a "Book on WhatsApp" button.

Two limits of the free plan:
- The SQLite database lives on the instance's disk, so it resets to the demo data whenever the service restarts or is redeployed.
- A free Render service sleeps after 15 minutes without traffic. An UptimeRobot HTTP monitor on `/healthz` every 5 minutes keeps it awake.

## Bot protection (Cloudflare Turnstile)

The booking, Rider Pass, sign-up, customer login, mechanic login and admin login forms show Cloudflare's Turnstile check when
`TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET` are set (Cloudflare dashboard → Turnstile → Add widget, hostname `mechmatebd.onrender.com`).
The server checks every token with Cloudflare before it accepts the form. Without the two keys the check is off.

## Data storage

Set `DATABASE_URL` (a Neon / Postgres connection string) in Render's Environment settings so mechanics, bookings and customers survive deploys and restarts. Without it the app uses a local SQLite file, which Render's free plan wipes on every deploy.
