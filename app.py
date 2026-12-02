"""
eFootball League Manager
------------------------
Flask + SQLite (no extra database setup needed).

Run:
    pip install flask
    python app.py
Open http://localhost:5000

Optional environment variables:
    ADMIN_PASSWORD  -> if set, only logged-in admins can add/delete results
    SECRET_KEY      -> session secret (set this if you use ADMIN_PASSWORD)
    EFOOTBALL_DB    -> path of the sqlite file (default: efootball.db next to app.py)
    PORT            -> port to run on (default 5000)
"""
import hmac
import os
import random
import sqlite3
from datetime import datetime
from functools import wraps

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from jinja2 import DictLoader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("EFOOTBALL_DB", os.path.join(BASE_DIR, "efootball.db"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")

# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS tournaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ongoing',
    created_at TEXT NOT NULL,
    finished_at TEXT,
    winner_name TEXT,
    winner_points INTEGER,
    top_scorer_name TEXT,
    top_scorer_goals INTEGER
);

CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    UNIQUE (tournament_id, name)
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    home_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    away_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    home_goals INTEGER NOT NULL CHECK (home_goals >= 0),
    away_goals INTEGER NOT NULL CHECK (away_goals >= 0),
    played_at TEXT NOT NULL,
    CHECK (home_id != away_id)
);

CREATE TABLE IF NOT EXISTS fixtures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    round_no INTEGER NOT NULL,
    home_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    away_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    match_id INTEGER REFERENCES matches(id) ON DELETE SET NULL,
    CHECK (home_id != away_id)
);
"""


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    con.commit()
    con.close()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def now_str():
    return datetime.now().strftime("%d %b %Y, %H:%M")


def is_admin():
    return (not ADMIN_PASSWORD) or session.get("admin") is True


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not is_admin():
            flash("Please log in as admin to do that.", "error")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_globals():
    return {"is_admin": is_admin, "password_enabled": bool(ADMIN_PASSWORD)}


def parse_goals(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if 0 <= n <= 99 else None


def get_tournament(db, tid):
    t = db.execute("SELECT * FROM tournaments WHERE id = ?", (tid,)).fetchone()
    if t is None:
        abort(404)
    return t


def parse_team_names(raw):
    """Split on new lines / commas, strip, remove duplicates (case-insensitive)."""
    seen, names = set(), []
    for part in (raw or "").replace(",", "\n").splitlines():
        name = " ".join(part.split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def generate_rounds(team_ids):
    """Single round-robin (circle method): every pair of teams meets exactly once.
    Returns a list of rounds; each round is a list of (home_id, away_id)."""
    ids = list(team_ids)
    random.shuffle(ids)
    if len(ids) % 2:
        ids.append(None)  # None = bye (odd number of teams)
    n = len(ids)
    rounds = []
    for r in range(n - 1):
        pairs = []
        for i in range(n // 2):
            a, b = ids[i], ids[n - 1 - i]
            if a is None or b is None:
                continue
            # alternate home/away so teams do not always play at home
            if (i == 0 and r % 2) or (i > 0 and (r + i) % 2):
                a, b = b, a
            pairs.append((a, b))
        rounds.append(pairs)
        ids = [ids[0]] + [ids[-1]] + ids[1:-1]  # rotate all but the first team
    return rounds


def compute_table(db, tid):
    """Build the league table: 3 pts win, 1 pt draw.
    Sorted by Points, Goal Difference, Goals For, then name."""
    teams = db.execute(
        "SELECT id, name FROM teams WHERE tournament_id = ?", (tid,)
    ).fetchall()
    rows = {
        t["id"]: {"id": t["id"], "name": t["name"], "p": 0, "w": 0, "d": 0,
                  "l": 0, "gf": 0, "ga": 0, "gd": 0, "pts": 0, "form": []}
        for t in teams
    }
    matches = db.execute(
        "SELECT * FROM matches WHERE tournament_id = ? ORDER BY id", (tid,)
    ).fetchall()
    for m in matches:
        h, a = rows[m["home_id"]], rows[m["away_id"]]
        hg, ag = m["home_goals"], m["away_goals"]
        h["p"] += 1
        a["p"] += 1
        h["gf"] += hg
        h["ga"] += ag
        a["gf"] += ag
        a["ga"] += hg
        if hg > ag:
            h["w"] += 1
            a["l"] += 1
            h["pts"] += 3
            h["form"].append("W")
            a["form"].append("L")
        elif hg < ag:
            a["w"] += 1
            h["l"] += 1
            a["pts"] += 3
            a["form"].append("W")
            h["form"].append("L")
        else:
            h["d"] += 1
            a["d"] += 1
            h["pts"] += 1
            a["pts"] += 1
            h["form"].append("D")
            a["form"].append("D")
    for r in rows.values():
        r["gd"] = r["gf"] - r["ga"]
        r["form"] = r["form"][-5:]
    table = sorted(
        rows.values(),
        key=lambda r: (-r["pts"], -r["gd"], -r["gf"], r["name"].lower()),
    )
    for i, r in enumerate(table, 1):
        r["pos"] = i
    return table, len(matches)


# ----------------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if not ADMIN_PASSWORD:
        return redirect(url_for("index"))
    if request.method == "POST":
        pw = request.form.get("password", "")
        if hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
            session["admin"] = True
            flash("Logged in.", "ok")
            return redirect(url_for("index"))
        flash("Wrong password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("admin", None)
    flash("Logged out.", "ok")
    return redirect(url_for("index"))


# ----------------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    db = get_db()
    tournaments = db.execute(
        """SELECT t.*,
                  (SELECT COUNT(*) FROM teams WHERE tournament_id = t.id) AS team_count,
                  (SELECT COUNT(*) FROM matches WHERE tournament_id = t.id) AS match_count
           FROM tournaments t ORDER BY t.id DESC"""
    ).fetchall()
    return render_template("index.html", tournaments=tournaments)


@app.route("/tournament/new", methods=["POST"])
@admin_required
def create_tournament():
    name = " ".join(request.form.get("name", "").split())
    team_names = parse_team_names(request.form.get("teams", ""))
    if not name:
        flash("Tournament name is required.", "error")
        return redirect(url_for("index"))
    if len(team_names) < 2:
        flash("Add at least 2 different teams (one per line).", "error")
        return redirect(url_for("index"))
    db = get_db()
    cur = db.execute(
        "INSERT INTO tournaments (name, status, created_at) VALUES (?, 'ongoing', ?)",
        (name, now_str()),
    )
    tid = cur.lastrowid
    db.executemany(
        "INSERT INTO teams (tournament_id, name) VALUES (?, ?)",
        [(tid, n) for n in team_names],
    )
    db.commit()
    flash("Tournament created.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>")
def tournament(tid):
    db = get_db()
    t = get_tournament(db, tid)
    table, match_count = compute_table(db, tid)
    teams_sorted = sorted(table, key=lambda r: r["name"].lower())
    matches = db.execute(
        """SELECT m.*, h.name AS home_name, a.name AS away_name
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id
           WHERE m.tournament_id = ? ORDER BY m.id DESC""",
        (tid,),
    ).fetchall()
    scorers = sorted(table, key=lambda r: (-r["gf"], r["name"].lower()))
    played = [r for r in table if r["p"] > 0]
    best_defence = min(played, key=lambda r: (r["ga"], r["name"].lower())) if played else None
    fixture_rows = db.execute(
        """SELECT f.*, h.name AS home_name, a.name AS away_name,
                  m.home_goals AS hg, m.away_goals AS ag
           FROM fixtures f
           JOIN teams h ON h.id = f.home_id
           JOIN teams a ON a.id = f.away_id
           LEFT JOIN matches m ON m.id = f.match_id
           WHERE f.tournament_id = ? ORDER BY f.round_no, f.id""",
        (tid,),
    ).fetchall()
    rounds = {}
    for f in fixture_rows:
        rounds.setdefault(f["round_no"], []).append(f)
    fixtures_total = len(fixture_rows)
    fixtures_played = sum(1 for f in fixture_rows if f["match_id"] is not None)
    return render_template(
        "tournament.html", t=t, table=table, teams=teams_sorted, matches=matches,
        match_count=match_count, scorers=scorers, best_defence=best_defence,
        rounds=sorted(rounds.items()), fixtures_total=fixtures_total,
        fixtures_played=fixtures_played,
    )


@app.route("/tournament/<int:tid>/match", methods=["POST"])
@admin_required
def add_match(tid):
    db = get_db()
    t = get_tournament(db, tid)
    if t["status"] != "ongoing":
        flash("This tournament is finished. Reopen it to add results.", "error")
        return redirect(url_for("tournament", tid=tid))
    try:
        home_id = int(request.form.get("home_id", ""))
        away_id = int(request.form.get("away_id", ""))
    except ValueError:
        flash("Select both teams.", "error")
        return redirect(url_for("tournament", tid=tid))
    hg = parse_goals(request.form.get("home_goals"))
    ag = parse_goals(request.form.get("away_goals"))
    if home_id == away_id:
        flash("A team cannot play itself.", "error")
        return redirect(url_for("tournament", tid=tid))
    if hg is None or ag is None:
        flash("Goals must be whole numbers between 0 and 99.", "error")
        return redirect(url_for("tournament", tid=tid))
    valid = db.execute(
        "SELECT COUNT(*) AS c FROM teams WHERE tournament_id = ? AND id IN (?, ?)",
        (tid, home_id, away_id),
    ).fetchone()["c"]
    if valid != 2:
        flash("Invalid teams for this tournament.", "error")
        return redirect(url_for("tournament", tid=tid))
    cur = db.execute(
        """INSERT INTO matches (tournament_id, home_id, away_id, home_goals, away_goals, played_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (tid, home_id, away_id, hg, ag, now_str()),
    )
    # if this pair has a pending fixture, mark it as played
    db.execute(
        """UPDATE fixtures SET match_id = ?
           WHERE id = (SELECT id FROM fixtures
                       WHERE tournament_id = ? AND match_id IS NULL
                         AND ((home_id = ? AND away_id = ?) OR (home_id = ? AND away_id = ?))
                       ORDER BY round_no LIMIT 1)""",
        (cur.lastrowid, tid, home_id, away_id, away_id, home_id),
    )
    db.commit()
    flash("Result saved. Table updated.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>/fixtures/generate", methods=["POST"])
@admin_required
def generate_fixtures(tid):
    db = get_db()
    t = get_tournament(db, tid)
    if t["status"] != "ongoing":
        flash("Reopen the tournament before generating fixtures.", "error")
        return redirect(url_for("tournament", tid=tid))
    team_ids = [r["id"] for r in db.execute(
        "SELECT id FROM teams WHERE tournament_id = ?", (tid,)).fetchall()]
    if len(team_ids) < 2:
        flash("Need at least 2 teams to generate fixtures.", "error")
        return redirect(url_for("tournament", tid=tid))
    # pairs that already have a result are not scheduled again
    played = {frozenset((m["home_id"], m["away_id"])) for m in db.execute(
        "SELECT home_id, away_id FROM matches WHERE tournament_id = ?", (tid,)).fetchall()}
    db.execute("DELETE FROM fixtures WHERE tournament_id = ?", (tid,))
    round_no = 0
    created = 0
    for pairs in generate_rounds(team_ids):
        pairs = [p for p in pairs if frozenset(p) not in played]
        if not pairs:
            continue
        round_no += 1
        db.executemany(
            "INSERT INTO fixtures (tournament_id, round_no, home_id, away_id) VALUES (?, ?, ?, ?)",
            [(tid, round_no, h, a) for h, a in pairs],
        )
        created += len(pairs)
    db.commit()
    if created:
        flash(f"Fixtures generated: {created} games over {round_no} rounds.", "ok")
    else:
        flash("Every pair of teams has already played - nothing left to schedule.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/fixture/<int:fid>/result", methods=["POST"])
@admin_required
def fixture_result(fid):
    db = get_db()
    f = db.execute("SELECT * FROM fixtures WHERE id = ?", (fid,)).fetchone()
    if f is None:
        abort(404)
    tid = f["tournament_id"]
    t = get_tournament(db, tid)
    if t["status"] != "ongoing":
        flash("This tournament is finished. Reopen it to add results.", "error")
    elif f["match_id"] is not None:
        flash("That fixture already has a result.", "error")
    else:
        hg = parse_goals(request.form.get("home_goals"))
        ag = parse_goals(request.form.get("away_goals"))
        if hg is None or ag is None:
            flash("Goals must be whole numbers between 0 and 99.", "error")
        else:
            cur = db.execute(
                """INSERT INTO matches (tournament_id, home_id, away_id, home_goals, away_goals, played_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (tid, f["home_id"], f["away_id"], hg, ag, now_str()),
            )
            db.execute("UPDATE fixtures SET match_id = ? WHERE id = ?", (cur.lastrowid, fid))
            db.commit()
            flash("Result saved. Table updated.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>/fixtures/clear", methods=["POST"])
@admin_required
def clear_fixtures(tid):
    db = get_db()
    get_tournament(db, tid)
    db.execute("DELETE FROM fixtures WHERE tournament_id = ?", (tid,))
    db.commit()
    flash("Fixtures cleared. Played results are kept.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/match/<int:mid>/delete", methods=["POST"])
@admin_required
def delete_match(mid):
    db = get_db()
    m = db.execute("SELECT * FROM matches WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    t = get_tournament(db, m["tournament_id"])
    if t["status"] != "ongoing":
        flash("Reopen the tournament before deleting results.", "error")
    else:
        db.execute("DELETE FROM matches WHERE id = ?", (mid,))
        db.commit()
        flash("Result deleted. Table updated.", "ok")
    return redirect(url_for("tournament", tid=t["id"]))


@app.route("/tournament/<int:tid>/finish", methods=["POST"])
@admin_required
def finish_tournament(tid):
    db = get_db()
    t = get_tournament(db, tid)
    table, match_count = compute_table(db, tid)
    if t["status"] != "ongoing":
        return redirect(url_for("tournament", tid=tid))
    if match_count == 0:
        flash("Play at least one match before finishing the tournament.", "error")
        return redirect(url_for("tournament", tid=tid))
    winner = table[0]
    top = sorted(table, key=lambda r: (-r["gf"], r["name"].lower()))[0]
    db.execute(
        """UPDATE tournaments
           SET status = 'completed', finished_at = ?, winner_name = ?, winner_points = ?,
               top_scorer_name = ?, top_scorer_goals = ?
           WHERE id = ?""",
        (now_str(), winner["name"], winner["pts"], top["name"], top["gf"], tid),
    )
    db.commit()
    flash(f"Tournament finished. Champion: {winner['name']}", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>/reopen", methods=["POST"])
@admin_required
def reopen_tournament(tid):
    db = get_db()
    get_tournament(db, tid)
    db.execute(
        """UPDATE tournaments
           SET status = 'ongoing', finished_at = NULL, winner_name = NULL,
               winner_points = NULL, top_scorer_name = NULL, top_scorer_goals = NULL
           WHERE id = ?""",
        (tid,),
    )
    db.commit()
    flash("Tournament reopened.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>/delete", methods=["POST"])
@admin_required
def delete_tournament(tid):
    db = get_db()
    get_tournament(db, tid)
    db.execute("DELETE FROM tournaments WHERE id = ?", (tid,))
    db.commit()
    flash("Tournament deleted.", "ok")
    return redirect(url_for("index"))


@app.route("/hall-of-fame")
def hall_of_fame():
    db = get_db()
    champions = db.execute(
        "SELECT * FROM tournaments WHERE status = 'completed' ORDER BY id DESC"
    ).fetchall()

    stats = {}

    def entry(name):
        key = name.lower()
        if key not in stats:
            stats[key] = {"name": name, "titles": 0, "scorer_awards": 0, "p": 0,
                          "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0}
        return stats[key]

    rows = db.execute(
        """SELECT h.name AS hn, a.name AS an, m.home_goals AS hg, m.away_goals AS ag
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id"""
    ).fetchall()
    for r in rows:
        h, a = entry(r["hn"]), entry(r["an"])
        h["p"] += 1
        a["p"] += 1
        h["gf"] += r["hg"]
        h["ga"] += r["ag"]
        a["gf"] += r["ag"]
        a["ga"] += r["hg"]
        if r["hg"] > r["ag"]:
            h["w"] += 1
            a["l"] += 1
        elif r["hg"] < r["ag"]:
            a["w"] += 1
            h["l"] += 1
        else:
            h["d"] += 1
            a["d"] += 1
    for c in champions:
        if c["winner_name"]:
            entry(c["winner_name"])["titles"] += 1
        if c["top_scorer_name"]:
            entry(c["top_scorer_name"])["scorer_awards"] += 1

    all_time = sorted(
        stats.values(),
        key=lambda s: (-s["titles"], -s["scorer_awards"], -s["gf"], s["name"].lower()),
    )
    return render_template("hall.html", champions=champions, all_time=all_time)


# ----------------------------------------------------------------------------
# Templates (kept inside this file so the project is a single file)
# ----------------------------------------------------------------------------
TEMPLATES = {
    "base.html": """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}eFootball League Manager{% endblock %}</title>
<style>
:root{--bg:#0e1420;--card:#172033;--line:#26324a;--text:#e8edf7;--muted:#8d9bb5;
--accent:#2ecc71;--gold:#f5c542;--red:#e5534b;--blue:#4c8dff;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;line-height:1.45}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1000px;margin:0 auto;padding:0 16px}
header{background:#0a0f19;border-bottom:1px solid var(--line)}
.nav{display:flex;align-items:center;justify-content:space-between;height:56px}
.brand{font-weight:700;font-size:1.1rem;color:var(--text)}
nav a{margin-left:18px;color:var(--muted)}nav a:hover{color:var(--text);text-decoration:none}
main{padding:24px 0 60px}
h1{margin:0 0 4px;font-size:1.7rem}h2{margin:28px 0 12px;font-size:1.15rem}
.sub{color:var(--muted);margin:0 0 18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.grid{display:grid;gap:14px}
.grid.cols4{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
.grid.cols2{grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.stat .label{color:var(--muted);font-size:.8rem;text-transform:uppercase;letter-spacing:.05em}
.stat .value{font-size:1.25rem;font-weight:700;margin-top:4px}
.stat .small{color:var(--muted);font-size:.85rem}
.flash{padding:10px 14px;border-radius:8px;margin-bottom:14px;border:1px solid}
.flash.ok{background:#12301f;border-color:#1d5a37;color:#9be6b8}
.flash.error{background:#34171a;border-color:#6b2a2f;color:#ffb3b3}
table{width:100%;border-collapse:collapse}
th,td{padding:9px 8px;text-align:center;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-size:.78rem;text-transform:uppercase;letter-spacing:.04em;font-weight:600}
td.team,th.team{text-align:left}
tbody tr:hover{background:#1b2640}
.scroll{overflow-x:auto}
.pos{font-weight:700;width:36px}
tr.first td{background:rgba(245,197,66,.08)}
tr.first .pos{color:var(--gold)}
.pts{font-weight:800}
.pos-gd{color:var(--accent)}.neg-gd{color:var(--red)}
.form span{display:inline-block;width:20px;height:20px;line-height:20px;border-radius:50%;font-size:.7rem;font-weight:700;margin:0 1px;color:#0b1220}
.form .W{background:var(--accent)}.form .D{background:#9aa6bd}.form .L{background:var(--red)}
label{display:block;font-size:.85rem;color:var(--muted);margin-bottom:4px}
input,select,textarea{width:100%;padding:9px 10px;border-radius:8px;border:1px solid var(--line);background:#0e1626;color:var(--text);font:inherit}
textarea{min-height:130px;resize:vertical}
.row{display:grid;grid-template-columns:1fr 90px 90px 1fr;gap:10px;align-items:end}
@media(max-width:640px){.row{grid-template-columns:1fr 1fr}}
button,.btn{display:inline-block;padding:9px 16px;border-radius:8px;border:0;background:var(--accent);color:#04210f;font-weight:700;cursor:pointer;font:inherit;font-weight:700}
button.secondary{background:#2a3858;color:var(--text)}
button.danger{background:#5b2227;color:#ffd3d3}
button.small{padding:4px 10px;font-size:.8rem}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:.75rem;font-weight:700}
.badge.ongoing{background:#17335c;color:#9cc2ff}.badge.completed{background:#3b3114;color:var(--gold)}
.match{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 0;border-bottom:1px solid var(--line)}
.match:last-child{border-bottom:0}
.score{font-weight:800;padding:2px 10px;background:#0e1626;border-radius:6px;margin:0 8px}
.muted{color:var(--muted)}.right{text-align:right}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}
.bar{height:6px;background:#0e1626;border-radius:4px;overflow:hidden;margin-top:6px}
.bar>div{height:100%;background:var(--accent)}
.trophy{color:var(--gold)}
.fx-round{margin:0 0 6px;font-size:.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.fx{display:grid;grid-template-columns:1fr auto 1fr auto;gap:10px;align-items:center;padding:8px 0;border-bottom:1px solid var(--line)}
.fx:last-child{border-bottom:0}
.fx .h{text-align:right}
.fx input[type=number]{width:54px;padding:5px 6px;text-align:center}
.fx form{display:flex;gap:6px;align-items:center;margin:0}
.fx .vs{color:var(--muted);font-size:.8rem}
.fx.done .score{margin:0}
@media(max-width:640px){.fx{grid-template-columns:1fr auto 1fr}.fx>:last-child{grid-column:1/-1;justify-self:end}}
</style>
</head>
<body>
<header><div class="wrap nav">
  <a class="brand" href="{{ url_for('index') }}">&#9917; eFootball League</a>
  <nav>
    <a href="{{ url_for('index') }}">Tournaments</a>
    <a href="{{ url_for('hall_of_fame') }}">Hall of Fame</a>
    {% if password_enabled %}
      {% if is_admin() %}<a href="{{ url_for('logout') }}">Logout</a>
      {% else %}<a href="{{ url_for('login') }}">Admin login</a>{% endif %}
    {% endif %}
  </nav>
</div></header>
<main class="wrap">
  {% with messages = get_flashed_messages(with_categories=true) %}
    {% for cat, msg in messages %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
  {% endwith %}
  {% block content %}{% endblock %}
</main>
</body>
</html>""",

    "login.html": """{% extends "base.html" %}
{% block title %}Admin login{% endblock %}
{% block content %}
<h1>Admin login</h1>
<p class="sub">Only admins can add or delete results.</p>
<form method="post" class="card" style="max-width:360px">
  <label for="password">Password</label>
  <input id="password" type="password" name="password" required autofocus>
  <div class="actions"><button type="submit">Log in</button></div>
</form>
{% endblock %}""",

    "index.html": """{% extends "base.html" %}
{% block content %}
<h1>Tournaments</h1>
<p class="sub">Pick a tournament to see its league table and add results.</p>

{% if tournaments %}
<div class="grid cols2">
  {% for t in tournaments %}
  <a href="{{ url_for('tournament', tid=t['id']) }}" class="card" style="color:inherit;text-decoration:none">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
      <strong style="font-size:1.1rem">{{ t['name'] }}</strong>
      <span class="badge {{ t['status'] }}">{{ t['status']|capitalize }}</span>
    </div>
    <div class="muted" style="margin-top:6px">{{ t['team_count'] }} teams &middot; {{ t['match_count'] }} matches played</div>
    {% if t['status'] == 'completed' %}
      <div style="margin-top:8px"><span class="trophy">&#127942;</span> {{ t['winner_name'] }}
        <span class="muted">({{ t['winner_points'] }} pts)</span></div>
    {% endif %}
  </a>
  {% endfor %}
</div>
{% else %}
<div class="card muted">No tournaments yet.{% if is_admin() %} Create your first one below.{% endif %}</div>
{% endif %}

{% if is_admin() %}
<h2>Create a new tournament</h2>
<form method="post" action="{{ url_for('create_tournament') }}" class="card">
  <label for="name">Tournament name</label>
  <input id="name" name="name" placeholder="e.g. Season 1 - Champions League" required maxlength="80">
  <div style="height:12px"></div>
  <label for="teams">Teams (one per line, or comma separated)</label>
  <textarea id="teams" name="teams" placeholder="Real Madrid&#10;Barcelona&#10;Liverpool&#10;Bayern" required></textarea>
  <div class="actions"><button type="submit">Create tournament</button></div>
</form>
{% endif %}
{% endblock %}""",

    "tournament.html": """{% extends "base.html" %}
{% block title %}{{ t['name'] }}{% endblock %}
{% block content %}
<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap">
  <div>
    <h1>{{ t['name'] }}</h1>
    <p class="sub">
      <span class="badge {{ t['status'] }}">{{ t['status']|capitalize }}</span>
      &nbsp;{{ table|length }} teams &middot; {{ match_count }} matches played
    </p>
  </div>
</div>

{% if t['status'] == 'completed' %}
<div class="card" style="border-color:#5a4a18;margin-bottom:16px">
  <span class="trophy">&#127942;</span> <strong>Champion: {{ t['winner_name'] }}</strong>
  <span class="muted">({{ t['winner_points'] }} pts)</span><br>
  <span class="muted">Top scoring team: {{ t['top_scorer_name'] }} ({{ t['top_scorer_goals'] }} goals)
  &middot; Finished {{ t['finished_at'] }}</span>
</div>
{% endif %}

<div class="grid cols4">
  <div class="card stat"><div class="label">Leader</div>
    <div class="value">{% if match_count %}{{ table[0]['name'] }}{% else %}-{% endif %}</div>
    <div class="small">{% if match_count %}{{ table[0]['pts'] }} pts{% endif %}</div></div>
  <div class="card stat"><div class="label">Top scoring team</div>
    <div class="value">{% if match_count %}{{ scorers[0]['name'] }}{% else %}-{% endif %}</div>
    <div class="small">{% if match_count %}{{ scorers[0]['gf'] }} goals{% endif %}</div></div>
  <div class="card stat"><div class="label">Best defence</div>
    <div class="value">{% if best_defence %}{{ best_defence['name'] }}{% else %}-{% endif %}</div>
    <div class="small">{% if best_defence %}{{ best_defence['ga'] }} conceded{% endif %}</div></div>
  <div class="card stat"><div class="label">Matches played</div>
    <div class="value">{{ match_count }}</div></div>
</div>

<h2>League table</h2>
<div class="card scroll" style="padding:6px 10px">
<table>
  <thead><tr>
    <th>#</th><th class="team">Team</th><th>P</th><th>W</th><th>D</th><th>L</th>
    <th>GF</th><th>GA</th><th>GD</th><th>Pts</th><th>Form</th>
  </tr></thead>
  <tbody>
  {% for r in table %}
    <tr class="{{ 'first' if r['pos'] == 1 and match_count else '' }}">
      <td class="pos">{{ r['pos'] }}</td>
      <td class="team"><strong>{{ r['name'] }}</strong></td>
      <td>{{ r['p'] }}</td><td>{{ r['w'] }}</td><td>{{ r['d'] }}</td><td>{{ r['l'] }}</td>
      <td>{{ r['gf'] }}</td><td>{{ r['ga'] }}</td>
      <td class="{{ 'pos-gd' if r['gd'] > 0 else ('neg-gd' if r['gd'] < 0 else '') }}">{{ '%+d'|format(r['gd']) if r['gd'] != 0 else 0 }}</td>
      <td class="pts">{{ r['pts'] }}</td>
      <td class="form">{% for f in r['form'] %}<span class="{{ f }}">{{ f }}</span>{% endfor %}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
</div>
<p class="muted" style="font-size:.8rem">Win = 3 pts, draw = 1 pt. Ties are broken by goal difference, then goals scored.</p>

{% if is_admin() and t['status'] == 'ongoing' %}
<h2>Add match result</h2>
<form method="post" action="{{ url_for('add_match', tid=t['id']) }}" class="card">
  <div class="row">
    <div><label for="home_id">Home team</label>
      <select id="home_id" name="home_id" required>
        <option value="" disabled selected>Select</option>
        {% for x in teams %}<option value="{{ x['id'] }}">{{ x['name'] }}</option>{% endfor %}
      </select></div>
    <div><label for="home_goals">Goals</label>
      <input id="home_goals" type="number" name="home_goals" min="0" max="99" value="0" required></div>
    <div><label for="away_goals">Goals</label>
      <input id="away_goals" type="number" name="away_goals" min="0" max="99" value="0" required></div>
    <div><label for="away_id">Away team</label>
      <select id="away_id" name="away_id" required>
        <option value="" disabled selected>Select</option>
        {% for x in teams %}<option value="{{ x['id'] }}">{{ x['name'] }}</option>{% endfor %}
      </select></div>
  </div>
  <div class="actions"><button type="submit">Save result</button></div>
</form>
{% endif %}

<h2>Fixtures</h2>
<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
    <span class="muted">
      {% if fixtures_total %}{{ fixtures_played }} of {{ fixtures_total }} fixtures played
      {% else %}No fixtures yet. Each pair of teams plays one game.{% endif %}
    </span>
    {% if is_admin() and t['status'] == 'ongoing' %}
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <form method="post" action="{{ url_for('generate_fixtures', tid=t['id']) }}"
            {% if fixtures_total %}onsubmit="return confirm('Regenerate fixtures? Unplayed fixtures will be reshuffled; played results are kept.')"{% endif %}>
        <button type="submit">{% if fixtures_total %}Regenerate{% else %}Generate fixtures{% endif %}</button></form>
      {% if fixtures_total %}
      <form method="post" action="{{ url_for('clear_fixtures', tid=t['id']) }}"
            onsubmit="return confirm('Remove all fixtures? Played results are kept.')">
        <button class="secondary" type="submit">Clear</button></form>
      {% endif %}
    </div>
    {% endif %}
  </div>
  {% for round_no, fx in rounds %}
  <div style="margin-top:16px">
    <div class="fx-round">Round {{ round_no }}</div>
    {% for f in fx %}
    <div class="fx {{ 'done' if f['match_id'] else '' }}">
      <span class="h">{{ f['home_name'] }}</span>
      {% if f['match_id'] %}
        <span class="score">{{ f['hg'] }} - {{ f['ag'] }}</span>
        <span>{{ f['away_name'] }}</span>
        <span class="badge completed" style="background:#12301f;color:#9be6b8">Played</span>
      {% elif is_admin() and t['status'] == 'ongoing' %}
        <form method="post" action="{{ url_for('fixture_result', fid=f['id']) }}" id="fx{{ f['id'] }}">
          <input type="number" name="home_goals" min="0" max="99" value="0" required aria-label="Home goals">
          <span class="vs">-</span>
          <input type="number" name="away_goals" min="0" max="99" value="0" required aria-label="Away goals">
        </form>
        <span>{{ f['away_name'] }}</span>
        <button class="small" type="submit" form="fx{{ f['id'] }}">Save</button>
      {% else %}
        <span class="vs">vs</span>
        <span>{{ f['away_name'] }}</span>
        <span class="muted" style="font-size:.8rem">Upcoming</span>
      {% endif %}
    </div>
    {% endfor %}
  </div>
  {% endfor %}
</div>

<div class="grid cols2">
  <div>
    <h2>Top scoring teams</h2>
    <div class="card">
      {% set maxgf = scorers[0]['gf'] if scorers and scorers[0]['gf'] > 0 else 1 %}
      {% for r in scorers[:8] %}
      <div style="margin-bottom:10px">
        <div style="display:flex;justify-content:space-between">
          <span>{{ loop.index }}. {{ r['name'] }}</span><strong>{{ r['gf'] }}</strong></div>
        <div class="bar"><div style="width:{{ (r['gf'] / maxgf * 100)|round|int }}%"></div></div>
      </div>
      {% endfor %}
    </div>
  </div>
  <div>
    <h2>Results</h2>
    <div class="card">
      {% if matches %}
        {% for m in matches %}
        <div class="match">
          <div style="flex:1">
            <span>{{ m['home_name'] }}</span>
            <span class="score">{{ m['home_goals'] }} - {{ m['away_goals'] }}</span>
            <span>{{ m['away_name'] }}</span>
            <div class="muted" style="font-size:.75rem">{{ m['played_at'] }}</div>
          </div>
          {% if is_admin() and t['status'] == 'ongoing' %}
          <form method="post" action="{{ url_for('delete_match', mid=m['id']) }}"
                onsubmit="return confirm('Delete this result?')">
            <button class="danger small" type="submit">Delete</button>
          </form>
          {% endif %}
        </div>
        {% endfor %}
      {% else %}<span class="muted">No matches played yet.</span>{% endif %}
    </div>
  </div>
</div>

{% if is_admin() %}
<div class="actions">
  {% if t['status'] == 'ongoing' %}
  <form method="post" action="{{ url_for('finish_tournament', tid=t['id']) }}"
        onsubmit="return confirm('Finish the tournament and save the champion and top scoring team?')">
    <button type="submit">&#127942; Finish tournament &amp; save winner</button></form>
  {% else %}
  <form method="post" action="{{ url_for('reopen_tournament', tid=t['id']) }}">
    <button class="secondary" type="submit">Reopen tournament</button></form>
  {% endif %}
  <form method="post" action="{{ url_for('delete_tournament', tid=t['id']) }}"
        onsubmit="return confirm('Delete this whole tournament and all its results?')">
    <button class="danger" type="submit">Delete tournament</button></form>
</div>
{% endif %}
{% endblock %}""",

    "hall.html": """{% extends "base.html" %}
{% block title %}Hall of Fame{% endblock %}
{% block content %}
<h1>&#127942; Hall of Fame</h1>
<p class="sub">League winners and top scoring teams from every finished tournament.</p>

<h2>League winners</h2>
<div class="card scroll" style="padding:6px 10px">
{% if champions %}
<table>
  <thead><tr><th class="team">Tournament</th><th class="team">Champion</th><th>Pts</th>
    <th class="team">Top scoring team</th><th>Goals</th><th class="team">Finished</th></tr></thead>
  <tbody>
  {% for c in champions %}
    <tr>
      <td class="team"><a href="{{ url_for('tournament', tid=c['id']) }}">{{ c['name'] }}</a></td>
      <td class="team"><span class="trophy">&#127942;</span> <strong>{{ c['winner_name'] }}</strong></td>
      <td>{{ c['winner_points'] }}</td>
      <td class="team">{{ c['top_scorer_name'] }}</td>
      <td>{{ c['top_scorer_goals'] }}</td>
      <td class="team muted">{{ c['finished_at'] }}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
{% else %}<p class="muted" style="padding:8px">No finished tournaments yet. Finish one from its page to record the winner.</p>{% endif %}
</div>

<h2>All-time team records</h2>
<div class="card scroll" style="padding:6px 10px">
{% if all_time %}
<table>
  <thead><tr><th>#</th><th class="team">Team</th><th>Titles</th><th>Top scorer awards</th>
    <th>P</th><th>W</th><th>D</th><th>L</th><th>GF</th><th>GA</th></tr></thead>
  <tbody>
  {% for s in all_time %}
    <tr>
      <td class="pos">{{ loop.index }}</td>
      <td class="team"><strong>{{ s['name'] }}</strong></td>
      <td>{% if s['titles'] %}<span class="trophy">&#127942;</span> {{ s['titles'] }}{% else %}0{% endif %}</td>
      <td>{{ s['scorer_awards'] }}</td>
      <td>{{ s['p'] }}</td><td>{{ s['w'] }}</td><td>{{ s['d'] }}</td><td>{{ s['l'] }}</td>
      <td>{{ s['gf'] }}</td><td>{{ s['ga'] }}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
{% else %}<p class="muted" style="padding:8px">No data yet.</p>{% endif %}
</div>
<p class="muted" style="font-size:.8rem">Teams are matched across tournaments by name (case-insensitive).</p>
{% endblock %}""",
}

app.jinja_env.loader = DictLoader(TEMPLATES)

# Make sure tables exist whether run with `python app.py` or a WSGI server.
init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
