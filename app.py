"""Mewar Tour & Travels - Flask backend (SQLite)."""
import csv, io, os, re, smtplib, sqlite3, threading, time, hmac
from datetime import date, datetime
from email.message import EmailMessage
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, g, jsonify, redirect, render_template,
                   request, send_from_directory, url_for)

BASE = Path(__file__).parent


def load_env():  # chhota .env reader (extra package nahi chahiye)
    p = BASE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = re.split(r"\s+#", v, maxsplit=1)[0].strip()  # "pass#123" safe, "val  # note" comment
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            os.environ.setdefault(k.strip(), v)


load_env()
DB_PATH = os.environ.get("DB_PATH", str(BASE / "bookings.db"))
CARS = {"Maruti Suzuki Dzire": 4, "Maruti Suzuki Ertiga": 6}
TRIP_TYPES = ["One Way", "Round Trip", "Full Day Rental", "Airport Transfer"]
STATUSES = ["New", "Confirmed", "Completed", "Cancelled"]
CITIES = ["Udaipur", "Jaipur", "Jodhpur", "Jaisalmer", "Chittorgarh", "Kumbhalgarh", "Bikaner"]

app = Flask(__name__, template_folder=str(BASE / "templates"))
_proxies = int(os.environ.get("TRUSTED_PROXIES", 0) or 0)  # Render/Railway par 1 rakho
if _proxies:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxies)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024  # bade requests reject


# ---------------- database ----------------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def init_db():
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS bookings(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            name TEXT, mobile TEXT, email TEXT, trip_type TEXT,
            pickup TEXT, drop_loc TEXT, journey_date TEXT, pickup_time TEXT,
            return_date TEXT, car TEXT, passengers INTEGER, message TEXT,
            status TEXT NOT NULL DEFAULT 'New', ip TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS reviews(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            name TEXT, city TEXT, rating INTEGER, comment TEXT,
            approved INTEGER NOT NULL DEFAULT 0, ip TEXT)""")


init_db()



# ---------------- validation (frontend jaisa hi, par server par) ----------------
def clean(s, n=200):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def validate(d):
    v = {k: clean(d.get(k), 500 if k == "message" else 120) for k in
         ["name", "mobile", "email", "tripType", "pickup", "drop", "date", "time",
          "returnDate", "car", "message"]}
    v["passengers"] = d.get("passengers")
    e = {}
    if len(v["name"]) < 2:
        e["name"] = "Please enter your full name."
    digits = re.sub(r"^(\+91|91|0)", "", re.sub(r"[\s-]", "", v["mobile"]))
    if not re.fullmatch(r"[6-9]\d{9}", digits):
        e["mobile"] = "Enter a valid 10-digit Indian mobile number."
    v["mobile"] = digits
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", v["email"]):
        e["email"] = "Enter a valid email address."
    if v["tripType"] not in TRIP_TYPES:
        e["tripType"] = "Invalid trip type."
    if not v["pickup"]:
        e["pickup"] = "Pickup location is required."
    if not v["drop"]:
        e["drop"] = "Drop location is required."
    elif v["pickup"].lower() == v["drop"].lower() and v["tripType"] != "Full Day Rental":
        e["drop"] = "Pickup and drop locations should be different."

    def parse(s):
        try:
            return date.fromisoformat(s)
        except ValueError:
            return None

    jd, rd = parse(v["date"]), parse(v["returnDate"]) if v["returnDate"] else None
    if not jd:
        e["date"] = "Select your journey date."
    elif jd < date.today():
        e["date"] = "Journey date cannot be in the past."
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v["time"]):
        e["time"] = "Select a pickup time."
    if v["tripType"] == "Round Trip" and not rd:
        e["returnDate"] = "Return date is required for a round trip."
    if rd and jd and rd < jd:
        e["returnDate"] = "Return date cannot be before the journey date."
    seats = CARS.get(v["car"])
    if not seats:
        e["car"] = "Please select Dzire or Ertiga."
    try:
        p = v["passengers"]
        if isinstance(p, str) and p.strip().isdigit():
            p = int(p)
        if isinstance(p, bool) or not isinstance(p, int) or p < 1:
            raise ValueError
        v["passengers"] = p
        if seats and p > seats:
            e["passengers"] = f"{v['car'].split()[-1]} seats a maximum of {seats} passengers."
    except (TypeError, ValueError):
        e["passengers"] = "Enter number of passengers."
    return v, e


# ---------------- simple rate limit (per IP, 5 bookings / 10 min) ----------------
_hits = {}


def rate_limited(ip, limit=5, window=600):
    now = time.time()
    _hits[ip] = [t for t in _hits.get(ip, []) if now - t < window]
    if len(_hits[ip]) >= limit:
        return True
    _hits[ip].append(now)
    return False


# ---------------- email notify (optional) ----------------
def notify(ref, v):
    host, to = os.environ.get("SMTP_HOST"), os.environ.get("NOTIFY_EMAIL")
    if not (host and to):
        return
    def send():
        try:
            m = EmailMessage()
            m["Subject"] = f"New booking {ref} - {v['name']} ({v['pickup']} -> {v['drop']})"
            m["From"] = os.environ.get("SMTP_USER", to)
            m["To"] = to
            m.set_content("\n".join(f"{k}: {val}" for k, val in v.items()))
            with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)), timeout=15) as s:
                s.starttls()
                s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
                s.send_message(m)
        except Exception as ex:  # email fail hone se booking nahi rukni chahiye
            app.logger.warning("Email notify failed: %s", ex)
    threading.Thread(target=send, daemon=True).start()


# ---------------- public routes ----------------
@app.get("/")
def index():
    html = (BASE / "frontend" / "index.html").read_text(encoding="utf8")
    wa = os.environ.get("WHATSAPP_NUMBER", "")
    html = (html.replace("YOUR_WHATSAPP_NUMBER", wa)
                .replace("YOUR_PHONE_NUMBER", os.environ.get("BUSINESS_PHONE", ""))
                .replace("YOUR_EMAIL", os.environ.get("BUSINESS_EMAIL", "")))
    return Response(html, mimetype="text/html")


@app.get("/api/cars")
def api_cars():
    return jsonify([{"id": k, "seats": s} for k, s in CARS.items()])


@app.get("/api/cities")
def api_cities():
    return jsonify(CITIES)


@app.post("/api/bookings")
def create_booking():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, errors={"_": "Invalid request."}), 400
    if data.get("website"):  # honeypot: bots hi isse bharte hain
        return jsonify(ok=True, ref="MTT-000000")
    ip = request.remote_addr or ""
    if rate_limited(ip):
        return jsonify(ok=False, errors={"_": "Too many requests. Please try again later."}), 429
    v, errors = validate(data)
    if errors:
        return jsonify(ok=False, errors=errors), 422
    cur = db().execute(
        """INSERT INTO bookings(created_at,name,mobile,email,trip_type,pickup,drop_loc,
           journey_date,pickup_time,return_date,car,passengers,message,ip)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (datetime.now().isoformat(timespec="seconds"), v["name"], v["mobile"], v["email"],
         v["tripType"], v["pickup"], v["drop"], v["date"], v["time"], v["returnDate"],
         v["car"], v["passengers"], v["message"], ip))
    db().commit()
    ref = f"MTT-{cur.lastrowid:06d}"
    notify(ref, v)
    return jsonify(ok=True, ref=ref), 201


@app.get("/api/reviews")
def api_reviews():
    rows = db().execute("SELECT name, city, rating, comment FROM reviews "
                        "WHERE approved=1 ORDER BY id DESC LIMIT 30").fetchall()
    avg, cnt = db().execute("SELECT ROUND(AVG(rating),1), COUNT(*) FROM reviews WHERE approved=1").fetchone()
    return jsonify(reviews=[dict(r) for r in rows], avg=avg or 0, count=cnt)


@app.post("/api/reviews")
def create_review():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request."), 400
    if data.get("website"):  # honeypot
        return jsonify(ok=True)
    ip = request.remote_addr or ""
    if rate_limited("rev:" + ip, limit=3, window=3600):
        return jsonify(ok=False, error="Too many reviews. Please try later."), 429
    name, city = clean(data.get("name"), 60), clean(data.get("city"), 60)
    comment, rating = clean(data.get("comment"), 400), data.get("rating")
    if len(name) < 2:
        return jsonify(ok=False, error="Please enter your name."), 422
    if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
        return jsonify(ok=False, error="Please select a star rating."), 422
    if len(comment) < 10:
        return jsonify(ok=False, error="Review kam se kam 10 characters ka likhein."), 422
    db().execute("INSERT INTO reviews(created_at,name,city,rating,comment,ip) VALUES(?,?,?,?,?,?)",
                 (datetime.now().isoformat(timespec="seconds"), name, city, rating, comment, ip))
    db().commit()
    return jsonify(ok=True), 201


# ---------------- admin (HTTP Basic auth) ----------------

def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        user, pw = os.environ.get("ADMIN_USER", "admin"), os.environ.get("ADMIN_PASSWORD", "")
        auth = request.authorization
        ok = (pw and auth and hmac.compare_digest(auth.username or "", user)
              and hmac.compare_digest(auth.password or "", pw))
        if not ok:
            return Response("Admin login required (ADMIN_PASSWORD .env me set karo).", 401,
                            {"WWW-Authenticate": 'Basic realm="Mewar Admin"'})
        return fn(*a, **kw)
    return wrapper


def query_bookings(status=None):
    sql, args = "SELECT * FROM bookings", []
    if status in STATUSES:
        sql += " WHERE status=?"; args.append(status)
    return db().execute(sql + " ORDER BY id DESC", args).fetchall()


@app.get("/admin")
@admin_required
def admin():
    status = request.args.get("status")
    return render_template("admin.html", rows=query_bookings(status), statuses=STATUSES,
                           current=status, total=db().execute("SELECT COUNT(*) FROM bookings").fetchone()[0])


@app.post("/admin/status/<int:bid>")
@admin_required
def admin_status(bid):
    s = request.form.get("status")
    if s not in STATUSES:
        abort(400)
    cur = db().execute("UPDATE bookings SET status=? WHERE id=?", (s, bid))
    db().commit()
    if cur.rowcount == 0:
        abort(404)
    return redirect(request.referrer or url_for("admin"))


@app.post("/admin/delete/<int:bid>")
@admin_required
def admin_delete(bid):
    cur = db().execute("DELETE FROM bookings WHERE id=?", (bid,))
    db().commit()
    if cur.rowcount == 0:
        abort(404)
    return redirect(request.referrer or url_for("admin"))


@app.get("/admin/reviews")
@admin_required
def admin_reviews():
    rows = db().execute("SELECT * FROM reviews ORDER BY approved, id DESC").fetchall()
    return render_template("admin_reviews.html", rows=rows)


@app.post("/admin/reviews/<int:rid>/<action>")
@admin_required
def admin_review_action(rid, action):
    if action == "approve":
        db().execute("UPDATE reviews SET approved=1 WHERE id=?", (rid,))
    elif action == "hide":
        db().execute("UPDATE reviews SET approved=0 WHERE id=?", (rid,))
    elif action == "delete":
        db().execute("DELETE FROM reviews WHERE id=?", (rid,))
    else:
        abort(400)
    db().commit()
    return redirect(url_for("admin_reviews"))


@app.get("/admin/export.csv")
@admin_required
def admin_export():
    rows = query_bookings(request.args.get("status"))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(rows[0].keys() if rows else ["id"])
    for r in rows:
        w.writerow([("'" + str(x) if isinstance(x, str) and x[:1] in "=+-@" else x) for x in tuple(r)])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=bookings.csv"})


@app.get("/api/admin/bookings")
@admin_required
def admin_api():
    return jsonify([dict(r) for r in query_bookings(request.args.get("status"))])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
