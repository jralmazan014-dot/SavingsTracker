import os
import sqlite3
from functools import wraps
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g)
from werkzeug.security import generate_password_hash, check_password_hash

# HTML and CSS live in the Web folder (one level up from this file)
app = Flask(__name__, template_folder="../Web", static_folder="../Web")
app.secret_key = os.environ.get("SECRET_KEY", "change-this-in-production")
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "savings.db")

SECURITY_QUESTIONS = [
    "What was the name of your first pet?",
    "What is your mother's maiden name?",
    "What city were you born in?",
    "What was your first school's name?",
    "What is your favorite food?",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    first_name TEXT DEFAULT '',
    last_name TEXT DEFAULT '',
    security_question TEXT DEFAULT '',
    security_answer_hash TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS transactions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('deposit','withdraw')),
    amount REAL NOT NULL,
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS goals(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    target REAL NOT NULL);
"""


def init_db():
    with sqlite3.connect(DB) as c:
        c.executescript(SCHEMA)
        # upgrade an older database that lacks the new columns
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        for col in ("first_name", "last_name", "security_question", "security_answer_hash"):
            if col not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT DEFAULT ''")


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
def inject_user():
    return {"current_user": get_user()}


@app.template_filter("peso")
def peso(v):
    return f"₱{v:,.2f}"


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


def parse_amount(raw):
    try:
        v = round(float(raw), 2)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def signed(kind, amount):
    return amount if kind == "deposit" else -amount


def balance(uid, exclude_id=None):
    row = db().execute(
        "SELECT COALESCE(SUM(CASE WHEN kind='deposit' THEN amount ELSE -amount END),0) "
        "FROM transactions WHERE user_id=? AND id IS NOT ?", (uid, exclude_id)).fetchone()
    return round(row[0], 2)


def get_owned(table, item_id):
    return db().execute(f"SELECT * FROM {table} WHERE id=? AND user_id=?",
                        (item_id, session["user_id"])).fetchone()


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
    username, password = norm(f.get("username"))[:50], f.get("password", "")
    question, answer = f.get("security_question"), norm(f.get("security_answer"))
    if not (first and last and username and answer) or question not in SECURITY_QUESTIONS:
        flash("Please fill in every field.", "danger")
    elif len(password) < 6:
        flash("Password must be at least 6 characters.", "danger")
    elif password != f.get("confirm_password"):
        flash("Passwords do not match.", "danger")
    else:
        try:
            cur = db().execute(
                "INSERT INTO users(username,password_hash,first_name,last_name,"
                "security_question,security_answer_hash) VALUES(?,?,?,?,?,?)",
                (username, generate_password_hash(password), first, last,
                 question, generate_password_hash(answer)))
            db().commit()
        except sqlite3.IntegrityError:
            flash("That username is already taken.", "danger")
            return page()
        session["user_id"] = cur.lastrowid
        flash("Account created! Start by creating your first goal.", "success")
        return redirect(url_for("dashboard"))
    return page()


@app.route("/login", methods=["POST"])
def login():
    user = db().execute("SELECT * FROM users WHERE username=?",
                        (norm(request.form.get("username")),)).fetchone()
    if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
        session["user_id"] = user["id"]
        return redirect(url_for("dashboard"))
    flash("Invalid username or password.", "danger")
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "GET":
        return render_template("forgot.html", user=None)
    username = norm(request.form.get("username"))
    user = db().execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not user or not user["security_answer_hash"]:
        flash("No recoverable account found for that username.", "danger")
        return render_template("forgot.html", user=None)
    if request.form.get("step") != "reset":
        return render_template("forgot.html", user=user)   # show the question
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
        flash("Password reset! You can log in now.", "success")
        return redirect(url_for("index"))
    return render_template("forgot.html", user=user)


# ---------- account settings ----------
@app.route("/account")
@login_required
def account():
    return render_template("account.html", questions=SECURITY_QUESTIONS)


@app.route("/account/profile", methods=["POST"])
@login_required
def update_profile():
    first, last = clean(request.form.get("first_name")), clean(request.form.get("last_name"))
    username = norm(request.form.get("username"))[:50]
    if not (first and last and username):
        flash("First name, last name and username are required.", "danger")
    else:
        try:
            db().execute("UPDATE users SET first_name=?, last_name=?, username=? WHERE id=?",
                         (first, last, username, session["user_id"]))
            db().commit()
            flash("Profile updated.", "success")
        except sqlite3.IntegrityError:
            flash("That username is already taken.", "danger")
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
@app.route("/dashboard")
@login_required
def dashboard():
    uid = session["user_id"]
    bal = balance(uid)
    txs = db().execute("SELECT * FROM transactions WHERE user_id=? "
                       "ORDER BY created_at DESC, id DESC", (uid,)).fetchall()
    goals = []
    for gl in db().execute("SELECT * FROM goals WHERE user_id=? ORDER BY id", (uid,)):
        pct = max(0, min(100, bal / gl["target"] * 100))
        goals.append({**dict(gl), "pct": round(pct)})
    return render_template("dashboard.html", balance=bal, txs=txs, goals=goals)


# ---------- transactions CRUD ----------
@app.route("/transactions/add", methods=["POST"])
@login_required
def add_transaction():
    uid, kind = session["user_id"], request.form.get("kind")
    amount = parse_amount(request.form.get("amount"))
    if kind not in ("deposit", "withdraw") or amount is None:
        flash("Enter a valid amount greater than 0.", "danger")
    elif balance(uid) + signed(kind, amount) < 0:
        flash("You can't withdraw more than your total savings.", "danger")
    else:
        db().execute("INSERT INTO transactions(user_id,kind,amount,note) VALUES(?,?,?,?)",
                     (uid, kind, amount, request.form.get("note", "").strip()))
        db().commit()
        flash("Transaction added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/transactions/<int:tid>/edit", methods=["GET", "POST"])
@login_required
def edit_transaction(tid):
    tx = get_owned("transactions", tid)
    if not tx:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        kind = request.form.get("kind")
        amount = parse_amount(request.form.get("amount"))
        if kind not in ("deposit", "withdraw") or amount is None:
            flash("Enter a valid amount greater than 0.", "danger")
        elif balance(session["user_id"], tid) + signed(kind, amount) < 0:
            flash("That change would make your savings negative.", "danger")
        else:
            db().execute("UPDATE transactions SET kind=?, amount=?, note=? WHERE id=?",
                         (kind, amount, request.form.get("note", "").strip(), tid))
            db().commit()
            flash("Transaction updated.", "success")
            return redirect(url_for("dashboard"))
    return render_template("edit.html", item=tx, what="transaction")


@app.route("/transactions/<int:tid>/delete", methods=["POST"])
@login_required
def delete_transaction(tid):
    if get_owned("transactions", tid):
        if balance(session["user_id"], tid) < 0:
            flash("Deleting this would make your savings negative.", "danger")
        else:
            db().execute("DELETE FROM transactions WHERE id=?", (tid,))
            db().commit()
            flash("Transaction deleted.", "info")
    return redirect(url_for("dashboard"))


# ---------- goals CRUD ----------
@app.route("/goals/add", methods=["POST"])
@login_required
def add_goal():
    name = request.form.get("name", "").strip()
    target = parse_amount(request.form.get("target"))
    if not name or target is None:
        flash("Enter a goal name and a target amount greater than 0.", "danger")
    else:
        db().execute("INSERT INTO goals(user_id,name,target) VALUES(?,?,?)",
                     (session["user_id"], name, target))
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
            db().commit()
            flash("Goal updated.", "success")
            return redirect(url_for("dashboard"))
    return render_template("edit.html", item=goal, what="goal")


@app.route("/goals/<int:gid>/delete", methods=["POST"])
@login_required
def delete_goal(gid):
    if get_owned("goals", gid):
        db().execute("DELETE FROM goals WHERE id=?", (gid,))
        db().commit()
        flash("Goal deleted.", "info")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=True)
