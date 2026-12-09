import calendar
import os
import random
import re
import sqlite3
from datetime import date, datetime, timedelta
from functools import wraps
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g, Response)
from markupsafe import Markup, escape
from werkzeug.security import generate_password_hash, check_password_hash

# HTML and CSS live in the Web folder (one level up from this file)
app = Flask(__name__, template_folder="../Web", static_folder="../Web")
app.secret_key = os.environ.get("SECRET_KEY", "change-this-in-production")
DB = os.environ.get("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "savings.db")

SECURITY_QUESTIONS = [
    "What was the name of your first pet?",
    "What is your mother's maiden name?",
    "What city were you born in?",
    "What was your first school's name?",
    "What is your favorite food?",
]
ACCOUNT_TYPES = {"bank": "Bank", "digital": "Digital Bank", "cash": "Cash"}
# icon names defined in Web/_sprite.html
ACCOUNT_ICONS = {"bank": "bank", "digital": "card", "cash": "cash"}
CATEGORIES = {"income": "Income", "expense": "Expense", "investment": "Investment",
              "savings": "Savings", "emergency": "Emergency fund"}
CHART_COLORS = {"income": "#1fa463", "expense": "#e5484d", "investment": "#3b82f6",
                "savings": "#f5a524", "emergency": "#8b5cf6"}
TIERS = [(1_000_000, "1M"), (5_000_000, "5M"), (10_000_000, "10M")]
CURRENCIES = {"PHP": ("₱", "Philippine peso (₱)"), "USD": ("$", "US dollar ($)"),
              "EUR": ("€", "Euro (€)"), "JPY": ("¥", "Japanese yen (¥)")}
SCHEDULES = {"weekly": "Weekly (every Friday)", "biweekly": "Bi-weekly (15th and 30th)",
             "monthly": "Monthly (30th, or the last day of the month)"}
# key: (label, low amount, high amount) - used by the mission generator
DIFFICULTY = {"light": ("Light", 50, 200), "moderate": ("Moderate", 200, 1000),
              "aggressive": ("Aggressive", 1000, 2500)}

# key: (label, days back, chart bucket size)
PERIODS = {
    "week": ("1 Week", 7, "day"), "2weeks": ("2 Weeks", 14, "day"),
    "month": ("1 Month", 30, "day"), "quarter": ("Quarterly", 91, "week"),
    "6months": ("Semi-annually", 182, "month"), "year": ("Annual", 365, "month"),
    "3years": ("3 Years", 1095, "month"), "5years": ("5 Years", 1826, "quarter"),
    "10years": ("10 Years", 3652, "year"),
}

HIST_PERIODS = ["all"] + ["week", "2weeks", "month", "quarter", "6months", "year", "3years", "5years", "10years"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    first_name TEXT DEFAULT '',
    last_name TEXT DEFAULT '',
    security_question TEXT DEFAULT '',
    security_answer_hash TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS accounts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('bank','digital','cash')),
    created_at TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS transactions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    account_id INTEGER,
    kind TEXT NOT NULL CHECK(kind IN ('deposit','withdraw')),
    amount REAL NOT NULL,
    note TEXT DEFAULT '',
    category TEXT DEFAULT 'savings',
    goal_id INTEGER,
    created_at TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS goals(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    target REAL NOT NULL,
    achieved INTEGER DEFAULT 0,
    achieved_at TEXT);
CREATE TABLE IF NOT EXISTS missions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    level INTEGER DEFAULT 1,
    target REAL DEFAULT 0,
    goal_id INTEGER,
    start_at TEXT NOT NULL,
    end_at TEXT,
    status TEXT DEFAULT 'active',
    ref INTEGER,
    logged REAL DEFAULT 0,
    completed_at TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime')));
"""


def _cols(c, table):
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def init_db():
    with sqlite3.connect(DB) as c:
        c.executescript(SCHEMA)
        if "username" in _cols(c, "users") and "email" not in _cols(c, "users"):
            c.execute("ALTER TABLE users RENAME COLUMN username TO email")
        for table, col, ddl in (
                ("users", "first_name", "TEXT DEFAULT ''"), ("users", "last_name", "TEXT DEFAULT ''"),
                ("users", "security_question", "TEXT DEFAULT ''"),
                ("users", "security_answer_hash", "TEXT DEFAULT ''"),
                ("transactions", "goal_id", "INTEGER"), ("transactions", "account_id", "INTEGER"),
                ("transactions", "category", "TEXT DEFAULT 'savings'"),
                ("goals", "achieved", "INTEGER DEFAULT 0"), ("goals", "achieved_at", "TEXT"),
                ("users", "currency", "TEXT DEFAULT 'PHP'"),
                ("users", "payday_schedule", "TEXT DEFAULT 'monthly'"),
                ("users", "difficulty", "TEXT DEFAULT 'light'"),
                ("users", "default_goal_id", "INTEGER"),
                ("users", "notify_checkin", "INTEGER DEFAULT 1"),
                ("users", "notify_payday", "INTEGER DEFAULT 1"),
                ("users", "notify_streak", "INTEGER DEFAULT 1")):
            if col not in _cols(c, table):
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        # older versions had no accounts: move that money into a default Cash account
        for (uid,) in c.execute("SELECT DISTINCT user_id FROM transactions WHERE account_id IS NULL").fetchall():
            cur = c.execute("INSERT INTO accounts(user_id,name,type) VALUES(?,?,?)", (uid, "Cash", "cash"))
            c.execute("UPDATE transactions SET account_id=? WHERE user_id=? AND account_id IS NULL",
                      (cur.lastrowid, uid))
        # goal payments count as expenses (they stay linked to their goal through goal_id)
        c.execute("UPDATE transactions SET category='expense' "
                  "WHERE category='goal' OR (goal_id IS NOT NULL AND category='savings')")


init_db()


# ---------- helpers ----------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def get_user():
    if "user" not in g:
        uid = session.get("user_id")
        g.user = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    return g.user


@app.context_processor
def inject_globals():
    return {"current_user": get_user(), "CATEGORIES": CATEGORIES, "cur": cur_symbol(),
            "ACCOUNT_TYPES": ACCOUNT_TYPES, "ACCOUNT_ICONS": ACCOUNT_ICONS}


@app.template_global("icon")
def icon(name, cls=""):
    """Inline SVG icon from the sprite in Web/_sprite.html, e.g. {{ icon('bank', 'sm') }}"""
    return Markup(f'<svg class="icon {escape(cls)}" aria-hidden="true"><use href="#i-{escape(name)}"/></svg>')


def cur_symbol():
    u = get_user()
    try:
        return CURRENCIES.get(u["currency"], CURRENCIES["PHP"])[0] if u else "₱"
    except (IndexError, KeyError):
        return "₱"


@app.template_filter("peso")
def peso(v):
    """Formats money with the user's chosen currency symbol (peso by default)."""
    return f"{cur_symbol()}{v:,.2f}"


@app.template_filter("dt")
def fmt_dt(v):
    """'2026-12-07 20:58:13' -> 'December 7, 2026 20:58'"""
    try:
        d = datetime.strptime((v or "")[:19], "%Y-%m-%d %H:%M:%S")
        return f"{d:%B} {d.day}, {d.year} {d:%H:%M}"
    except ValueError:
        return v or ""


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if get_user() is None:
            session.clear()
            return redirect(url_for("index"))
        return f(*a, **kw)
    return wrapper


def clean(v):
    return (v or "").strip()[:50]


def norm(v):
    return (v or "").strip().lower()


def valid_email(v):
    return len(v) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v) is not None


def parse_amount(raw):
    try:
        v = round(float(raw), 2)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def signed(kind, amount):
    return amount if kind == "deposit" else -amount


_SUM = "COALESCE(SUM(CASE WHEN kind='deposit' THEN amount ELSE -amount END),0)"


def total_balance(uid):
    return round(db().execute(f"SELECT {_SUM} FROM transactions WHERE user_id=?", (uid,)).fetchone()[0], 2)


def account_balance(aid, exclude_tx=None):
    return round(db().execute(f"SELECT {_SUM} FROM transactions WHERE account_id=? AND id IS NOT ?",
                              (aid, exclude_tx)).fetchone()[0], 2)


def category_net(uid, cat):
    return round(db().execute(f"SELECT {_SUM} FROM transactions WHERE user_id=? AND category=?",
                              (uid, cat)).fetchone()[0], 2)


def get_owned(table, item_id):
    return db().execute(f"SELECT * FROM {table} WHERE id=? AND user_id=?",
                        (item_id, session["user_id"])).fetchone()


def user_accounts(uid):
    return db().execute(
        "SELECT * FROM accounts WHERE user_id=? ORDER BY CASE type WHEN 'bank' THEN 1 "
        "WHEN 'digital' THEN 2 ELSE 3 END, name COLLATE NOCASE", (uid,)).fetchall()


def goal_pooled(gid):
    """Money already pooled into a goal (every payment is linked through goal_id)."""
    return round(db().execute("SELECT COALESCE(SUM(amount),0) FROM transactions "
                              "WHERE goal_id=? AND kind='withdraw'", (gid,)).fetchone()[0], 2)


def goal_parts(gid):
    """Pooled money grouped by the account it came from."""
    parts = {}
    for r in db().execute(
            "SELECT a.id AS aid, a.name AS name, a.type AS type, t.amount AS amount FROM transactions t "
            "LEFT JOIN accounts a ON a.id=t.account_id WHERE t.goal_id=? ORDER BY t.id", (gid,)):
        p = parts.setdefault(r["aid"], {"name": r["name"], "type": r["type"], "amount": 0.0})
        p["amount"] = round(p["amount"] + r["amount"], 2)
    return list(parts.values())


def complete_goal_if_funded(gid):
    """A goal is achieved automatically once the pooled money reaches its price."""
    goal = db().execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
    if goal and not goal["achieved"] and goal_pooled(gid) >= goal["target"] - 0.005:
        db().execute("UPDATE goals SET achieved=1, achieved_at=datetime('now','localtime') WHERE id=?", (gid,))
        return True
    return False


def unachieve(gid):
    """Undo an achieved goal: the money goes back to the accounts it came from."""
    db().execute("DELETE FROM transactions WHERE goal_id=?", (gid,))
    db().execute("UPDATE goals SET achieved=0, achieved_at=NULL WHERE id=?", (gid,))


def mission(title, icon, value):
    sym = cur_symbol()
    stars = [{"label": sym + lbl, "reached": value >= amt} for amt, lbl in TIERS]
    nxt = next(((amt, lbl) for amt, lbl in TIERS if value < amt), None)
    return {"title": title, "icon": icon, "value": value, "stars": stars,
            "earned": sum(s["reached"] for s in stars),
            "next_label": sym + nxt[1] if nxt else None,
            "pct": 100 if not nxt else max(0, min(100, round(value / nxt[0] * 100)))}


# ---------- auth ----------
@app.route("/")
def index():
    if get_user():
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if get_user():
        return redirect(url_for("dashboard"))

    def page():
        return render_template("signup.html", questions=SECURITY_QUESTIONS, form=request.form)

    if request.method == "GET":
        return page()
    f = request.form
    first, last = clean(f.get("first_name")), clean(f.get("last_name"))
    email, password = norm(f.get("email")), f.get("password", "")
    question, answer = f.get("security_question"), norm(f.get("security_answer"))
    if not (first and last and answer) or question not in SECURITY_QUESTIONS:
        flash("Please fill in every field.", "danger")
    elif not valid_email(email):
        flash("Enter a valid email address.", "danger")
    elif len(password) < 6:
        flash("Password must be at least 6 characters.", "danger")
    elif password != f.get("confirm_password"):
        flash("Passwords do not match.", "danger")
    else:
        try:
            cur = db().execute(
                "INSERT INTO users(email,password_hash,first_name,last_name,"
                "security_question,security_answer_hash) VALUES(?,?,?,?,?,?)",
                (email, generate_password_hash(password), first, last,
                 question, generate_password_hash(answer)))
            db().commit()
        except sqlite3.IntegrityError:
            flash("An account with that email already exists.", "danger")
            return page()
        session["user_id"] = cur.lastrowid
        flash("Account created. Add a bank, digital bank or cash to get started.", "success")
        return redirect(url_for("dashboard"))
    return page()


@app.route("/login", methods=["POST"])
def login():
    user = db().execute("SELECT * FROM users WHERE email=?", (norm(request.form.get("email")),)).fetchone()
    if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
        session["user_id"] = user["id"]
        return redirect(url_for("dashboard"))
    flash("Invalid email or password.", "danger")
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "GET":
        return render_template("forgot.html", user=None)
    email = norm(request.form.get("email"))
    user = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user or not user["security_answer_hash"]:
        flash("No recoverable account found for that email.", "danger")
        return render_template("forgot.html", user=None)
    if request.form.get("step") != "reset":
        return render_template("forgot.html", user=user)
    new, confirm = request.form.get("new_password", ""), request.form.get("confirm_password", "")
    if not check_password_hash(user["security_answer_hash"], norm(request.form.get("answer"))):
        flash("That answer is incorrect.", "danger")
    elif len(new) < 6:
        flash("New password must be at least 6 characters.", "danger")
    elif new != confirm:
        flash("Passwords do not match.", "danger")
    else:
        db().execute("UPDATE users SET password_hash=? WHERE id=?",
                     (generate_password_hash(new), user["id"]))
        db().commit()
        flash("Password reset. You can log in now.", "success")
        return redirect(url_for("index"))
    return render_template("forgot.html", user=user)


# ---------- account settings ----------
@app.route("/account")
@login_required
def account():
    uid = session["user_id"]
    sync_missions(uid)
    db().commit()
    goals = db().execute("SELECT id, name FROM goals WHERE user_id=? AND achieved=0 ORDER BY id", (uid,)).fetchall()
    return render_template("account.html", questions=SECURITY_QUESTIONS, stats=lifetime_stats(uid),
                           goals=goals, currencies=CURRENCIES, schedules=SCHEDULES, difficulties=DIFFICULTY)


@app.route("/account/preferences", methods=["POST"])
@login_required
def update_preferences():
    f, uid = request.form, session["user_id"]
    currency, sched, diff = f.get("currency"), f.get("payday_schedule"), f.get("difficulty")
    raw = f.get("default_goal_id", "")
    goal = get_owned("goals", int(raw)) if raw.isdigit() else None
    if currency not in CURRENCIES or sched not in SCHEDULES or diff not in DIFFICULTY:
        flash("Choose a valid currency, payday schedule and difficulty.", "danger")
    else:
        db().execute("UPDATE users SET currency=?, payday_schedule=?, difficulty=?, default_goal_id=? WHERE id=?",
                     (currency, sched, diff, goal["id"] if goal and not goal["achieved"] else None, uid))
        db().commit()
        flash("Financial preferences saved.", "success")
    return redirect(url_for("account"))


@app.route("/account/notifications", methods=["POST"])
@login_required
def update_notifications():
    f = request.form
    db().execute("UPDATE users SET notify_checkin=?, notify_payday=?, notify_streak=? WHERE id=?",
                 (int("notify_checkin" in f), int("notify_payday" in f), int("notify_streak" in f), session["user_id"]))
    db().commit()
    flash("Reminder settings saved.", "success")
    return redirect(url_for("account"))


def wipe_user_data(uid):
    for table in ("transactions", "goals", "accounts", "missions"):
        db().execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))


@app.route("/account/reset", methods=["POST"])
@login_required
def reset_data():
    user = get_user()
    if not check_password_hash(user["password_hash"], request.form.get("current_password", "")):
        flash("Current password is incorrect.", "danger")
    else:
        wipe_user_data(user["id"])
        db().execute("UPDATE users SET default_goal_id=NULL WHERE id=?", (user["id"],))
        db().commit()
        flash("All accounts, transactions, goals and missions were erased.", "info")
    return redirect(url_for("account"))


@app.route("/account/delete", methods=["POST"])
@login_required
def delete_user():
    user = get_user()
    if not check_password_hash(user["password_hash"], request.form.get("current_password", "")):
        flash("Current password is incorrect.", "danger")
        return redirect(url_for("account"))
    wipe_user_data(user["id"])
    db().execute("DELETE FROM users WHERE id=?", (user["id"],))
    db().commit()
    session.clear()
    flash("Your account was deleted.", "info")
    return redirect(url_for("index"))


@app.route("/account/profile", methods=["POST"])
@login_required
def update_profile():
    first, last = clean(request.form.get("first_name")), clean(request.form.get("last_name"))
    email = norm(request.form.get("email"))
    if not (first and last):
        flash("First name and last name are required.", "danger")
    elif not valid_email(email):
        flash("Enter a valid email address.", "danger")
    else:
        try:
            db().execute("UPDATE users SET first_name=?, last_name=?, email=? WHERE id=?",
                         (first, last, email, session["user_id"]))
            db().commit()
            flash("Profile updated.", "success")
        except sqlite3.IntegrityError:
            flash("That email is already used by another account.", "danger")
    return redirect(url_for("account"))


@app.route("/account/password", methods=["POST"])
@login_required
def change_password():
    f, user = request.form, get_user()
    if not check_password_hash(user["password_hash"], f.get("current_password", "")):
        flash("Current password is incorrect.", "danger")
    elif len(f.get("new_password", "")) < 6:
        flash("New password must be at least 6 characters.", "danger")
    elif f.get("new_password") != f.get("confirm_password"):
        flash("New passwords do not match.", "danger")
    else:
        db().execute("UPDATE users SET password_hash=? WHERE id=?",
                     (generate_password_hash(f["new_password"]), user["id"]))
        db().commit()
        flash("Password changed.", "success")
    return redirect(url_for("account"))


@app.route("/account/security", methods=["POST"])
@login_required
def update_security():
    f, user = request.form, get_user()
    answer = norm(f.get("security_answer"))
    if not check_password_hash(user["password_hash"], f.get("current_password", "")):
        flash("Current password is incorrect.", "danger")
    elif f.get("security_question") not in SECURITY_QUESTIONS or not answer:
        flash("Choose a question and enter an answer.", "danger")
    else:
        db().execute("UPDATE users SET security_question=?, security_answer_hash=? WHERE id=?",
                     (f["security_question"], generate_password_hash(answer), user["id"]))
        db().commit()
        flash("Recovery question updated.", "success")
    return redirect(url_for("account"))


# ---------- dashboard ----------
def history_rows(uid, hp, limit=None):
    where, params = "t.user_id=?", [uid]
    if hp != "all":
        start = date.today() - timedelta(days=PERIODS[hp][1] - 1)
        where += " AND date(t.created_at) >= ?"
        params.append(start.isoformat())
    count = db().execute(f"SELECT COUNT(*) FROM transactions t WHERE {where}", params).fetchone()[0]
    sql = ("SELECT t.*, a.name AS account_name, a.type AS account_type, g.name AS goal_name "
           "FROM transactions t LEFT JOIN accounts a ON a.id=t.account_id "
           f"LEFT JOIN goals g ON g.id=t.goal_id WHERE {where} ORDER BY t.created_at DESC, t.id DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return db().execute(sql, params).fetchall(), count


def period_label(hp):
    return "All time" if hp == "all" else PERIODS[hp][0]


@app.route("/dashboard")
@login_required
def dashboard():
    uid = session["user_id"]
    sync_missions(uid)
    db().commit()
    hp = request.args.get("hp", "all")
    if hp not in HIST_PERIODS:
        hp = "all"
    total = total_balance(uid)
    accounts = [{**dict(a), "balance": account_balance(a["id"])} for a in user_accounts(uid)]
    txs, tx_count = history_rows(uid, hp, limit=20)
    goals, achieved = [], []
    for gl in db().execute("SELECT * FROM goals WHERE user_id=? ORDER BY id", (uid,)):
        if gl["achieved"]:
            parts = goal_parts(gl["id"])
            achieved.append({**dict(gl), "parts": parts, "spent": round(sum(p["amount"] for p in parts), 2)})
        else:
            pooled = goal_pooled(gl["id"])
            pct = max(0, min(100, pooled / gl["target"] * 100))
            goals.append({**dict(gl), "pooled": pooled, "pct": round(pct),
                          "left": round(gl["target"] - pooled, 2)})
    achieved.sort(key=lambda x: x["achieved_at"] or "", reverse=True)
    missions = [mission("Savings", "bag", total),
                mission("Investment", "coins", category_net(uid, "investment")),
                mission("Emergency Fund", "wallet", category_net(uid, "emergency"))]
    return render_template("dashboard.html", balance=total, accounts=accounts, txs=txs, tx_count=tx_count,
                           goals=goals, achieved=achieved, missions=missions, hp=hp,
                           hist_periods=[(k, period_label(k)) for k in HIST_PERIODS],
                           hist_label=period_label(hp), reminders=reminders(uid))


# ---------- bank / digital bank / cash accounts ----------
@app.route("/accounts/add", methods=["POST"])
@login_required
def add_account():
    kind, name = request.form.get("type"), clean(request.form.get("name"))[:40]
    if kind not in ACCOUNT_TYPES or not name:
        flash("Choose a type and enter a name.", "danger")
    else:
        db().execute("INSERT INTO accounts(user_id,name,type) VALUES(?,?,?)", (session["user_id"], name, kind))
        db().commit()
        flash(f"{ACCOUNT_TYPES[kind]} “{name}” added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/accounts/<int:aid>/rename", methods=["POST"])
@login_required
def rename_account(aid):
    name = clean(request.form.get("name"))[:40]
    if get_owned("accounts", aid) and name:
        db().execute("UPDATE accounts SET name=? WHERE id=?", (name, aid))
        db().commit()
        flash("Account renamed.", "success")
    return redirect(url_for("dashboard"))


@app.route("/accounts/<int:aid>/delete", methods=["POST"])
@login_required
def delete_account(aid):
    if get_owned("accounts", aid):
        db().execute("DELETE FROM transactions WHERE account_id=?", (aid,))
        db().execute("DELETE FROM accounts WHERE id=?", (aid,))
        # a goal whose payments disappeared goes back to active
        db().execute("UPDATE goals SET achieved=0, achieved_at=NULL WHERE user_id=? AND achieved=1 AND "
                     "target - COALESCE((SELECT SUM(amount) FROM transactions WHERE goal_id=goals.id "
                     "AND kind='withdraw'),0) > 0.005", (session["user_id"],))
        db().commit()
        flash("Account deleted.", "info")
    return redirect(url_for("dashboard"))


@app.route("/accounts/<int:aid>/transaction", methods=["POST"])
@login_required
def account_transaction(aid):
    acct = get_owned("accounts", aid)
    if not acct:
        return redirect(url_for("dashboard"))
    kind, category = request.form.get("kind"), request.form.get("category")
    amount = parse_amount(request.form.get("amount"))
    if kind not in ("deposit", "withdraw") or amount is None or category not in CATEGORIES:
        flash("Enter a valid amount and choose a category.", "danger")
    elif kind == "withdraw" and account_balance(aid) < amount:
        flash(f"{acct['name']} only has {peso(account_balance(aid))}.", "danger")
    else:
        db().execute("INSERT INTO transactions(user_id,account_id,kind,amount,note,category) VALUES(?,?,?,?,?,?)",
                     (session["user_id"], aid, kind, amount, request.form.get("note", "").strip(), category))
        db().commit()
        flash("Transaction saved.", "success")
    return redirect(url_for("dashboard"))


# ---------- history (edit / delete a transaction) ----------
@app.route("/transactions/<int:tid>/edit", methods=["GET", "POST"])
@login_required
def edit_transaction(tid):
    uid, tx = session["user_id"], get_owned("transactions", tid)
    if not tx or tx["goal_id"]:
        flash("Goal payments can't be edited. Use Undo in the Achieved section instead.", "info")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        kind, category = request.form.get("kind"), request.form.get("category")
        amount = parse_amount(request.form.get("amount"))
        raw = request.form.get("account_id", "")
        acct = get_owned("accounts", int(raw)) if raw.isdigit() else None
        if kind not in ("deposit", "withdraw") or amount is None or category not in CATEGORIES or not acct:
            flash("Enter a valid amount, account and category.", "danger")
        elif ((tx["account_id"] != acct["id"] and account_balance(tx["account_id"], tid) < 0)
              or account_balance(acct["id"], tid) + signed(kind, amount) < 0):
            flash("That change would make an account balance negative.", "danger")
        else:
            db().execute("UPDATE transactions SET account_id=?, kind=?, amount=?, note=?, category=? WHERE id=?",
                         (acct["id"], kind, amount, request.form.get("note", "").strip(), category, tid))
            db().commit()
            flash("Transaction updated.", "success")
            return redirect(url_for("dashboard"))
    return render_template("edit.html", item=tx, what="transaction", accounts=user_accounts(uid))


@app.route("/transactions/<int:tid>/delete", methods=["POST"])
@login_required
def delete_transaction(tid):
    tx = get_owned("transactions", tid)
    if tx and not tx["goal_id"]:
        if account_balance(tx["account_id"], tid) < 0:
            flash("Deleting this would make an account balance negative.", "danger")
        else:
            db().execute("DELETE FROM transactions WHERE id=?", (tid,))
            db().commit()
            flash("Transaction deleted.", "info")
    return redirect(url_for("dashboard"))


# ---------- goals ----------
@app.route("/goals/add", methods=["POST"])
@login_required
def add_goal():
    name = request.form.get("name", "").strip()
    target = parse_amount(request.form.get("target"))
    if not name or target is None:
        flash("Enter a goal name and a target amount greater than 0.", "danger")
    else:
        db().execute("INSERT INTO goals(user_id,name,target) VALUES(?,?,?)", (session["user_id"], name, target))
        db().commit()
        flash("Goal added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/goals/<int:gid>/edit", methods=["GET", "POST"])
@login_required
def edit_goal(gid):
    goal = get_owned("goals", gid)
    if not goal:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        target = parse_amount(request.form.get("target"))
        if not name or target is None:
            flash("Enter a goal name and a target amount greater than 0.", "danger")
        else:
            db().execute("UPDATE goals SET name=?, target=? WHERE id=?", (name, target, gid))
            complete_goal_if_funded(gid)
            db().commit()
            flash("Goal updated.", "success")
            return redirect(url_for("dashboard"))
    return render_template("edit.html", item=goal, what="goal")


@app.route("/goals/<int:gid>/delete", methods=["POST"])
@login_required
def delete_goal(gid):
    goal = get_owned("goals", gid)
    if goal:
        if goal["achieved"]:
            db().execute("UPDATE transactions SET goal_id=NULL WHERE goal_id=?", (gid,))  # keep the history
        else:
            db().execute("DELETE FROM transactions WHERE goal_id=?", (gid,))  # pooled money goes back
        db().execute("UPDATE users SET default_goal_id=NULL WHERE default_goal_id=?", (gid,))
        db().execute("DELETE FROM goals WHERE id=?", (gid,))
        db().commit()
        flash("Goal deleted.", "info")
    return redirect(url_for("dashboard"))


@app.route("/goals/<int:gid>/pool", methods=["POST"])
@login_required
def pool_goal(gid):
    """Pool any amount from one or more accounts into a goal. The money leaves the accounts as an expense."""
    goal = get_owned("goals", gid)
    if not goal or goal["achieved"]:
        return redirect(url_for("dashboard"))
    remaining = round(goal["target"] - goal_pooled(gid), 2)
    alloc, error = [], None
    for raw in dict.fromkeys(request.form.getlist("accounts")):
        acct = get_owned("accounts", int(raw)) if raw.isdigit() else None
        amt = parse_amount(request.form.get(f"amount_{raw}"))
        if not acct:
            error = "Choose a valid bank, digital bank or cash."
        elif amt is None:
            error = f"Enter an amount for {acct['name']}."
        elif amt > account_balance(acct["id"]) + 0.001:
            error = f"{acct['name']} only has {peso(account_balance(acct['id']))}."
        if error:
            break
        alloc.append((acct["id"], amt))
    total = round(sum(a for _, a in alloc), 2)
    if not error and not alloc:
        error = "Choose at least one bank, digital bank or cash."
    if not error and total > remaining + 0.005:
        error = f"This goal only needs {peso(remaining)} more."
    if error:
        flash(error, "danger")
        return redirect(url_for("dashboard", _anchor="goals"))
    for aid, amt in alloc:
        db().execute("INSERT INTO transactions(user_id,account_id,kind,amount,note,category,goal_id) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (session["user_id"], aid, "withdraw", amt, f"Pooled for goal: {goal['name']}", "expense", gid))
    done = complete_goal_if_funded(gid)
    db().commit()
    flash(f"Goal achieved: {goal['name']}." if done else
          f"Pooled {peso(total)} into {goal['name']}. {peso(remaining - total)} to go.", "success")
    return redirect(url_for("dashboard", _anchor="goals"))


@app.route("/goals/<int:gid>/release", methods=["POST"])
@login_required
def release_goal(gid):
    if get_owned("goals", gid):
        unachieve(gid)
        db().commit()
        flash("The pooled money was returned to the accounts it came from.", "info")
    return redirect(url_for("dashboard", _anchor="goals"))


@app.route("/goals/<int:gid>/unachieve", methods=["POST"])
@login_required
def unachieve_goal(gid):
    if get_owned("goals", gid):
        unachieve(gid)
        db().commit()
        flash("Goal moved back to your active goals and the money was returned.", "info")
    return redirect(url_for("dashboard"))


# ---------- analytics / summary ----------
def bucket_of(d, gran):
    if gran == "day":
        return d
    if gran == "week":
        return d - timedelta(days=d.weekday())
    if gran == "month":
        return d.replace(day=1)
    if gran == "quarter":
        return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)
    return date(d.year, 1, 1)


def bucket_label(b, gran):
    if gran == "day":
        return f"{b:%b} {b.day}"
    if gran == "week":
        return f"Wk {b:%b} {b.day}"
    if gran == "month":
        return f"{b:%b %Y}"
    if gran == "quarter":
        return f"Q{(b.month - 1) // 3 + 1} {b.year}"
    return str(b.year)


@app.route("/analytics")
@login_required
def analytics():
    uid = session["user_id"]
    key = request.args.get("period", "month")
    if key not in PERIODS:
        key = "month"
    label, days, gran = PERIODS[key]
    today = date.today()
    start = today - timedelta(days=days - 1)

    buckets, seen, d = [], set(), start
    while d <= today:
        b = bucket_of(d, gran)
        if b not in seen:
            seen.add(b)
            buckets.append(b)
        d += timedelta(days=1)
    idx = {b: i for i, b in enumerate(buckets)}
    series = {c: [0.0] * len(buckets) for c in CATEGORIES}

    goal_spent, expense_notes, biggest = 0.0, {}, None
    rows = db().execute("SELECT kind, amount, category, note, created_at, goal_id FROM transactions "
                        "WHERE user_id=? AND date(created_at) >= ?", (uid, start.isoformat())).fetchall()
    for r in rows:
        day = datetime.strptime(r["created_at"][:10], "%Y-%m-%d").date()
        if day > today:
            continue
        cat, inflow = r["category"], r["kind"] == "deposit"
        if r["goal_id"]:
            goal_spent += r["amount"] if not inflow else -r["amount"]   # also counted as an expense below
        if cat not in series:
            continue
        val = r["amount"] if (inflow != (cat == "expense")) else -r["amount"]
        series[cat][idx[bucket_of(day, gran)]] += val
        if cat == "expense" and not inflow:
            k = (r["note"] or "").strip() or "(no note)"
            expense_notes[k] = expense_notes.get(k, 0) + r["amount"]
            if biggest is None or r["amount"] > biggest["amount"]:
                biggest = {"amount": r["amount"], "note": k, "date": r["created_at"]}
    series = {c: [round(v, 2) for v in vals] for c, vals in series.items()}
    totals = {c: round(sum(v), 2) for c, v in series.items()}
    income, expense = totals["income"], totals["expense"]

    chart = {"labels": [bucket_label(b, gran) for b in buckets],
             "datasets": [{"key": c, "label": CATEGORIES[c], "color": CHART_COLORS[c], "data": series[c]}
                          for c in CATEGORIES]}

    accounts = [{**dict(a), "balance": account_balance(a["id"])} for a in user_accounts(uid)]
    by_type = {t: round(sum(a["balance"] for a in accounts if a["type"] == t), 2) for t in ACCOUNT_TYPES}
    dist = {"labels": [a["name"] for a in accounts if a["balance"] > 0],
            "data": [a["balance"] for a in accounts if a["balance"] > 0]}

    achieved = []
    for gl in db().execute("SELECT * FROM goals WHERE user_id=? AND achieved=1 AND date(achieved_at) >= ? "
                           "ORDER BY achieved_at DESC", (uid, start.isoformat())):
        parts = goal_parts(gl["id"])
        achieved.append({**dict(gl), "parts": parts, "spent": round(sum(p["amount"] for p in parts), 2)})

    summary = {
        "income": income, "expense": expense, "net": round(income - expense, 2),
        "rate": round((income - expense) / income * 100) if income > 0 else None,
        "avg_daily": round(expense / days, 2), "invested": totals["investment"],
        "saved": totals["savings"], "emergency": totals["emergency"],
        "goal_spent": round(goal_spent, 2), "goals_count": len(achieved),
        "top_expenses": sorted(expense_notes.items(), key=lambda kv: -kv[1])[:5],
        "biggest": biggest, "total": total_balance(uid),
    }
    return render_template("analytics.html", period=key, period_label=label,
                           periods=[(k, v[0]) for k, v in PERIODS.items()], chart=chart,
                           summary=summary, by_type=by_type, dist=dist, achieved=achieved,
                           accounts=accounts, colors=CHART_COLORS)


# ---------- history PDF (plain PDF writer, no extra packages needed) ----------
def _w(s, size, bold=False):
    """Rough Helvetica text width in points (good enough for right-aligning amounts)."""
    total = 0.0
    for ch in s:
        if ch.isdigit():
            total += .556
        elif ch in " ,.":
            total += .278
        elif ch in "+-":
            total += .45
        elif ch.isupper():
            total += .68
        else:
            total += .5
    return total * size * (1.05 if bold else 1)


def _fit(s, width, size):
    s = s.encode("latin-1", "replace").decode("latin-1")
    if _w(s, size) <= width:
        return s
    while s and _w(s + "...", size) > width:
        s = s[:-1]
    return s + "..."


def _esc(s):
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(pages):
    n = len(pages)
    kids = " ".join(f"{6 + 2 * i} 0 R" for i in range(n))
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"]
    for i, ops in enumerate(pages):
        stream = "\n".join(ops).encode("latin-1", "replace")
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        objs.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R "
                     f"/F2 4 0 R >> >> /Contents {5 + 2 * i} 0 R >>").encode())
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offs:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


def history_pdf_bytes(user, label, rows):
    code = user["currency"] if user["currency"] in CURRENCIES else "PHP"
    money = lambda v: f"{code} {v:,.2f}"
    dep = round(sum(r["amount"] for r in rows if r["kind"] == "deposit"), 2)
    wd = round(sum(r["amount"] for r in rows if r["kind"] == "withdraw"), 2)
    cols = [("Date", 36, 112, False), ("Account", 148, 100, False), ("Category", 248, 78, False),
            ("Note", 326, 150, False), ("Amount", 476, 83, True)]
    pages, ops, y = [], [], 0

    def txt(x, yy, s, size=8.5, bold=False, right=False):
        s = _fit(s, 520, size)
        if right:
            x -= _w(s, size, bold)
        ops.append(f"BT /{'F2' if bold else 'F1'} {size} Tf {x:.1f} {yy:.1f} Td ({_esc(s)}) Tj ET")

    def header_row(yy):
        ops.append("0.12 0.64 0.39 rg 36 %.1f 523 16 re f 1 g" % (yy - 4))
        for name, x, w, right in cols:
            txt(x + (w if right else 2), yy, name, 8.5, True, right)
        ops.append("0 g")

    def new_page(first=False):
        nonlocal ops, y
        ops = []
        pages.append(ops)
        y = 800
        if first:
            txt(36, y, "Savings Tracker - Transaction History", 16, True)
            y -= 18
            txt(36, y, f"Time frame: {label}    Generated: {datetime.now():%B %d, %Y %H:%M}", 9)
            y -= 14
            txt(36, y, f"{user['first_name']} {user['last_name']}".strip() or user["email"], 9)
            y -= 22
            for line in (f"Transactions: {len(rows)}", f"Total deposits: {money(dep)}",
                         f"Total withdrawals: {money(wd)}", f"Net: {money(round(dep - wd, 2))}"):
                txt(36, y, line, 10, True)
                y -= 14
            y -= 10
        header_row(y)
        y -= 20

    new_page(True)
    if not rows:
        txt(36, y, "No transactions in this time frame.", 10)
    for r in rows:
        if y < 60:
            new_page()
        sign = "+" if r["kind"] == "deposit" else "-"
        cat = CATEGORIES.get(r["category"], r["category"]) + (" (Goal)" if r["goal_id"] else "")
        vals = [fmt_dt(r["created_at"]), r["account_name"] or "-", cat, r["note"] or ""]
        for (name, x, w, right), v in zip(cols, vals):
            txt(x + 2, y, _fit(v, w - 6, 8.5))
        txt(476 + 83, y, f"{sign}{money(r['amount'])}", 8.5, False, True)
        ops.append("0.85 g 36 %.1f 523 0.5 re f 0 g" % (y - 4))
        y -= 16
    for i, pg in enumerate(pages, 1):
        pg.append(f"BT /F1 8 Tf 36 24 Td (Page {i} of {len(pages)}) Tj ET")
    return build_pdf(pages)


@app.route("/history/pdf")
@login_required
def history_pdf():
    hp = request.args.get("hp", "all")
    if hp not in HIST_PERIODS:
        hp = "all"
    rows, _ = history_rows(session["user_id"], hp)
    data = history_pdf_bytes(get_user(), period_label(hp), rows)
    name = f"history-{hp}-{date.today().isoformat()}.pdf"
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------- missions engine ----------
FMT = "%Y-%m-%d %H:%M:%S"
SAVED = "category IN ('savings','emergency','investment')"   # what counts as "saved"
LADDER_MAX, MULTI_MAX, BOOST_MAX = 10, 8, 16

# Missions the person completes by hand (they log the amount). rate/per/rates turn the typed value into money.
MANUAL = {
    "craving": dict(group="swap", title="The Craving Skip", label="Exact price you skipped",
                    desc="Skip milk tea, iced coffee or fast food today and log the exact price."),
    "homecook": dict(group="swap", title="Home-Cooked Streak", label="Food budget you saved",
                     desc="Pack lunch or cook at home 3 days in a row, then transfer your saved food budget.",
                     confirm="I packed lunch or cooked at home 3 days in a row"),
    "commute": dict(group="swap", title="Commute Saver", label="Fare difference you saved",
                    desc="Walk, bike or take public transit instead of a ride-hailing app or taxi and save the fare difference."),
    "cartfreeze": dict(group="swap", title="The 24-Hour Cart Freeze", label="Price of the item", rate=0.5,
                       desc="Wait 24 hours before checking out an online cart. If you decide not to buy, save 50% of the item's price.",
                       confirm="I waited 24 hours and decided not to buy it"),
    "subscription": dict(group="swap", title="Subscription Audit", label="Monthly fee you cancelled",
                         desc="Cancel an unused app or streaming subscription and redirect the monthly fee into a goal.",
                         confirm="I cancelled an unused subscription"),
    "r_receipt": dict(group="random", title="Receipt Digits", label="Last two digits of your receipt or bill",
                      desc="Check your last receipt or paper bill and save an amount matching its last two digits."),
    "r_weather": dict(group="random", title="Weather Match", label="Today's temperature in Celsius", rate=10,
                      desc="Save 10 for every degree Celsius in today's temperature."),
    "r_color": dict(group="random", title="Color and Bill Hunt", label="Total of the 20 coins and 50 bills you received",
                    desc="Every 20 coin or 50 bill that enters your wallet today goes straight into savings."),
    "r_declutter": dict(group="random", title="Declutter Flip", label="Cash you got from the sale",
                        desc="Sell one unused item at home and log 100% of the cash."),
    "r_steps": dict(group="random", title="Match Your Step Count", label="Steps walked today", per=100, rate=1,
                    desc="Save 1 for every 100 steps walked today."),
    "spare": dict(group="loop", title="Spare Change Sweep", fixed=True,
                  desc="At the end of the day, round your total balance down to the nearest 100 and save the difference."),
    "weekend": dict(group="loop", title="Weekend Lockdown", label="Amount you saved by not spending",
                    desc="Complete a 48-hour No-Spend Weekend (essentials and bills excluded) and log what you saved.",
                    confirm="I did not spend on non-essentials this weekend"),
    "monthend": dict(group="season", title="Month-End Cleanup", label="Leftover budget in your wallet",
                     desc="On the last day of the month, transfer whatever budget is left in your wallet."),
    "shield": dict(group="season", title="13th-Month / Bonus Shield", label="Bonus amount", rates=[20, 30, 40, 50],
                   desc="Lock away 20% to 50% of your bonus before you spend it."),
}
RANDOM_CODES = [k for k, v in MANUAL.items() if v["group"] == "random"]


def pdate(s):
    return datetime.strptime(s[:19], FMT)


def d0(d):
    return f"{d:%Y-%m-%d} 00:00:00"


def d1(d):
    return f"{d:%Y-%m-%d} 23:59:59"


def monday(d):
    return d - timedelta(days=d.weekday())


def fm(v, sym=None):
    sym = sym if sym is not None else cur_symbol()
    return f"{sym}{v:,.0f}" if abs(v - round(v)) < 0.005 else f"{sym}{v:,.2f}"


def saved(uid, start, end):
    r = db().execute(f"SELECT COALESCE(SUM(amount),0), COUNT(*) FROM transactions WHERE user_id=? AND "
                     f"kind='deposit' AND {SAVED} AND created_at BETWEEN ? AND ?", (uid, start, end)).fetchone()
    return round(r[0], 2), r[1]


def is_payday(d, sched):
    last = calendar.monthrange(d.year, d.month)[1]
    if sched == "weekly":
        return d.weekday() == 4
    if sched == "biweekly":
        return d.day in (15, min(30, last))
    return d.day == min(30, last)


def spare_amount(uid):
    return round(max(total_balance(uid), 0) % 100, 2)


def add_mission(uid, code, start, end, target=0, level=1, goal_id=None):
    db().execute("INSERT INTO missions(user_id,code,level,target,goal_id,start_at,end_at) VALUES(?,?,?,?,?,?,?)",
                 (uid, code, level, target, goal_id, start, end))


def measure(uid, m):
    """Returns (value, target, extra) for missions that track themselves, else None."""
    c, code = db(), m["code"]
    if code in MANUAL:
        return None
    if code == "checkin":
        return saved(uid, m["start_at"], m["end_at"])[1], 1, {}
    if code in ("ladder", "friday", "holiday"):
        return saved(uid, m["start_at"], m["end_at"])[0], m["target"], {}
    if code == "multiplier":
        return saved(uid, m["start_at"], m["end_at"])[1], m["target"], {}
    if code == "sprint":
        g = c.execute("SELECT * FROM goals WHERE id=? AND user_id=?", (m["goal_id"], uid)).fetchone()
        if not g:
            return 0, m["target"], {"gone": True}
        pct = 100.0 if g["achieved"] else goal_pooled(g["id"]) / g["target"] * 100
        return pct, m["target"], {"goal": g["name"]}
    if code == "boost":
        if m["ref"] is not None and not c.execute("SELECT 1 FROM transactions WHERE id=?", (m["ref"],)).fetchone():
            c.execute("UPDATE missions SET ref=NULL, end_at=NULL WHERE id=?", (m["id"],))
            m["ref"], m["end_at"] = None, None
        if m["ref"] is None:
            inc = c.execute("SELECT id, created_at FROM transactions WHERE user_id=? AND kind='deposit' AND "
                            "category='income' AND created_at>=? ORDER BY id LIMIT 1", (uid, m["start_at"])).fetchone()
            if not inc:
                return 0, None, {"waiting": True}
            end = (pdate(inc["created_at"]) + timedelta(days=7)).strftime(FMT)
            c.execute("UPDATE missions SET ref=?, end_at=? WHERE id=?", (inc["id"], end, m["id"]))
            m["ref"], m["end_at"] = inc["id"], end
        inc = c.execute("SELECT amount FROM transactions WHERE id=?", (m["ref"],)).fetchone()
        need = round(inc["amount"] * m["target"] / 100, 2)
        amt = c.execute(f"SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND kind='deposit' "
                        f"AND {SAVED} AND id>? AND created_at<=?", (uid, m["ref"], m["end_at"])).fetchone()[0]
        return round(amt, 2), need, {"income": inc["amount"]}
    if code == "payday":
        best, limit = 0.0, m["end_at"]
        for inc in c.execute("SELECT id, created_at FROM transactions WHERE user_id=? AND kind='deposit' AND "
                             "category='income' AND created_at BETWEEN ? AND ? ORDER BY id",
                             (uid, m["start_at"], m["end_at"])):
            lim = (pdate(inc["created_at"]) + timedelta(hours=24)).strftime(FMT)
            amt = c.execute(f"SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND kind='deposit' "
                            f"AND {SAVED} AND id>? AND created_at<=?", (uid, inc["id"], lim)).fetchone()[0]
            best, limit = max(best, amt), max(limit, lim)
        return round(best, 2), m["target"], {"limit": limit}
    return None


def evaluate(uid, m, nowS):
    c = db()
    if m["start_at"] > nowS:
        return
    r = measure(uid, m)
    end = m["end_at"]
    if r is not None:
        value, target, extra = r
        if extra.get("gone"):
            c.execute("UPDATE missions SET status='expired' WHERE id=?", (m["id"],))
            return
        if target is not None and value >= target - 0.005:
            c.execute("UPDATE missions SET status='done', completed_at=?, logged=? WHERE id=?", (nowS, value, m["id"]))
            return
        end = extra.get("limit", m["end_at"])
    if end and end < nowS:
        c.execute("UPDATE missions SET status='expired' WHERE id=?", (m["id"],))


def spawn(uid, u, low, high, today, nowS):
    c = db()

    def has(code, start=None):
        if start:
            return c.execute("SELECT 1 FROM missions WHERE user_id=? AND code=? AND start_at=?",
                             (uid, code, start)).fetchone()
        return c.execute("SELECT 1 FROM missions WHERE user_id=? AND code=? AND status='active'",
                         (uid, code)).fetchone()

    def last(code):
        return c.execute("SELECT * FROM missions WHERE user_id=? AND code=? AND status IN ('done','expired') "
                         "ORDER BY id DESC LIMIT 1", (uid, code)).fetchone()

    # 1. growing missions: finishing one creates a slightly harder one
    for code, mx in (("ladder", LADDER_MAX), ("multiplier", MULTI_MAX)):
        if has(code):
            continue
        prev, level, ws = last(code), 1, monday(today)
        if prev:
            level = prev["level"] % mx + 1 if prev["status"] == "done" else prev["level"]
            if prev["status"] == "done":
                ws = max(monday(pdate(prev["end_at"]).date()) + timedelta(days=7), ws)
        add_mission(uid, code, d0(ws), d1(ws + timedelta(days=6)), low * level if code == "ladder" else 2 + level, level)
    if not has("boost"):
        prev, level = last("boost"), 1
        if prev:
            level = prev["level"] % BOOST_MAX + 1 if prev["status"] == "done" else prev["level"]
        add_mission(uid, "boost", nowS, None, 4 + level, level)
    for g in c.execute("SELECT * FROM goals WHERE user_id=? AND achieved=0", (uid,)).fetchall():
        if c.execute("SELECT 1 FROM missions WHERE user_id=? AND code='sprint' AND goal_id=? AND status='active'",
                     (uid, g["id"])).fetchone():
            continue
        pct = int(goal_pooled(g["id"]) / g["target"] * 100)
        nxt = min(100, (pct // 5 + 1) * 5)
        c.execute("INSERT INTO missions(user_id,code,level,target,goal_id,start_at,ref) VALUES(?,?,?,?,?,?,?)",
                  (uid, "sprint", 1, nxt, g["id"], nowS, pct))

    # 2. daily and weekly loops
    if not has("checkin", d0(today)):
        add_mission(uid, "checkin", d0(today), d1(today), 1)
    if not has("spare", d0(today)):
        add_mission(uid, "spare", d0(today), d1(today))
    fri = monday(today) + timedelta(days=4)
    if fri >= today and not has("friday", d0(fri)):
        add_mission(uid, "friday", d0(fri), d1(fri), low)
    sat = monday(today) + timedelta(days=5)
    if not has("weekend", d0(sat)):
        add_mission(uid, "weekend", d0(sat), d1(sat + timedelta(days=1)))

    # payday first: on the scheduled payday, and whenever income is logged
    if is_payday(today, u["payday_schedule"]) and not has("payday", d0(today)):
        add_mission(uid, "payday", d0(today), d1(today + timedelta(days=1)), high)
    since = (datetime.strptime(nowS, FMT) - timedelta(hours=24)).strftime(FMT)
    for inc in c.execute("SELECT created_at FROM transactions WHERE user_id=? AND kind='deposit' AND "
                         "category='income' AND created_at>=?", (uid, since)).fetchall():
        covered = c.execute("SELECT 1 FROM missions WHERE user_id=? AND code='payday' AND start_at<=? AND end_at>=?",
                            (uid, inc["created_at"], inc["created_at"])).fetchone()
        if not covered:
            add_mission(uid, "payday", inc["created_at"],
                        (pdate(inc["created_at"]) + timedelta(hours=24)).strftime(FMT), high)

    # 3. seasonal
    if today.day == calendar.monthrange(today.year, today.month)[1] and not has("monthend", d0(today)):
        add_mission(uid, "monthend", d0(today), d1(today))
    nov1 = date(today.year, 11, 1)
    if today.month == 11 and today.day <= 28 and not has("holiday", d0(nov1)):
        add_mission(uid, "holiday", d0(nov1), d1(date(today.year, 11, 28)), high)
    if today.month in (11, 12) and not has("shield", d0(nov1)):
        add_mission(uid, "shield", d0(nov1), d1(date(today.year, 12, 31)))


def sync_missions(uid):
    """Checks every active mission and creates whatever should exist right now."""
    u, c = get_user(), db()
    _, low, high = DIFFICULTY.get(u["difficulty"], DIFFICULTY["light"])
    n = datetime.now()
    nowS, today = n.strftime(FMT), n.date()
    for _ in range(3):   # finishing one mission can unlock the next
        for m in c.execute("SELECT * FROM missions WHERE user_id=? AND status='active' ORDER BY id", (uid,)).fetchall():
            evaluate(uid, dict(m), nowS)
        spawn(uid, u, low, high, today, nowS)
    c.execute("DELETE FROM missions WHERE user_id=? AND status IN ('expired','skipped') "
              "AND created_at < datetime('now','localtime','-30 days')", (uid,))


def describe(uid, m, sym, nowS):
    """Everything a template needs to draw one mission."""
    code, st = m["code"], "upcoming" if m["start_at"] > nowS else m["status"]
    card = {"id": m["id"], "code": code, "state": st, "manual": code in MANUAL, "pct": 0, "progress": "",
            "starts": pdate(m["start_at"]), "logged": m["logged"], "done_at": m["completed_at"]}
    tpl = MANUAL.get(code)
    if tpl:
        card.update(group=tpl["group"], title=tpl["title"], desc=tpl["desc"], label=tpl.get("label", ""),
                    rate=tpl.get("rate", 1), per=tpl.get("per") or 0, rates=tpl.get("rates") or [],
                    confirm=tpl.get("confirm", ""), fixed=0)
        if tpl.get("fixed"):
            amt = spare_amount(uid)
            card["fixed"] = amt
            card["progress"] = (f"Today's sweep: {fm(amt, sym)}" if amt > 0
                                else "Your balance is already a round hundred. Nothing to sweep today.")
        elif code == "weekend":
            card["progress"] = "Runs Saturday and Sunday."
        elif code in ("monthend", "shield") or tpl["group"] == "random":
            card["progress"] = "Open it when you are ready to log the amount."
        return card
    r = measure(uid, m) if st == "active" else None
    value, target, extra = r if r else (0, m["target"], {})
    t = m["target"]
    if code == "ladder":
        nxt = LADDER_MAX and (m["level"] % LADDER_MAX + 1)
        step = t / m["level"]
        card.update(group="grow", title=f"Ladder Climb, level {m['level']}",
                    desc=f"Save {fm(t, sym)} this week. Next comes {fm(step * nxt, sym)}"
                         + (" (the ladder restarts)." if nxt == 1 else "."))
        card["progress"] = f"{fm(value, sym)} of {fm(t, sym)} saved this week"
    elif code == "multiplier":
        card.update(group="grow", title=f"The Multiplier: {int(t)} deposits",
                    desc=f"Log {int(t)} deposits this week. Next week it becomes {int(t) + 1 if m['level'] < MULTI_MAX else 3}.")
        card["progress"] = f"{int(value)} of {int(t)} deposits"
    elif code == "boost":
        card.update(group="grow", title=f"Percentage Boost: {int(t)}%",
                    desc=f"Save {int(t)}% of your next payday (log it as Income). Next time it becomes "
                         f"{int(t) + 1 if m['level'] < BOOST_MAX else 5}%.")
        card["progress"] = ("Waiting for your next income deposit." if extra.get("waiting") else
                            f"{fm(value, sym)} of {fm(target, sym)} saved from your {fm(extra.get('income', 0), sym)} payday")
        value, target = (0, 1) if extra.get("waiting") else (value, target)
    elif code == "sprint":
        name = extra.get("goal") or (db().execute("SELECT name FROM goals WHERE id=?", (m["goal_id"],)).fetchone() or ["goal"])[0]
        card.update(group="grow", title=f"Goal Sprint: {name}",
                    desc=f"Push {name} from {m['ref']}% to {int(t)}% by pooling money into it.")
        card["progress"] = f"Now at {value:.0f}%, target {int(t)}%"
        span = max(t - m["ref"], 1)
        value, target = max(value - m["ref"], 0), span
    elif code == "checkin":
        card.update(group="loop", title="Daily Check-In",
                    desc=f"Log any deposit today, even {sym}20, to keep your daily streak alive.")
        card["progress"] = "Deposit logged today." if value else "No deposit logged yet today."
    elif code == "friday":
        fri = pdate(m["start_at"])
        card.update(group="loop", title="The Friday Rule", desc=f"Save {fm(t, sym)} on Friday, {fri:%B} {fri.day}.")
        card["progress"] = f"{fm(value, sym)} of {fm(t, sym)} saved"
    elif code == "payday":
        card.update(group="loop", title="Payday First",
                    desc=f"Within 24 hours of logging your income, transfer {fm(t, sym)} to savings.")
        card["progress"] = f"{fm(value, sym)} of {fm(t, sym)} transferred"
    elif code == "holiday":
        left = max((pdate(m["end_at"]).date() - date.today()).days, 0)
        card.update(group="season", title="Holiday Prep Sprint",
                    desc=f"4-week countdown: save {fm(t, sym)} before November 28.")
        card["progress"] = f"{fm(value, sym)} of {fm(t, sym)} saved, {left} days left"
    else:
        card.update(group="loop", title=code, desc="")
    if st == "active" and target:
        card["pct"] = max(0, min(100, round(value / target * 100)))
    return card


def mission_cards(uid):
    sym, nowS = cur_symbol(), datetime.now().strftime(FMT)
    cards = [describe(uid, dict(m), sym, nowS) for m in db().execute(
        "SELECT * FROM missions WHERE user_id=? AND status='active' ORDER BY start_at, id", (uid,))]
    groups = {"grow": [], "loop": [], "random": [], "season": []}
    for card in cards:
        groups[card["group"]].append(card)
    done = [describe(uid, dict(m), sym, nowS) for m in db().execute(
        "SELECT * FROM missions WHERE user_id=? AND status='done' ORDER BY completed_at DESC, id DESC LIMIT 8", (uid,))]
    for d in done:
        d["state"] = "done"
        d["progress"] = f"Logged {fm(d['logged'], sym)}" if d["logged"] else "Completed"
    swap = [{"code": k, **v, "rate": v.get("rate", 1), "per": v.get("per") or 0, "rates": [],
             "confirm": v.get("confirm", "")} for k, v in MANUAL.items() if v["group"] == "swap"]
    return groups, done, swap


# ---------- streaks, lifetime stats, badges, reminders ----------
def saved_days(uid):
    rows = db().execute(f"SELECT DISTINCT date(created_at) FROM transactions WHERE user_id=? AND kind='deposit' "
                        f"AND {SAVED}", (uid,)).fetchall()
    return {datetime.strptime(r[0], "%Y-%m-%d").date() for r in rows if r[0]}


def run_lengths(keys, step, now_key):
    keys = sorted(keys)
    best = cur = 0
    prev = None
    for k in keys:
        cur = cur + 1 if prev is not None and k - prev == step else 1
        best, prev = max(best, cur), k
    now_streak, k = 0, now_key if now_key in keys else now_key - step   # today may still be to come
    while k in keys:
        now_streak, k = now_streak + 1, k - step
    return now_streak, best


def streaks(uid):
    days = saved_days(uid)
    today = date.today()
    d_now, d_best = run_lengths(days, timedelta(days=1), today)
    w_now, w_best = run_lengths({monday(d) for d in days}, timedelta(days=7), monday(today))
    return {"day": d_now, "best_day": d_best, "week": w_now, "best_week": w_best, "days": days}


def lifetime_stats(uid):
    c, sym = db(), cur_symbol()
    life = c.execute(f"SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND kind='deposit' "
                     f"AND {SAVED}", (uid,)).fetchone()[0]
    st = streaks(uid)
    count = lambda code=None: c.execute("SELECT COUNT(*) FROM missions WHERE user_id=? AND status='done'" +
                                        (" AND code=?" if code else ""), (uid, code) if code else (uid,)).fetchone()[0]
    done, weekends = count(), count("weekend")
    top_ladder = c.execute("SELECT COUNT(*) FROM missions WHERE user_id=? AND code='ladder' AND status='done' "
                           "AND level>=?", (uid, LADDER_MAX)).fetchone()[0]
    goals_done = c.execute("SELECT COUNT(*) FROM goals WHERE user_id=? AND achieved=1", (uid,)).fetchone()[0]
    badges = [
        ("First Deposit", "Log your first saving.", life > 0),
        (f"First {fm(1000, sym)} Saved", f"Save {fm(1000, sym)} in total.", life >= 1000),
        (f"First {fm(10000, sym)} Saved", f"Save {fm(10000, sym)} in total.", life >= 10000),
        (f"{fm(100000, sym)} Club", f"Save {fm(100000, sym)} in total.", life >= 100000),
        ("7-Day Streak", "Save 7 days in a row.", st["best_day"] >= 7),
        ("30-Day Streak", "Save 30 days in a row.", st["best_day"] >= 30),
        ("4-Week Streak", "Save in 4 weeks in a row.", st["best_week"] >= 4),
        ("No-Spend Master", "Finish 3 Weekend Lockdowns.", weekends >= 3),
        ("Ladder Master", f"Reach the top of the Ladder Climb (level {LADDER_MAX}).", top_ladder > 0),
        ("Goal Getter", "Fully fund your first goal.", goals_done > 0),
        ("Mission Rookie", "Complete 10 missions.", done >= 10),
        ("Mission Veteran", "Complete 50 missions.", done >= 50),
    ]
    return {"lifetime": round(life, 2), "streak": st, "missions_done": done, "badges": badges,
            "unlocked": sum(1 for b in badges if b[2])}


def reminders(uid):
    """In-app nudges, controlled by the notification toggles in Account."""
    u, out = get_user(), []
    today, n = date.today(), datetime.now()
    st = streaks(uid)
    logged_today = today in st["days"]
    sym = cur_symbol()
    if u["notify_streak"] and st["day"] > 0 and not logged_today and n.hour >= 18:
        out.append(("warning", f"Streak saver: your {st['day']}-day streak ends tonight. "
                               f"Log any deposit, even {sym}20, to keep it."))
    elif u["notify_checkin"] and not logged_today:
        out.append(("info", f"Daily check-in: no deposit logged today yet. Even {sym}20 counts."))
    if u["notify_payday"] and is_payday(today, u["payday_schedule"]):
        out.append(("success", "Payday today. Log your income, then move your target amount to savings within 24 hours."))
    return out


# ---------- mission pages ----------
@app.route("/missions")
@login_required
def missions():
    uid = session["user_id"]
    sync_missions(uid)
    db().commit()
    groups, done, swap = mission_cards(uid)
    accounts = [{**dict(a), "balance": account_balance(a["id"])} for a in user_accounts(uid)]
    goals = db().execute("SELECT id, name FROM goals WHERE user_id=? AND achieved=0 ORDER BY id", (uid,)).fetchall()
    default = get_user()["default_goal_id"]
    if default not in [g["id"] for g in goals]:
        default = None
    return render_template("missions.html", groups=groups, done=done, swap=swap, accounts=accounts, goals=goals,
                           default_goal=default, streak=streaks(uid), done_count=lifetime_stats(uid)["missions_done"],
                           reminders=reminders(uid))


@app.route("/missions/random", methods=["POST"])
@login_required
def mission_random():
    uid, today = session["user_id"], date.today()
    prev = db().execute("SELECT code FROM missions WHERE user_id=? AND code LIKE 'r\\_%' ESCAPE '\\' "
                        "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    choices = [c for c in RANDOM_CODES if not prev or c != prev["code"]]
    code = random.choice(choices)
    db().execute("UPDATE missions SET status='skipped' WHERE user_id=? AND code LIKE 'r\\_%' ESCAPE '\\' "
                 "AND status='active'", (uid,))
    add_mission(uid, code, datetime.now().strftime(FMT), d1(today))
    db().commit()
    flash(f"New random mission: {MANUAL[code]['title']}. It lasts until the end of today.", "success")
    return redirect(url_for("missions", _anchor="random"))


@app.route("/missions/<int:mid>/skip", methods=["POST"])
@login_required
def mission_skip(mid):
    m = get_owned("missions", mid)
    if m and m["status"] == "active" and m["code"].startswith("r_"):
        db().execute("UPDATE missions SET status='skipped' WHERE id=?", (mid,))
        db().commit()
    return redirect(url_for("missions", _anchor="random"))


@app.route("/missions/log", methods=["POST"])
@login_required
def mission_log():
    """Completes a hand-logged mission: saves a deposit and can pool it straight into a goal."""
    f, uid = request.form, session["user_id"]
    code = f.get("code")
    tpl = MANUAL.get(code)
    mid = f.get("mission_id", "")
    row = get_owned("missions", int(mid)) if mid.isdigit() else None
    if not tpl or (row and (row["code"] != code or row["status"] != "active")) or (not row and tpl["group"] != "swap"):
        flash("That mission is no longer available.", "danger")
        return redirect(url_for("missions"))
    if tpl.get("fixed"):
        amount = spare_amount(uid)
    else:
        value = parse_amount(f.get("value"))
        rate = tpl.get("rate", 1)
        if tpl.get("rates"):
            try:
                pct = int(f.get("rate", ""))
            except ValueError:
                pct = 0
            rate = pct / 100 if pct in tpl["rates"] else None
        if value is None or rate is None:
            flash("Enter a valid amount.", "danger")
            return redirect(url_for("missions"))
        per = tpl.get("per")
        amount = round((int(value // per) * rate) if per else value * rate, 2)
    if amount <= 0:
        flash("There is nothing to save for this mission yet.", "danger")
        return redirect(url_for("missions"))
    raw = f.get("account_id", "")
    acct = get_owned("accounts", int(raw)) if raw.isdigit() else None
    if not acct:
        flash("Choose where the money is saved, or add a bank, digital bank or cash first.", "danger")
        return redirect(url_for("missions"))
    db().execute("INSERT INTO transactions(user_id,account_id,kind,amount,note,category) VALUES(?,?,?,?,?,?)",
                 (uid, acct["id"], "deposit", amount, f"Mission: {tpl['title']}", "savings"))
    msg = f"{tpl['title']} complete. Saved {peso(amount)} in {acct['name']}."
    raw_goal = f.get("goal_id", "")
    goal = get_owned("goals", int(raw_goal)) if raw_goal.isdigit() else None
    if goal and not goal["achieved"]:
        put = min(amount, round(goal["target"] - goal_pooled(goal["id"]), 2))
        if put > 0:
            db().execute("INSERT INTO transactions(user_id,account_id,kind,amount,note,category,goal_id) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (uid, acct["id"], "withdraw", put, f"Pooled for goal: {goal['name']}", "expense", goal["id"]))
            msg += f" {peso(put)} pooled into {goal['name']}."
            if complete_goal_if_funded(goal["id"]):
                msg += " Goal achieved."
    now = datetime.now().strftime(FMT)
    if row:
        db().execute("UPDATE missions SET status='done', completed_at=?, logged=? WHERE id=?", (now, amount, row["id"]))
    else:
        db().execute("INSERT INTO missions(user_id,code,start_at,end_at,status,logged,completed_at) "
                     "VALUES(?,?,?,?,?,?,?)", (uid, code, now, now, "done", amount, now))
    sync_missions(uid)
    db().commit()
    flash(msg, "success")
    return redirect(url_for("missions"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=True)
