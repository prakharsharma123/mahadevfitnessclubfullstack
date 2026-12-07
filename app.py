from dotenv import load_dotenv
load_dotenv()  # reads .env when running locally

from flask import Flask, render_template, request, redirect, session, jsonify, send_file, send_from_directory, url_for, flash, abort, make_response
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, date
from urllib.parse import quote
import os
import io
import calendar
from werkzeug.middleware.proxy_fix import ProxyFix

import github_storage

# ---------------- PATH SETUP ----------------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.environ.get('INSTANCE_PATH', os.path.join(BASE_DIR, 'instance'))
os.makedirs(INSTANCE_DIR, exist_ok=True)

# ---------------- APP SETUP ----------------
app = Flask(__name__)
# Render sits behind a proxy; this makes url_for(_external=True) produce https links
# (needed so the Google OAuth redirect URI matches exactly)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get('SECRET_KEY', 'change-this-secret-key')

# IMPORTANT: In production always set DATABASE_URL to a real Postgres DB
# (e.g. a free Neon.tech database). SQLite is only a local-dev fallback -
# Render's free-tier disk is wiped on every redeploy, so member data would
# be lost if left on SQLite there. See DEPLOYMENT_GUIDE.md.
import os

db_url = os.environ.get("DATABASE_URL") or "sqlite:///gym.db"
# Always use the psycopg (v3) driver for Postgres; it installs cleanly on new Python versions.
for prefix in ("postgres://", "postgresql://", "postgresql+psycopg2://"):
    if db_url.startswith(prefix):
        db_url = "postgresql+psycopg://" + db_url[len(prefix):]
        break

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config['PERMANENT_SESSION_LIFETIME'] = 60 * 24 * 3600  # members stay signed in for 60 days
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['MAX_CONTENT_LENGTH'] = 6 * 1024 * 1024  # 6MB upload cap

db = SQLAlchemy(app)

# ---------------- PLAN CONFIG ----------------
# Base plans (gym only). Cardio plans are generated below: base fee + 500 per month.
BASE_PLAN_MONTHS = {"1_month": 1, "3_month": 3, "6_month": 6, "1_year": 12}
BASE_PLAN_FEES = {"1_month": 700, "3_month": 1800, "6_month": 3000, "1_year": 6000}
BASE_PLAN_NAMES = {"1_month": "1 Month", "3_month": "3 Months", "6_month": "6 Months", "1_year": "1 Year"}
CARDIO_PER_MONTH = 500

PLAN_MONTHS, PLAN_FEES, PLAN_LABELS = {}, {}, {}
for _k, _m in BASE_PLAN_MONTHS.items():
    PLAN_MONTHS[_k], PLAN_FEES[_k], PLAN_LABELS[_k] = _m, BASE_PLAN_FEES[_k], BASE_PLAN_NAMES[_k]
    _c = _k + "_cardio"   # e.g. 1_month_cardio = 700 + 500, 1_year_cardio = 6000 + 12*500
    PLAN_MONTHS[_c] = _m
    PLAN_FEES[_c] = BASE_PLAN_FEES[_k] + _m * CARDIO_PER_MONTH
    PLAN_LABELS[_c] = BASE_PLAN_NAMES[_k] + " + Cardio"
# Order used in every dropdown
PLAN_CHOICES = [(k, PLAN_LABELS[k]) for k in PLAN_LABELS]


def plan_label(plan):
    return PLAN_LABELS.get(plan) or (plan or "").replace("_", " ").title()


def has_cardio(plan):
    return bool(plan) and plan.endswith("_cardio")


def ist_today():
    """Today's date in India (the server runs in UTC)."""
    from datetime import timedelta
    return (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()


def add_months(sourcedate, months, anchor_day=None):
    """Move a date forward by whole months, keeping the SAME day of month.
    anchor_day is the day the member's cycle is fixed on (e.g. 30). Short months
    use their last day (30 Jan -> 28/29 Feb) but the cycle goes back to the anchor
    day afterwards (28 Feb -> 30 Mar), so the date never drifts."""
    anchor = anchor_day or sourcedate.day
    month = sourcedate.month - 1 + months
    year = sourcedate.year + month // 12
    month = month % 12 + 1
    day = min(anchor, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def parse_ymd(txt):
    return datetime.strptime(txt, "%Y-%m-%d").date()


def member_expiry(m):
    """Expiry date of the member's current paid period (None if not set up)."""
    last = parse_ymd(m.last_fee_date)
    return add_months(last, PLAN_MONTHS.get(m.plan, 1), m.anchor_day)


def paid_today(m, today_str):
    """True if this member was marked paid today (old rows fall back to last_fee_date)."""
    if not m.payment_done:
        return False
    return (m.paid_on or m.last_fee_date) == today_str


def apply_payment(m, today):
    """Record a payment WITHOUT using the payment date as the new start.
    The next period starts on the old expiry date (same day of month, only the month
    changes). If the member was away for several periods, skip forward to the latest
    cycle date that is not in the future, so nobody is charged for months they missed
    and nobody gets free days either. Returns False if already marked paid today."""
    today_str = today.strftime("%Y-%m-%d")
    if paid_today(m, today_str):
        return False
    months = PLAN_MONTHS.get(m.plan, 1)
    try:
        last = parse_ymd(m.last_fee_date)
        anchor = m.anchor_day or last.day
        start = add_months(last, months, anchor)          # = old expiry date
        while add_months(start, months, anchor) <= today:  # skip fully missed periods
            start = add_months(start, months, anchor)
    except Exception:                                      # no valid last date: start today
        start, anchor = today, today.day
    m.last_fee_date = start.strftime("%Y-%m-%d")
    m.anchor_day = anchor
    m.payment_done = True
    m.paid_on = today_str
    return True


# ---------------- DATABASE MODEL ----------------
class Member(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(15), nullable=False)
    fees = db.Column(db.Integer, default=0)
    joining_date = db.Column(db.String(20))
    last_fee_date = db.Column(db.String(20))
    plan = db.Column(db.String(20))
    anchor_day = db.Column(db.Integer)         # fixed day of month for renewals
    paid_on = db.Column(db.String(20))         # YYYY-MM-DD the payment was recorded
    payment_done = db.Column(db.Boolean, default=False)
    photo_url = db.Column(db.String(300))     # public jsDelivr/GitHub URL
    photo_path = db.Column(db.String(300))    # path inside the GitHub repo (for deletes)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # --- Client (public) accounts: filled when a member signs up with Google ---
    email = db.Column(db.String(150), index=True)
    google_id = db.Column(db.String(60), index=True)
    picture_url = db.Column(db.String(500))
    source = db.Column(db.String(10), default='admin')  # 'admin' = added by owner, 'self' = signed up online
    # Row is only ever removed by an explicit admin action on /delete/<id>.
    # There is no automatic expiry/cleanup anywhere in this app.


class Attendance(db.Model):
    """One row per member per day. The unique constraint blocks double check-ins."""
    id = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey('member.id', ondelete='CASCADE'), nullable=False, index=True)
    day = db.Column(db.String(10), nullable=False, index=True)   # YYYY-MM-DD, India time
    checkin_time = db.Column(db.DateTime, default=datetime.utcnow)
    member = db.relationship('Member', backref=db.backref('attendance', cascade='all, delete-orphan'))
    __table_args__ = (db.UniqueConstraint('member_id', 'day', name='uq_member_day'),)


class Announcement(db.Model):
    """Public message written by the admin; shown on every member's page."""
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    body = db.Column(db.Text, nullable=False)
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Payment(db.Model):
    """One UPI payment attempt (QR session) for a member's fees."""
    id = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey("member.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = db.Column(db.String(30), unique=True)
    amount = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(12), default="pending", index=True)  # pending, submitted, paid, expired, rejected
    utr = db.Column(db.String(20), index=True)
    attempts = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime)
    submitted_at = db.Column(db.DateTime)
    paid_at = db.Column(db.DateTime)


def upgrade_schema():
    """create_all() never adds columns to an existing table, so add the new
    Member columns by hand. Safe to run on every start (skips if present)."""
    from sqlalchemy import inspect, text
    insp = inspect(db.engine)
    have = {c['name'] for c in insp.get_columns('member')}
    wanted = {'email': 'VARCHAR(150)', 'google_id': 'VARCHAR(60)',
              'picture_url': 'VARCHAR(500)', 'source': "VARCHAR(10) DEFAULT 'admin'",
              'anchor_day': 'INTEGER', 'paid_on': 'VARCHAR(20)'}
    with db.engine.begin() as conn:
        for col, ddl in wanted.items():
            if col not in have:
                conn.execute(text(f'ALTER TABLE member ADD COLUMN {col} {ddl}'))


with app.app_context():
    db.create_all()
    upgrade_schema()


# ---------------- WHATSAPP MESSAGE ----------------
def plan_extra(plan):
    """Fee breakdown shown in messages when the plan includes cardio."""
    if not has_cardio(plan):
        return ""
    base = plan[:-len("_cardio")]
    months = BASE_PLAN_MONTHS[base]
    return (f" (includes Cardio: Rs.{BASE_PLAN_FEES[base]} gym + "
            f"Rs.{months * CARDIO_PER_MONTH} cardio)")


def generate_wa_message(name, fees, plan, expiry_date, member_id=None):
    import payments
    payment_page = payments.pay_url(member_id) if member_id else request.url_root.rstrip("/")
    return (
        f"MAHADEV FITNESS CLUB\n"
        f"Hello {name},\n\n"
        f"Your gym fees of Rs.{fees} are due.\n"
        f"Plan: {plan_label(plan)}{plan_extra(plan)}\n"
        f"Expiry: {expiry_date}\n\n"
        f"Pay online (QR + UPI): {payment_page}\n\n"
        f"- Team Mahadev"
    )


# ---------------- STATS ----------------
def calculate_revenue_stats():
    today = ist_today()
    today_str = today.strftime("%Y-%m-%d")
    all_members = Member.query.all()
    stats = {
        'total_members': len(all_members), 'paid_count': 0, 'unpaid_count': 0,
        'paid_revenue': 0, 'unpaid_revenue': 0, 'total_revenue': 0,
        'active_members': 0, 'expired_members': 0,
        'paid_today_count': 0, 'paid_today_revenue': 0
    }
    for m in all_members:
        try:
            expiry = member_expiry(m)
            days_left = (expiry - today).days
            if paid_today(m, today_str):
                stats['paid_count'] += 1
                stats['paid_revenue'] += m.fees
                stats['paid_today_count'] += 1
                stats['paid_today_revenue'] += m.fees
            elif days_left <= 0:
                stats['unpaid_count'] += 1
                stats['unpaid_revenue'] += m.fees
                stats['expired_members'] += 1
            else:
                stats['active_members'] += 1
            stats['total_revenue'] += m.fees
        except Exception:
            continue
    return stats


def require_login():
    return "user" not in session


# ---------------- LOGIN / LOGOUT ----------------
SITE_DIR = os.path.join(BASE_DIR, "site")


def photo_src(m):
    """Best picture address for a member: GitHub photo (via this app), else Google picture."""
    if m.photo_path:
        return url_for("member_photo", id=m.id, v=m.photo_path[-14:])
    return m.photo_url or m.picture_url or ""


app.jinja_env.globals["photo_src"] = photo_src
app.jinja_env.globals["plan_label"] = plan_label
app.jinja_env.globals["PLAN_CHOICES"] = PLAN_CHOICES


@app.route("/member-photo/<int:id>")
def member_photo(id):
    """Serves a member's GitHub-stored photo. Works even if the GitHub repo is private."""
    if "user" not in session and "client_id" not in session:
        abort(403)
    m = Member.query.get_or_404(id)
    data, ctype = github_storage.fetch_photo(m.photo_path)
    if not data:
        abort(404)
    resp = make_response(data)
    resp.headers["Content-Type"] = ctype
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.route("/")
def home():
    """The public website (site/index.html) is the first page everyone sees."""
    return send_from_directory(SITE_DIR, "index.html")


@app.route("/photos/<path:filename>")
def site_photos(filename):
    return send_from_directory(os.path.join(SITE_DIR, "photos"), filename)


@app.route("/api/announcements")
def api_announcements():
    notes = Announcement.query.filter_by(active=True).order_by(Announcement.id.desc()).limit(3).all()
    return jsonify([{"title": a.title, "body": a.body} for a in notes])


@app.route("/admin/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = os.environ.get('ADMIN_USERNAME', 'admin')
        password = os.environ.get('ADMIN_PASSWORD', 'admin123')
        if request.form.get("username") == username and request.form.get("password") == password:
            session["user"] = username
            return redirect("/admin")
        return render_template("login.html", error="Invalid credentials!")
    if "user" in session:
        return redirect("/admin")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect("/admin/login")


# ---------------- DASHBOARD ----------------
@app.route("/admin")
@app.route("/dashboard")
def dashboard():
    if require_login():
        return redirect("/admin/login")
    return render_template("dashboard.html", stats=calculate_revenue_stats())


@app.route("/api/revenue")
def api_revenue():
    if require_login():
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify(calculate_revenue_stats())


# ---------------- ADD MEMBER ----------------
@app.route("/add", methods=["GET", "POST"])
def add_member():
    if require_login():
        return redirect("/admin/login")
    if request.method == "POST":
        member = Member(
            name=request.form["name"].strip(),
            phone=request.form["phone"].strip(),
            fees=int(request.form["fees"] or 0),
            joining_date=request.form["last_fee_date"],   # joining date no longer asked
            last_fee_date=request.form["last_fee_date"],
            plan=request.form["plan"],
            anchor_day=parse_ymd(request.form["last_fee_date"]).day,
        )
        db.session.add(member)
        db.session.commit()  # commit first to get member.id for the photo filename

        photo = request.files.get("photo")
        if photo and photo.filename:
            if github_storage.is_configured():
                url_, path_ = github_storage.upload_photo(photo, member.id)
                if url_:
                    member.photo_url, member.photo_path = url_, path_
                    db.session.commit()
                else:
                    flash("Member saved, but photo upload failed. Check GitHub settings.", "warning")
            else:
                flash("Member saved without photo — GitHub photo storage isn't configured yet.", "warning")

        return redirect("/members")
    return render_template("add_member.html", plan_fees=PLAN_FEES)


# ---------------- EDIT MEMBER ----------------
@app.route("/edit/<int:id>", methods=["GET", "POST"])
def edit_member(id):
    if require_login():
        return redirect("/admin/login")
    m = Member.query.get_or_404(id)
    if request.method == "POST":
        m.name = request.form["name"].strip()
        m.phone = request.form["phone"].strip()
        m.fees = int(request.form["fees"] or 0)
        m.plan = request.form["plan"]
        new_last = request.form["last_fee_date"]
        if new_last != m.last_fee_date or not m.anchor_day:
            m.anchor_day = parse_ymd(new_last).day   # admin typed a new date: that day is the cycle day
        m.last_fee_date = new_last

        photo = request.files.get("photo")
        if photo and photo.filename and github_storage.is_configured():
            if m.photo_path:
                github_storage.delete_photo(m.photo_path)
            url_, path_ = github_storage.upload_photo(photo, m.id)
            if url_:
                m.photo_url, m.photo_path = url_, path_

        db.session.commit()
        return redirect("/members")
    return render_template("edit_member.html", m=m, plan_fees=PLAN_FEES)


# ---------------- MARK PAID ----------------
@app.route("/mark_paid/<int:id>")
def mark_paid(id):
    if require_login():
        return redirect("/admin/login")
    member = Member.query.get_or_404(id)
    if apply_payment(member, ist_today()):
        db.session.commit()
        flash(f"{member.name} marked as paid.", "success")
    else:
        flash(f"{member.name} is already marked paid today.", "warning")
    # Return to the page the admin clicked from (Pending page or Members page)
    if request.args.get("next") == "pending":
        return redirect("/pending_sms")
    return redirect("/members")


# ---------------- DELETE MEMBER (only explicit admin action that removes data) ----------------
@app.route("/delete/<int:id>")
def delete(id):
    if require_login():
        return redirect("/admin/login")
    member = Member.query.get(id)
    if member:
        if member.photo_path:
            github_storage.delete_photo(member.photo_path)
        db.session.delete(member)
        db.session.commit()
    return redirect("/members")


# ---------------- VIEW MEMBERS ----------------
@app.route("/members")
def members():
    if require_login():
        return redirect("/admin/login")
    today = ist_today()
    today_str = today.strftime("%Y-%m-%d")
    search_query = request.args.get('search', '').strip()
    status_filter = request.args.get('status', 'all')

    query = Member.query
    if search_query:
        query = query.filter(
            (Member.name.ilike(f'%{search_query}%')) | (Member.phone.ilike(f'%{search_query}%'))
        )
    all_members = query.order_by(Member.id.desc()).all()

    filtered = []
    for m in all_members:
        if m.payment_done and not paid_today(m, today_str):
            m.payment_done = False
            db.session.commit()
        try:
            expiry = member_expiry(m)
            m.days_left = max((expiry - today).days, 0)
            m.expiry_date = expiry.strftime("%d %b %Y")
            m.wa_message = generate_wa_message(m.name, m.fees, m.plan, m.expiry_date, m.id)
        except Exception:
            m.days_left = 0
            m.expiry_date = "N/A"
            m.wa_message = ""

        include = True
        if status_filter == 'paid':
            include = paid_today(m, today_str)
        elif status_filter in ('pending', 'expired'):
            include = (m.days_left == 0 and not m.payment_done)
        elif status_filter == 'active':
            include = (m.days_left > 0 and not m.payment_done)
        if include:
            filtered.append(m)

    return render_template("members.html", members=filtered, today=today_str,
                            search_query=search_query, status_filter=status_filter)


# ---------------- PENDING (FOR MANUAL WHATSAPP/SMS) ----------------
@app.route("/pending_sms")
def pending_sms():
    if require_login():
        return redirect("/admin/login")
    today = ist_today()
    all_members = Member.query.filter_by(payment_done=False).all()
    pending = []
    for m in all_members:
        try:
            expiry = member_expiry(m)
            days_left = (expiry - today).days
            if days_left <= 0:
                m.expiry_date = expiry.strftime("%d %b %Y")
                m.days_overdue = abs(days_left)
                m.wa_message = generate_wa_message(m.name, m.fees, m.plan, m.expiry_date, m.id)
                pending.append(m)
        except Exception:
            continue
    return render_template("pending_sms.html", pending_members=pending, total_pending=len(pending))


@app.route("/send_sms/<int:id>")
def send_sms(id):
    if require_login():
        return redirect("/admin/login")
    member = Member.query.get_or_404(id)
    today = ist_today()
    try:
        expiry = member_expiry(member)
        expiry_date = expiry.strftime("%d %b %Y")
    except Exception:
        expiry_date = "N/A"
    message = generate_wa_message(member.name, member.fees, member.plan, expiry_date, member.id)
    wa_link = f"https://wa.me/91{member.phone}?text={quote(message)}"
    return redirect(wa_link)


# ---------------- EXPORT TO EXCEL ----------------
@app.route("/export_members")
def export_members():
    if require_login():
        return redirect("/admin/login")
    import openpyxl
    today = ist_today()
    all_members = Member.query.all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Members"
    ws.append(["#", "Name", "Phone", "Plan", "Fees (Rs)", "Joining Date",
               "Last Fee Submit Date", "Expiry Date", "Days Left", "Status", "Payment Done"])
    for idx, m in enumerate(all_members, start=1):
        try:
            expiry = member_expiry(m)
            days_left = (expiry - today).days
            expiry_str = expiry.strftime("%d %b %Y")
        except Exception:
            days_left, expiry_str = 0, "N/A"
        today_str = today.strftime("%Y-%m-%d")
        status = "Paid Today" if paid_today(m, today_str) else ("Active" if days_left > 0 else "Expired")
        ws.append([idx, m.name, m.phone, (m.plan or "").replace("_", " ").title(), m.fees,
                   m.joining_date, m.last_fee_date, expiry_str, max(days_left, 0), status,
                   "Yes" if m.payment_done else "No"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                      as_attachment=True, download_name="members_export.xlsx")


# ---------------- ANNOUNCEMENTS (admin) ----------------
@app.route("/admin/announcements", methods=["GET", "POST"])
def admin_announcements():
    if require_login():
        return redirect("/admin/login")
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:120]
        body = request.form.get("body", "").strip()[:2000]
        if title and body:
            db.session.add(Announcement(title=title, body=body))
            db.session.commit()
            flash("Announcement published. Members will see it on their page.", "success")
        else:
            flash("Please fill in both the title and the message.", "danger")
        return redirect(url_for("admin_announcements"))
    items = Announcement.query.order_by(Announcement.id.desc()).all()
    return render_template("admin_announcements.html", items=items)


@app.route("/admin/announcements/<int:id>/toggle")
def announcement_toggle(id):
    if require_login():
        return redirect("/admin/login")
    a = Announcement.query.get_or_404(id)
    a.active = not a.active
    db.session.commit()
    return redirect(url_for("admin_announcements"))


@app.route("/admin/announcements/<int:id>/delete")
def announcement_delete(id):
    if require_login():
        return redirect("/admin/login")
    a = Announcement.query.get_or_404(id)
    db.session.delete(a)
    db.session.commit()
    return redirect(url_for("admin_announcements"))


# ---------------- ATTENDANCE QR (admin) ----------------
@app.route("/admin/qr")
def admin_qr():
    if require_login():
        return redirect("/admin/login")
    key = os.environ.get("GYM_QR_KEY", "")
    link = f"{request.url_root.rstrip('/')}/checkin?k={key}"
    pay_link = f"{request.url_root.rstrip('/')}/pay?k={key}"
    return render_template("admin_qr.html", link=link, pay_link=pay_link, key_set=bool(key))


@app.route("/admin/payqr.png")
def admin_payqr_png():
    if require_login():
        return redirect("/admin/login")
    import qrcode
    link = f"{request.url_root.rstrip('/')}/pay?k={os.environ.get('GYM_QR_KEY', '')}"
    buf = io.BytesIO()
    qrcode.make(link, box_size=14, border=3).save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", download_name="gym-pay-qr.png")


@app.route("/admin/qr.png")
def admin_qr_png():
    if require_login():
        return redirect("/admin/login")
    import qrcode
    link = f"{request.url_root.rstrip('/')}/checkin?k={os.environ.get('GYM_QR_KEY', '')}"
    buf = io.BytesIO()
    qrcode.make(link, box_size=14, border=3).save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", download_name="gym-qr.png")


# ---------------- SETUP CHECK (admin) ----------------
@app.route("/admin/setup-check")
def admin_setup_check():
    if require_login():
        return redirect("/admin/login")
    import notify
    from push import vapid_ready as push_ready
    root = request.url_root.rstrip("/")
    env = os.environ.get
    checks = [
        ("Database", "sqlite" not in db_url,
         "Postgres in use." if "sqlite" not in db_url else
         "Using local SQLite. Fine for testing, but on Render the data is wiped on every redeploy. Set DATABASE_URL to a Neon Postgres string."),
        ("SECRET_KEY", env("SECRET_KEY", "change-this-secret-key") != "change-this-secret-key",
         "Set." if env("SECRET_KEY", "change-this-secret-key") != "change-this-secret-key" else "Still the default. Set a long random value."),
        ("Admin password", env("ADMIN_PASSWORD", "admin123") != "admin123",
         "Changed from default." if env("ADMIN_PASSWORD", "admin123") != "admin123" else "Still admin123. Set ADMIN_PASSWORD."),
        ("Google login", bool(env("GOOGLE_CLIENT_ID") and env("GOOGLE_CLIENT_SECRET")),
         "Client ID and secret are set." if (env("GOOGLE_CLIENT_ID") and env("GOOGLE_CLIENT_SECRET")) else "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing."),
        ("Photo storage (GitHub)", github_storage.is_configured(),
         "GITHUB_TOKEN and GITHUB_REPO set." if github_storage.is_configured() else "GITHUB_TOKEN / GITHUB_REPO missing. Photos will not upload."),
        ("Telegram alerts", notify.is_configured(),
         "Token and chat id set. Use the test button below." if notify.is_configured() else "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing."),
        ("Phone / laptop notifications (Chrome push)", push_ready(),
         "VAPID keys set. Enable it on each device from Admin, Attendance." if push_ready() else "VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY missing. Run python scripts/make_vapid_keys.py"),
        ("Attendance QR key", bool(env("GYM_QR_KEY")),
         "Set." if env("GYM_QR_KEY") else "GYM_QR_KEY is empty. Anyone could mark attendance."),
        ("HTTPS", root.startswith("https://") or "localhost" in root,
         "Site is on HTTPS (needed for the camera scanner)." if root.startswith("https://") else
         ("Local testing: camera works on localhost." if "localhost" in root else "Site is on plain http. Camera scanning and Google login need https.")),
    ]
    return render_template("admin_setup_check.html", checks=checks,
                           redirect_uri=f"{root}/auth/google/callback", origin=root)


# ---------------- HEALTH CHECK ----------------
@app.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


# ---------------- SESSION TIMEOUT (7 minutes idle) ----------------
import time as _time

SESSION_TIMEOUT_SECONDS = 7 * 60
# Background polling must not keep a session alive on its own
_POLL_SUFFIXES = ("/live/feed", "/payment/status", "/push/config")


def _is_logged_in():
    return "user" in session or "client_id" in session


def _expire_session():
    session.pop("user", None)
    session.pop("client_id", None)
    session.pop("last_active", None)
    session.pop("next", None)


@app.before_request
def enforce_idle_timeout():
    path = request.path
    if path.startswith("/static/") or path == "/health" or path == "/session-expired":
        return None
    if not _is_logged_in():
        return None
    now = int(_time.time())
    last = session.get("last_active")
    if last is not None and now - last > SESSION_TIMEOUT_SECONDS:
        _expire_session()
        if path.endswith(_POLL_SUFFIXES) or path == "/session/ping":
            return jsonify({"error": "session_expired"}), 401
        return redirect("/session-expired")
    # Real activity (not background polling) refreshes the timer
    if not path.endswith(_POLL_SUFFIXES):
        session["last_active"] = now
    elif last is None:
        session["last_active"] = now
    return None


@app.after_request
def auth_hint_cookie(resp):
    """Readable flag so the browser script knows whether to run the idle timer."""
    if _is_logged_in():
        resp.set_cookie("gym_auth", "1", samesite="Lax")
    elif request.cookies.get("gym_auth"):
        resp.delete_cookie("gym_auth")
    return resp


@app.route("/session/ping", methods=["POST"])
def session_ping():
    """Called by the page script while the user is active (before_request already refreshed the timer)."""
    return jsonify({"ok": True})


@app.route("/session-expired")
def session_expired():
    _expire_session()
    return render_template("error.html", code="Session Expired", title="You were logged out",
                           message="Your session expired after 7 minutes of inactivity. "
                                   "Refresh the page or go to the home page and log in again.",
                           expired=True), 401


# ---------------- CUSTOM ERROR PAGES ----------------
from werkzeug.exceptions import HTTPException

ERROR_TEXT = {
    400: ("Bad Request", "Something was wrong with that request."),
    403: ("Access Denied", "You do not have permission to open this page."),
    404: ("Page Not Found", "The page you are looking for does not exist or has been moved."),
    405: ("Not Allowed", "This action is not allowed on this page."),
    500: ("Something Went Wrong", "Our server hit an unexpected problem. Please try again in a moment."),
    502: ("Server Unavailable", "The server is not responding right now. Please try again shortly."),
    503: ("Service Unavailable", "The service is temporarily down. Please try again shortly."),
}


def render_error(code):
    title, message = ERROR_TEXT.get(code, ("Something Went Wrong", "An unexpected error occurred. Please try again."))
    return render_template("error.html", code=code, title=title, message=message, refresh=(code >= 500)), code


@app.errorhandler(HTTPException)
def handle_http_error(e):
    return render_error(e.code or 500)


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    app.logger.exception("Unhandled error: %s", e)
    try:
        db.session.rollback()
    except Exception:
        pass
    return render_error(500)


import client_routes
import payments
payments.register(app, db, Member, Payment, require_login, PLAN_MONTHS, add_months, apply_payment)
import notify, push
push.register(app, db, require_login, notify)
client_routes.register(app, db, Member, Attendance, Announcement, require_login, PLAN_MONTHS, PLAN_FEES, add_months)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
