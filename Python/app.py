import os
import sqlite3
from functools import wraps
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__, template_folder="../Web", static_folder="../Web")
app.secret_key = os.environ.get("SECRET_KEY", "change-this-in-production")
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "savings.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL);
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


with sqlite3.connect(DB) as _c:
    _c.executescript(SCHEMA)


@app.template_filter("peso")
def peso(v):
    return f"₱{v:,.2f}"


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if "user_id" not in session:
            return redirect(url_for("index"))
        return f(*a, **kw)
    return wrapper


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
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@app.route("/signup", methods=["POST"])
def signup():
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if not username or len(password) < 4:
        flash("Enter a username and a password of at least 4 characters.", "danger")
        return redirect(url_for("index"))
    try:
        cur = db().execute("INSERT INTO users(username, password_hash) VALUES(?,?)",
                           (username, generate_password_hash(password)))
        db().commit()
    except sqlite3.IntegrityError:
        flash("That username is already taken.", "danger")
        return redirect(url_for("index"))
    session["user_id"], session["username"] = cur.lastrowid, username
    flash("Account created! Start by creating your first goal.", "success")
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["POST"])
def login():
    username = request.form.get("username", "").strip().lower()
    user = db().execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
        session["user_id"], session["username"] = user["id"], user["username"]
        return redirect(url_for("dashboard"))
    flash("Invalid username or password.", "danger")
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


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
    app.run(host="0.0.0.0", port=5001, debug=True)
