"""
eFootball League Manager
------------------------
Flask + SQLite (no extra database setup needed).

Run:
    pip install flask
    python app.py
Open http://localhost:5000

Fun extras (streak flames, position arrows, awards, title race, Elo win
chances, confetti, head-to-head, record books) are all computed on the fly
from the existing tables, so there are NO schema changes and nothing to migrate.

Optional environment variables:
    ADMIN_PASSWORD  -> if set, only logged-in admins can add/delete results
    SECRET_KEY      -> session secret (set this if you use ADMIN_PASSWORD)
    EFOOTBALL_DB    -> path of the sqlite file (default: efootball.db next to app.py)
    PORT            -> port to run on (default 8080)
"""
import hashlib
import hmac
import json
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
    stats_json TEXT,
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
    # matches.stats_json is new - add it for DBs created before this column
    # existed (CREATE TABLE IF NOT EXISTS won't add a column to an existing
    # table, so this ALTER is the migration for upgraders).
    try:
        con.execute("ALTER TABLE matches ADD COLUMN stats_json TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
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


MATCH_STAT_FIELDS = [
    ("possession", "Possession", "%"),
    ("shots", "Shots", ""),
    ("shots_on_target", "Shots on Target", ""),
    ("fouls", "Fouls", ""),
    ("offsides", "Offsides", ""),
    ("corner_kicks", "Corner Kicks", ""),
    ("free_kicks", "Free Kicks", ""),
    ("passes", "Passes", ""),
    ("successful_passes", "Successful Passes", ""),
    ("crosses", "Crosses", ""),
    ("interceptions", "Interceptions", ""),
    ("tackles", "Tackles", ""),
    ("saves", "Saves", ""),
]
MATCH_STAT_KEYS = {k for k, _, _ in MATCH_STAT_FIELDS}


def sanitize_stats(raw_json):
    """Validate a client-submitted 'stats_json' blob (from the screenshot
    scanner): only known keys, only [home, away] pairs of small ints/floats.
    Returns a compact JSON string, or None if nothing usable survives -
    this is best-effort bonus data, never required for the match to save."""
    if not raw_json:
        return None
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    clean = {}
    for key, val in data.items():
        if key not in MATCH_STAT_KEYS:
            continue
        if not isinstance(val, (list, tuple)) or len(val) != 2:
            continue
        pair = []
        for v in val:
            try:
                n = float(v)
            except (TypeError, ValueError):
                pair = None
                break
            if not (0 <= n <= 100):
                pair = None
                break
            pair.append(n)
        if pair:
            clean[key] = pair
    return json.dumps(clean) if clean else None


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


def get_known_teams(db):
    """Every team that has ever played, matched case-insensitively, with how
    many tournaments they've been in and how many titles they've won -
    powers the 'pick existing teams' list when creating a tournament."""
    stats = {}
    for r in db.execute("SELECT name FROM teams"):
        key = r["name"].strip().lower()
        if key not in stats:
            stats[key] = {"name": r["name"], "tournaments": 0, "titles": 0}
        stats[key]["tournaments"] += 1
    for r in db.execute(
        "SELECT winner_name FROM tournaments WHERE winner_name IS NOT NULL"
    ):
        key = r["winner_name"].strip().lower()
        if key in stats:
            stats[key]["titles"] += 1
    return sorted(
        stats.values(), key=lambda s: (-s["tournaments"], s["name"].lower())
    )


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


def compute_table(db, tid, skip_last=False):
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
    if skip_last:  # used to work out "position before the latest result"
        matches = matches[:-1]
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
        seq = r["form"]
        r["wstreak"] = trailing(seq, lambda x: x == "W")
        r["lstreak"] = trailing(seq, lambda x: x == "L")
        unbeaten = trailing(seq, lambda x: x != "L")
        r["badge"], r["badge_tip"] = "", ""
        if r["wstreak"] >= 3:
            r["badge"], r["badge_tip"] = "🔥", f"{r['wstreak']} wins in a row"
        elif r["lstreak"] >= 3:
            r["badge"], r["badge_tip"] = "🥶", f"{r['lstreak']} defeats in a row"
        elif unbeaten >= 5:
            r["badge"], r["badge_tip"] = "🛡️", f"Unbeaten in {unbeaten}"
        r["form"] = seq[-5:]
    table = sorted(
        rows.values(),
        key=lambda r: (-r["pts"], -r["gd"], -r["gf"], r["name"].lower()),
    )
    for i, r in enumerate(table, 1):
        r["pos"] = i
    return table, len(matches)


# ----------------------------------------------------------------------------
# Fun stuff (computed on the fly from existing tables - no DB changes needed)
# ----------------------------------------------------------------------------
def trailing(seq, ok):
    """How many items at the END of seq satisfy ok()."""
    n = 0
    for x in reversed(seq):
        if not ok(x):
            break
        n += 1
    return n


def win_chance(r_home, r_away):
    """Elo expected score (0..1) for the first team."""
    return 1 / (1 + 10 ** ((r_away - r_home) / 400))


def compute_elo(db):
    """Replay every match ever played (all tournaments, teams matched by
    name) and return ({lowercase name: elo}, {lowercase name: nice name})."""
    rows = db.execute(
        """SELECT h.name AS hn, a.name AS an, m.home_goals AS hg, m.away_goals AS ag
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id
           ORDER BY m.id"""
    ).fetchall()
    elo, names = {}, {}
    for r in rows:
        hk, ak = r["hn"].lower(), r["an"].lower()
        names.setdefault(hk, r["hn"])
        names.setdefault(ak, r["an"])
        rh, ra = elo.get(hk, 1000.0), elo.get(ak, 1000.0)
        exp = win_chance(rh, ra)
        score = 1.0 if r["hg"] > r["ag"] else (0.5 if r["hg"] == r["ag"] else 0.0)
        k = 24 * (1 + 0.25 * min(abs(r["hg"] - r["ag"]), 4))  # big wins count more
        elo[hk] = rh + k * (score - exp)
        elo[ak] = ra - k * (score - exp)
    return elo, names


TEAM_EMOJIS = ["⚽", "🦁", "🐯", "🦅", "🐺", "🦈", "🐉", "🔥", "⭐", "🌟",
               "👑", "🏹", "🛡️", "🥇", "🎯", "🚀", "💎", "🦂", "🐍", "🐻",
               "🦍", "🐘", "🦏", "🦜", "🐊", "🦚", "🧨", "⚡", "🌪️", "🧊"]

TOURNAMENT_VIBES = [
    "Group of death", "Six-pointer showdown", "Winner takes bragging rights",
    "Anyone's trophy to lose", "A proper relegation scrap",
    "Form table says nothing", "Expect fireworks", "Classic grudge match energy",
    "Table could flip any week", "The underdogs fancy this one",
    "Statistically anyone's league", "High stakes, bigger egos",
    "Every point matters from here", "Set the popcorn out for this one",
    "Table doesn't lie, but it will change",
]


def team_emoji(name):
    """Deterministic fun 'crest' for a team name, same name = same emoji,
    case-insensitive, so it travels with a team across tournaments."""
    key = (name or "").strip().lower()
    if not key:
        return "⚽"
    h = int(hashlib.md5(key.encode("utf-8")).hexdigest(), 16)
    return TEAM_EMOJIS[h % len(TEAM_EMOJIS)]


def tournament_vibe(tid, team_count):
    """A deterministic bit of flavour text for a tournament, just for fun."""
    if not team_count:
        return ""
    h = int(hashlib.md5(f"{tid}:{team_count}".encode("utf-8")).hexdigest(), 16)
    return TOURNAMENT_VIBES[h % len(TOURNAMENT_VIBES)]


app.jinja_env.filters["emoji"] = team_emoji


def match_tag(hg, ag):
    diff, total = abs(hg - ag), hg + ag
    if total == 0:
        return "😴 Snoozefest"
    if diff >= 4:
        return "💥 Thrashing"
    if total >= 6:
        return "🎆 Goal fest"
    if hg == ag and total >= 4:
        return "🎭 Thriller draw"
    return ""


def build_awards(table, matches):
    """List of (icon, title, who, detail) fun awards for a tournament."""
    awards = []
    hot = max(table, key=lambda r: (r["wstreak"], r["gf"]))
    if hot["wstreak"] >= 2:
        awards.append(("🔥", "On fire", hot["name"], f"{hot['wstreak']} wins in a row"))
    cold = max(table, key=lambda r: (r["lstreak"], r["ga"]))
    if cold["lstreak"] >= 2:
        awards.append(("🥶", "Ice cold", cold["name"], f"{cold['lstreak']} defeats in a row"))
    drawer = max(table, key=lambda r: (r["d"], -r["p"]))
    if drawer["d"] >= 2:
        awards.append(("🤝", "Draw specialists", drawer["name"], f"{drawer['d']} draws"))
    played = [r for r in table if r["p"]]
    if played:
        ent = max(played, key=lambda r: ((r["gf"] + r["ga"]) / r["p"], r["p"]))
        awards.append(("🎢", "Entertainers", ent["name"],
                       f"{(ent['gf'] + ent['ga']) / ent['p']:.1f} goals per game"))
    if matches:
        big = max(matches, key=lambda m: abs(m["home_goals"] - m["away_goals"]))
        diff = abs(big["home_goals"] - big["away_goals"])
        if diff >= 2:
            awards.append(("💥", "Biggest thrashing",
                           f"{big['home_name']} {big['home_goals']}-{big['away_goals']} {big['away_name']}",
                           f"won by {diff} goals"))
        fest = max(matches, key=lambda m: m["home_goals"] + m["away_goals"])
        tot = fest["home_goals"] + fest["away_goals"]
        if tot >= 4:
            awards.append(("🎆", "Goal fest",
                           f"{fest['home_name']} {fest['home_goals']}-{fest['away_goals']} {fest['away_name']}",
                           f"{tot} goals in one game"))
    return awards


def build_title_race(table, fixture_rows, match_count):
    """Uses remaining fixtures to see who can still win the league.
    Marks rows with title_status = 'clinched' / 'out'."""
    if not fixture_rows or not match_count or len(table) < 2:
        return None
    rem = {r["id"]: 0 for r in table}
    for f in fixture_rows:
        if f["match_id"] is None:
            rem[f["home_id"]] += 1
            rem[f["away_id"]] += 1
    for r in table:
        r["maxpts"] = r["pts"] + 3 * rem[r["id"]]
        r["title_status"] = ""
    leader, others = table[0], table[1:]
    if leader["pts"] > max(o["maxpts"] for o in others):
        leader["title_status"] = "clinched"
        return {"clinched": leader["name"], "alive": 1}
    alive = 1
    for o in others:
        if o["maxpts"] < leader["pts"]:
            o["title_status"] = "out"
        else:
            alive += 1
    return {"clinched": None, "alive": alive}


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
    known_teams = get_known_teams(get_db())
    return render_template(
        "index.html", tournaments=tournaments, known_teams=known_teams
    )


@app.route("/tournament/new", methods=["POST"])
@admin_required
def create_tournament():
    name = " ".join(request.form.get("name", "").split())
    # teams can come from two places: picked from previous tournaments
    # (checkboxes) and/or freshly typed into the textarea - merge them,
    # existing picks first, deduplicated case-insensitively.
    existing_picks = [
        " ".join(n.split()) for n in request.form.getlist("existing_teams") if n.strip()
    ]
    typed_names = parse_team_names(request.form.get("teams", ""))
    seen, team_names = set(), []
    for n in existing_picks + typed_names:
        key = n.lower()
        if n and key not in seen:
            seen.add(key)
            team_names.append(n)
    if not name:
        flash("Tournament name is required.", "error")
        return redirect(url_for("index"))
    if len(team_names) < 2:
        flash("Add at least 2 different teams (pick existing ones and/or type new ones).", "error")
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
    # position arrows: compare with the table before the latest result
    prev_table, _n = compute_table(db, tid, skip_last=True)
    prev_pos = {r["id"]: r["pos"] for r in prev_table}
    for r in table:
        r["move"] = prev_pos[r["id"]] - r["pos"] if match_count >= 2 else 0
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
    elo, _names = compute_elo(db)
    key_of = {r["id"]: r["name"].lower() for r in table}
    rounds = {}
    for f in fixture_rows:
        f = dict(f)
        f["ph"] = None  # home win chance in %, only for upcoming fixtures
        if f["match_id"] is None:
            hk, ak = key_of[f["home_id"]], key_of[f["away_id"]]
            if hk in elo or ak in elo:
                f["ph"] = round(win_chance(elo.get(hk, 1000.0), elo.get(ak, 1000.0)) * 100)
        rounds.setdefault(f["round_no"], []).append(f)
    fixtures_total = len(fixture_rows)
    fixtures_played = sum(1 for f in fixture_rows if f["match_id"] is not None)
    title_race = build_title_race(table, fixture_rows, match_count)
    awards = build_awards(table, matches) if match_count else []
    def _with_extras(m):
        stats = None
        if m["stats_json"]:
            try:
                stats = json.loads(m["stats_json"])
            except ValueError:
                stats = None
        return dict(m, tag=match_tag(m["home_goals"], m["away_goals"]), stats=stats)

    matches = [_with_extras(m) for m in matches]
    vibe = tournament_vibe(tid, len(table))
    return render_template(
        "tournament.html", t=t, table=table, teams=teams_sorted, matches=matches,
        match_count=match_count, scorers=scorers, best_defence=best_defence,
        rounds=sorted(rounds.items()), fixtures_total=fixtures_total,
        fixtures_played=fixtures_played, title_race=title_race, awards=awards,
        vibe=vibe, stat_fields=MATCH_STAT_FIELDS,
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
    stats_json = sanitize_stats(request.form.get("stats_json"))
    cur = db.execute(
        """INSERT INTO matches (tournament_id, home_id, away_id, home_goals, away_goals, played_at, stats_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (tid, home_id, away_id, hg, ag, now_str(), stats_json),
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
            stats_json = sanitize_stats(request.form.get("stats_json"))
            cur = db.execute(
                """INSERT INTO matches (tournament_id, home_id, away_id, home_goals, away_goals, played_at, stats_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tid, f["home_id"], f["away_id"], hg, ag, now_str(), stats_json),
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


@app.route("/match/<int:mid>/edit", methods=["POST"])
@admin_required
def edit_match(mid):
    """Correct an already-saved result - the safety net for when the
    screenshot scanner (or a fat thumb) got the score wrong."""
    db = get_db()
    m = db.execute("SELECT * FROM matches WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    t = get_tournament(db, m["tournament_id"])
    if t["status"] != "ongoing":
        flash("Reopen the tournament before editing results.", "error")
        return redirect(url_for("tournament", tid=t["id"]))
    hg = parse_goals(request.form.get("home_goals"))
    ag = parse_goals(request.form.get("away_goals"))
    if hg is None or ag is None:
        flash("Goals must be whole numbers between 0 and 99.", "error")
        return redirect(url_for("tournament", tid=t["id"]))
    stats_json = sanitize_stats(request.form.get("stats_json"))
    if stats_json is None:
        stats_json = m["stats_json"]  # keep existing stats if none resubmitted
    db.execute(
        "UPDATE matches SET home_goals = ?, away_goals = ?, stats_json = ? WHERE id = ?",
        (hg, ag, stats_json, mid),
    )
    db.commit()
    flash("Result corrected. Table updated.", "ok")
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
    flash(f"🏆 Tournament finished. Champion: {winner['name']}", "ok")
    return redirect(url_for("tournament", tid=tid, party=1))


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
                          "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0,
                          "cur": 0, "best": 0}
        return stats[key]

    rows = db.execute(
        """SELECT h.name AS hn, a.name AS an, m.home_goals AS hg, m.away_goals AS ag,
                  t.name AS tn
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id
           JOIN tournaments t ON t.id = m.tournament_id
           ORDER BY m.id"""
    ).fetchall()
    biggest_win = highest = None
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
        # win streaks (across every tournament) and record games
        for side, won in ((h, r["hg"] > r["ag"]), (a, r["ag"] > r["hg"])):
            side["cur"] = side["cur"] + 1 if won else 0
            side["best"] = max(side["best"], side["cur"])
        diff, total = abs(r["hg"] - r["ag"]), r["hg"] + r["ag"]
        if biggest_win is None or diff > biggest_win[0]:
            biggest_win = (diff, r)
        if highest is None or total > highest[0]:
            highest = (total, r)
    for c in champions:
        if c["winner_name"]:
            entry(c["winner_name"])["titles"] += 1
        if c["top_scorer_name"]:
            entry(c["top_scorer_name"])["scorer_awards"] += 1

    all_time = sorted(
        stats.values(),
        key=lambda s: (-s["titles"], -s["scorer_awards"], -s["gf"], s["name"].lower()),
    )
    elo, _names = compute_elo(db)
    for st in all_time:
        st["elo"] = round(elo.get(st["name"].lower(), 1000))

    records = []
    if rows:
        d, rec = biggest_win
        if d > 0:
            records.append(("💥", "Biggest win ever",
                            f"{rec['hn']} {rec['hg']}-{rec['ag']} {rec['an']}", rec["tn"]))
        tot, rec = highest
        if tot > 0:
            records.append(("🎆", "Most goals in a game",
                            f"{rec['hn']} {rec['hg']}-{rec['ag']} {rec['an']}",
                            f"{tot} goals · {rec['tn']}"))
        streaker = max(stats.values(), key=lambda x: (x["best"], x["gf"]))
        if streaker["best"] >= 2:
            records.append(("🔥", "Longest win streak", streaker["name"],
                            f"{streaker['best']} wins in a row"))
        gunner = max(stats.values(), key=lambda x: (x["gf"], x["name"].lower()))
        if gunner["gf"] > 0:
            records.append(("🎯", "Most goals all-time", gunner["name"],
                            f"{gunner['gf']} goals"))
    return render_template("hall.html", champions=champions, all_time=all_time,
                           records=records)


@app.route("/head-to-head")
def head_to_head():
    db = get_db()
    names = {}
    for r in db.execute("SELECT DISTINCT name FROM teams"):
        names.setdefault(r["name"].lower(), r["name"])
    options = sorted(names.items(), key=lambda kv: kv[1].lower())
    ka = request.args.get("a", "").lower()
    kb = request.args.get("b", "").lower()
    res = None
    if ka and kb and ka != kb and ka in names and kb in names:
        res = {"an": names[ka], "bn": names[kb], "aw": 0, "bw": 0, "d": 0,
               "agf": 0, "bgf": 0, "meetings": []}
        rows = db.execute(
            """SELECT h.name AS hn, a.name AS an, m.home_goals AS hg, m.away_goals AS ag,
                      m.played_at, t.name AS tn
               FROM matches m
               JOIN teams h ON h.id = m.home_id
               JOIN teams a ON a.id = m.away_id
               JOIN tournaments t ON t.id = m.tournament_id
               ORDER BY m.id DESC"""
        ).fetchall()
        for r in rows:
            if {r["hn"].lower(), r["an"].lower()} != {ka, kb}:
                continue
            a_home = r["hn"].lower() == ka
            ag_, bg_ = (r["hg"], r["ag"]) if a_home else (r["ag"], r["hg"])
            res["agf"] += ag_
            res["bgf"] += bg_
            if ag_ > bg_:
                res["aw"] += 1
            elif ag_ < bg_:
                res["bw"] += 1
            else:
                res["d"] += 1
            res["meetings"].append(dict(r))
        total = len(res["meetings"])
        res["total"] = total
        if total:
            res["apct"] = round(res["aw"] * 100 / total)
            res["bpct"] = round(res["bw"] * 100 / total)
            res["dpct"] = 100 - res["apct"] - res["bpct"]
        elo, _n = compute_elo(db)
        res["ea"] = round(win_chance(elo.get(ka, 1000.0), elo.get(kb, 1000.0)) * 100)
    return render_template("h2h.html", options=options, a=ka, b=kb, res=res)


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
.up{color:var(--accent);font-size:.62rem;margin-left:3px}
.down{color:var(--red);font-size:.62rem;margin-left:3px}
.flame{display:inline-block;animation:flick .9s ease-in-out infinite alternate}
@keyframes flick{to{transform:scale(1.25) rotate(8deg)}}
.champ{cursor:pointer;background:linear-gradient(110deg,#172033 30%,#2a2410 45%,#3a3015 50%,#2a2410 55%,#172033 70%);background-size:250% 100%;animation:shine 4s linear infinite}
@keyframes shine{to{background-position:-150% 0}}
.race{border-color:#5a4a18;background:#241f10}
.odds{color:var(--muted);font-size:.72rem;margin:0 6px}
.tag{display:inline-block;font-size:.7rem;padding:1px 8px;border-radius:999px;background:#2a3858;color:var(--text);margin-left:6px;white-space:nowrap}
.award .value{font-size:1.02rem}
.row2{display:grid;grid-template-columns:1fr auto 1fr;gap:12px;align-items:end}
.vsbig{font-weight:800;color:var(--gold);padding-bottom:8px}
.h2h-bar{display:flex;height:36px;border-radius:8px;overflow:hidden;font-weight:800;color:#04210f;margin:12px 0}
.h2h-bar div{display:flex;align-items:center;justify-content:center;min-width:0}
.h2h-bar .a{background:var(--accent)}.h2h-bar .d{background:#9aa6bd}.h2h-bar .b{background:var(--blue)}
@media(max-width:640px){.row2{grid-template-columns:1fr}.vsbig{text-align:center;padding:0}}
@media(prefers-reduced-motion:reduce){.champ,.flame{animation:none}}
.scan-widget{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:10px 0}
.scan-btn{display:inline-flex;align-items:center;gap:6px;padding:7px 12px;border-radius:8px;background:#2a3858;color:var(--text);cursor:pointer;font-size:.85rem;border:1px dashed var(--blue)}
.scan-btn input{display:none}
.scan-status{font-size:.8rem;color:var(--muted)}
.scan-preview{background:#0e1626;border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-top:6px;font-size:.8rem}
.scan-preview .warn{color:var(--gold)}
.statrow{display:grid;grid-template-columns:44px 1fr 44px;gap:8px;align-items:center;margin:3px 0}
.statrow .bar2{height:6px;background:#1b2640;border-radius:4px;overflow:hidden;display:flex}
.statrow .bar2 .l{background:var(--accent)}.statrow .bar2 .r{background:var(--blue)}
.fx-scan{background:none;border:0;cursor:pointer;color:var(--muted);font-size:.9rem;padding:0 4px}
.fx-scan input{display:none}
.fx-scan-status{font-size:.65rem;color:var(--muted);display:block;max-width:90px;white-space:normal;line-height:1.2}
.stats-toggle{font-size:.72rem;color:var(--blue);cursor:pointer;background:none;border:0;padding:0;margin-left:8px}
.edit-row{display:flex;gap:6px;align-items:center}
.edit-row input[type=number]{width:52px;padding:4px 6px;text-align:center}
</style>
</head>
<body>
<header><div class="wrap nav">
  <a class="brand" href="{{ url_for('index') }}">&#9917; eFootball League</a>
  <nav>
    <a href="{{ url_for('index') }}">Tournaments</a>
    <a href="{{ url_for('hall_of_fame') }}">Hall of Fame</a>
    <a href="{{ url_for('head_to_head') }}">Head to head</a>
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
<script>
(function(){
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  window.launchConfetti = function(){
    if (reduce) return;
    var c = document.createElement('canvas');
    c.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:9999';
    document.body.appendChild(c);
    c.width = innerWidth; c.height = innerHeight;
    var ctx = c.getContext('2d');
    var colors = ['#f5c542','#2ecc71','#4c8dff','#e5534b','#ffffff'];
    var ps = [];
    for (var i = 0; i < 170; i++) ps.push({
      x: Math.random() * c.width, y: -20 - Math.random() * c.height * 0.5,
      w: 6 + Math.random() * 6, h: 8 + Math.random() * 8,
      vx: -2 + Math.random() * 4, vy: 2 + Math.random() * 4,
      r: Math.random() * 6, vr: -0.2 + Math.random() * 0.4, c: colors[i % colors.length]});
    var t0 = performance.now();
    (function frame(t){
      ctx.clearRect(0, 0, c.width, c.height);
      ps.forEach(function(p){
        p.x += p.vx; p.y += p.vy; p.vy += 0.04; p.r += p.vr;
        ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.r);
        ctx.fillStyle = p.c; ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h); ctx.restore();
      });
      if (t - t0 < 4500) requestAnimationFrame(frame); else c.remove();
    })(t0);
  };
  var flag = document.querySelector('[data-party]');
  if (flag) {
    var key = 'party-' + flag.getAttribute('data-party');
    var force = location.search.indexOf('party=1') !== -1;
    var seen = false;
    try { seen = sessionStorage.getItem(key); } catch (e) {}
    if (force || !seen) {
      try { sessionStorage.setItem(key, '1'); } catch (e) {}
      setTimeout(launchConfetti, 300);
    }
  }
})();
</script>
<script>
/* --------------------------------------------------------------------
   eFootball screenshot scanner.
   Runs OCR entirely in the browser (Tesseract.js, loaded on first use
   from a CDN - nothing to install server-side, no new Python deps).
   It only ever PRE-FILLS the normal, always-editable number inputs, so
   a misread is just a wrong number the admin can fix before saving (or
   afterwards, via the "Edit" control on a saved result).
-------------------------------------------------------------------- */
window.EFOOTBALL_SCAN = (function () {
  // Pinned to an exact version (not a floating "@5") so the CDN can't
  // silently serve a newer build with a different dist layout later.
  var CDN_URLS = [
    'https://cdn.jsdelivr.net/npm/tesseract.js@5.0.4/dist/tesseract.min.js',
    'https://unpkg.com/tesseract.js@5.0.4/dist/tesseract.min.js'
  ];
  var tesseractPromise = null;

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = src;
      s.onload = function () { resolve(); };
      s.onerror = function () { reject(new Error('script load failed: ' + src)); };
      document.head.appendChild(s);
    });
  }

  function ensureTesseract() {
    if (window.Tesseract) return Promise.resolve();
    if (tesseractPromise) return tesseractPromise;
    tesseractPromise = loadScript(CDN_URLS[0]).catch(function () {
      return loadScript(CDN_URLS[1]); // second CDN as a fallback
    }).catch(function () {
      tesseractPromise = null; // let a later attempt retry rather than stay stuck
      throw new Error('Could not load the OCR engine (are you offline, or is the CDN blocked?)');
    });
    return tesseractPromise;
  }

  // The eFootball result screen renders its score/stat numbers inside
  // solid colour boxes. Tesseract's DEFAULT layout analysis (psm 3)
  // treats those boxes as graphics and throws every number away - only
  // the text labels survive, which is exactly the "stuck at 0-0" bug.
  // Forcing "single uniform block of text" (psm 6) and upscaling the
  // image first fixes this; verified against a real eFootball screenshot.
  function upscale(file, factor) {
    return Promise.resolve().then(function () {
      if (!window.createImageBitmap) return file; // older browser: skip, use original
      return createImageBitmap(file).then(function (bitmap) {
        var canvas = document.createElement('canvas');
        canvas.width = Math.round(bitmap.width * factor);
        canvas.height = Math.round(bitmap.height * factor);
        canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
        return canvas;
      }).catch(function () { return file; });
    });
  }

  function runOCR(file) {
    var worker, image;
    return ensureTesseract()
      .then(function () { return upscale(file, 2); })
      .then(function (img) { image = img; return Tesseract.createWorker('eng'); })
      .then(function (w) {
        worker = w;
        return worker.setParameters({ tessedit_pageseg_mode: '6' });
      })
      .then(function () { return worker.recognize(image); })
      .then(function (result) {
        return worker.terminate().then(function () { return result; });
      })
      .catch(function (err) {
        if (worker) { try { worker.terminate(); } catch (e) {} }
        throw err;
      });
  }

  // [stats key, regex that matches the OCR label, display suffix]
  var STAT_LABELS = [
    ['possession', /possession/i],
    ['shots_on_target', /shots\s*on\s*target/i],
    ['shots', /^shots$/i],
    ['fouls', /fouls/i],
    ['offsides', /offside/i],
    ['corner_kicks', /corner/i],
    ['free_kicks', /free\s*kick/i],
    ['successful_passes', /successful\s*pass/i],
    ['passes', /^passes$/i],
    ['crosses', /crosses/i],
    ['interceptions', /intercept/i],
    ['tackles', /tackles/i],
    ['saves', /saves/i]
  ];

  function parseText(text) {
    var lines = text.split('\\n').map(function (l) { return l.replace(/\s+/g, ' ').trim(); }).filter(Boolean);
    var stats = {};
    var statLineIdx = -1;
    lines.forEach(function (line, i) {
      // Not anchored to the start/end of the line on purpose: psm 6 often
      // leaves stray OCR noise glyphs (from background art bleeding into
      // the scan) before/after the real "NUM Label NUM" content, e.g.
      // "Pe 1 Offsides 0 Deve" - the useful part just needs to be FOUND
      // in the line, not be the whole line.
      var m = line.match(/(\d{1,3})\s*%?\s+([A-Za-z][A-Za-z ]{2,}?)\s+(\d{1,3})\s*%?/);
      if (!m) return;
      var label = m[2].trim().toLowerCase();
      for (var k = 0; k < STAT_LABELS.length; k++) {
        if (STAT_LABELS[k][1].test(label) && !stats[STAT_LABELS[k][0]]) {
          stats[STAT_LABELS[k][0]] = [parseInt(m[1], 10), parseInt(m[3], 10)];
          if (statLineIdx === -1) statLineIdx = i;
          break;
        }
      }
    });
    // The scoreline sits above the stats block and has a team name
    // (some letters) plus two short numbers on the same OCR line.
    var headerEnd = statLineIdx === -1 ? lines.length : statLineIdx;
    var score = null;
    for (var i = 0; i < headerEnd; i++) {
      if (!/[A-Za-z]{3,}/.test(lines[i])) continue;
      // No \b here on purpose: the center "VS" icon on the scoreboard
      // often gets misread as a stray letter glued to a digit (e.g. the
      // "1" in "6 a1" has no word boundary before it), which would make
      // a boundary-anchored match miss it entirely.
      var nums = lines[i].match(/\d{1,2}/g);
      if (nums && nums.length >= 2) {
        score = [parseInt(nums[0], 10), parseInt(nums[nums.length - 1], 10)];
        break;
      }
    }
    return { score: score, stats: stats };
  }

  function escapeHtml(s) {
    var d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
  }

  function renderPreview(container, stats, rawText, ok, thumbDataUrl) {
    if (!container) return;
    var hasAny = Object.keys(stats).length > 0;
    var html = '<div class="scan-preview">';
    if (thumbDataUrl) {
      html += '<img src="' + thumbDataUrl + '" alt="Uploaded screenshot preview" ' +
        'style="max-width:160px;max-height:90px;border-radius:6px;display:block;margin-bottom:8px">';
    }
    if (hasAny) {
      html += '<strong style="font-size:.8rem">Also picked up from the screenshot:</strong><br>' +
        Object.keys(stats).map(function (k) {
          return '<span class="muted" style="font-size:.75rem">' + k.replace(/_/g, ' ') + ': ' +
            stats[k][0] + ' - ' + stats[k][1] + '</span>';
        }).join(' &middot; ') +
        '<div class="warn" style="margin-top:6px;font-size:.75rem">Double-check the score fields above - OCR can misread digits.</div>';
    } else if (!ok) {
      html += '<span class="muted" style="font-size:.78rem">No score or stats recognized from that image.</span>';
    }
    if (rawText) {
      html += '<details style="margin-top:8px"><summary style="font-size:.72rem;cursor:pointer;color:var(--muted)">' +
        'Show recognized text (for troubleshooting)</summary>' +
        '<pre style="white-space:pre-wrap;font-size:.7rem;margin:6px 0 0;color:var(--muted)">' +
        escapeHtml(rawText) + '</pre></details>';
    }
    html += '</div>';
    container.innerHTML = html;
  }

  function setStatus(widget, text) {
    if (!widget) return;
    var status = widget.querySelector('.scan-status');
    if (!status) {
      status = document.createElement('span');
      status.className = 'scan-status';
      widget.appendChild(status);
    }
    status.textContent = text;
  }

  function fmtSize(bytes) {
    return bytes > 1024 * 1024
      ? (bytes / (1024 * 1024)).toFixed(1) + ' MB'
      : Math.round(bytes / 1024) + ' KB';
  }

  function setCompactStatus(label, text) {
    if (!label) return;
    var span = label.parentNode && label.parentNode.querySelector('.fx-scan-status');
    if (!span) {
      span = document.createElement('span');
      span.className = 'fx-scan-status muted';
      label.insertAdjacentElement('afterend', span);
    }
    span.textContent = text;
  }

  function handle(inputEl) {
    var file = inputEl.files && inputEl.files[0];
    var form = inputEl.closest('form');
    var widget = inputEl.closest('.scan-widget');
    var compact = inputEl.closest('.fx-scan'); // tight inline fixture row
    var label = compact || (widget ? widget.querySelector('.scan-btn') : null);
    var originalLabelHTML = label ? label.innerHTML : null;

    // --- Step 1: confirm a file was actually picked, before anything else.
    // This is deliberately separate from the OCR outcome below, so it's
    // obvious whether the problem is "no file reached the browser" (e.g.
    // the file picker was cancelled, or this onchange never fired) versus
    // "the file arrived but OCR failed on it".
    if (!file) {
      if (widget) setStatus(widget, '⚠️ No image was selected.');
      else setCompactStatus(label, 'No image selected');
      return;
    }
    if (!form) {
      if (widget) setStatus(widget, '⚠️ Internal error: could not find the form for this upload.');
      return;
    }
    if (file.type && file.type.indexOf('image/') !== 0) {
      if (widget) setStatus(widget, '⚠️ "' + file.name + '" is not an image file (' + (file.type || 'unknown type') + ').');
      else setCompactStatus(label, 'Not an image file');
      return;
    }

    var uploadedMsg = '📎 Image uploaded: ' + file.name + ' (' + fmtSize(file.size) + ')';
    var area = null;
    var thumbDataUrl = null;
    if (widget) {
      setStatus(widget, uploadedMsg);
      area = form.querySelector('.scan-result-area');
      if (!area) {
        area = document.createElement('div');
        area.className = 'scan-result-area';
        widget.insertAdjacentElement('afterend', area);
      }
      // Immediate thumbnail, so you can visually confirm it's the right
      // screenshot even before OCR has run on it. Re-shown after OCR
      // finishes too (renderPreview re-includes it) so it doesn't vanish.
      area.innerHTML = '<div class="scan-preview"><span class="muted" style="font-size:.78rem">Loading preview…</span></div>';
    } else {
      setCompactStatus(label, uploadedMsg);
    }

    var thumbReady = new Promise(function (resolve) {
      var reader = new FileReader();
      reader.onload = function () {
        thumbDataUrl = reader.result;
        if (area) {
          area.innerHTML = '<div class="scan-preview"><img src="' + thumbDataUrl +
            '" alt="Uploaded screenshot preview" style="max-width:160px;max-height:90px;border-radius:6px;display:block"></div>';
        }
        resolve();
      };
      reader.onerror = function () { resolve(); }; // non-fatal: just skip the thumbnail
      reader.readAsDataURL(file);
    });

    // --- Step 2: hand off to OCR (once the thumbnail's started loading).
    if (widget) setStatus(widget, uploadedMsg + ' — loading OCR engine…');
    else if (label) label.innerHTML = '&#8987;';

    thumbReady.then(function () { return runOCR(file); })
      .then(function (result) {
        var rawText = (result && result.data && result.data.text) || '';
        var parsed = parseText(rawText);
        var hg = form.querySelector('[name=home_goals]');
        var ag = form.querySelector('[name=away_goals]');
        var ok = false;
        if (parsed.score && hg && ag) {
          hg.value = parsed.score[0];
          ag.value = parsed.score[1];
          ok = true;
        }
        var hidden = form.querySelector('input[name=stats_json]');
        if (!hidden) {
          hidden = document.createElement('input');
          hidden.type = 'hidden';
          hidden.name = 'stats_json';
          form.appendChild(hidden);
        }
        if (Object.keys(parsed.stats).length) hidden.value = JSON.stringify(parsed.stats);

        if (widget) {
          setStatus(widget, uploadedMsg + ' — ' + (ok ? '✅ score auto-filled, please double-check it!' : '⚠️ could not read a score - enter it manually.'));
          renderPreview(area, parsed.stats, rawText, ok, thumbDataUrl);
        } else if (label) {
          label.innerHTML = ok ? '&#9989;' : '&#9888;&#65039;';
          setCompactStatus(label, ok ? 'Score read OK' : 'Could not read score');
          setTimeout(function () { label.innerHTML = originalLabelHTML; }, 4000);
        }
      })
      .catch(function (err) {
        var msg = err && err.message ? err.message : 'unknown error';
        if (widget) {
          setStatus(widget, uploadedMsg + ' — ⚠️ scan failed (' + msg + '). Enter the score manually.');
          if (area) {
            area.innerHTML = '<div class="scan-preview">' +
              (thumbDataUrl ? '<img src="' + thumbDataUrl + '" alt="Uploaded screenshot preview" style="max-width:160px;max-height:90px;border-radius:6px;display:block;margin-bottom:8px">' : '') +
              '<span class="warn" style="font-size:.78rem">OCR step failed: ' + escapeHtml(msg) + '</span></div>';
          }
        } else if (label) {
          label.innerHTML = '&#9888;&#65039;';
          setCompactStatus(label, 'Scan failed: ' + msg);
          setTimeout(function () { label.innerHTML = originalLabelHTML; }, 4000);
        }
        console.error('EFOOTBALL_SCAN failed:', err);
      });
  }

  return { handle: handle };
})();
</script>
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
<form method="post" action="{{ url_for('create_tournament') }}" class="card" id="new-tourney">
  <label for="name">Tournament name</label>
  <input id="name" name="name" placeholder="e.g. Season 1 - Champions League" required maxlength="80">

  {% if known_teams %}
  <div style="height:16px"></div>
  <label>Pick teams from previous tournaments ({{ known_teams|length }} known)</label>
  <input type="text" id="team-filter" placeholder="&#128269; Filter teams..." style="margin-bottom:8px">
  <div class="card" style="max-height:230px;overflow-y:auto;padding:10px 12px;background:#0e1626">
    <div id="pick-list">
      {% for kt in known_teams %}
      <label class="pick-row" data-name="{{ kt['name']|lower }}"
             style="display:flex;align-items:center;gap:8px;padding:5px 0;margin:0;cursor:pointer">
        <input type="checkbox" name="existing_teams" value="{{ kt['name'] }}" style="width:auto">
        <span>{{ kt['name']|emoji }} {{ kt['name'] }}</span>
        {% if kt['titles'] %}<span class="trophy" title="{{ kt['titles'] }} title(s)">&#127942;{{ kt['titles'] }}</span>{% endif %}
        <span class="muted" style="font-size:.75rem;margin-left:auto">{{ kt['tournaments'] }} tournament{{ '' if kt['tournaments'] == 1 else 's' }}</span>
      </label>
      {% endfor %}
    </div>
  </div>
  <div style="display:flex;gap:14px;align-items:center;margin-top:2px">
    <span class="muted" style="font-size:.8rem"><span id="pick-count">0</span> selected</span>
    <a href="#" id="pick-clear" style="font-size:.8rem">Clear picks</a>
  </div>
  {% endif %}

  <div style="height:16px"></div>
  <div style="display:flex;justify-content:space-between;align-items:flex-end;gap:10px">
    <label for="teams" style="margin-bottom:0">New teams (one per line, or comma separated)</label>
    <a href="#" id="surprise-me" style="font-size:.8rem;white-space:nowrap">&#127922; Surprise me</a>
  </div>
  <div style="height:4px"></div>
  <textarea id="teams" name="teams" placeholder="Real Madrid&#10;Barcelona&#10;Liverpool&#10;Bayern"></textarea>
  <div class="actions"><button type="submit">Create tournament</button></div>
</form>
<script>
(function(){
  var form = document.getElementById('new-tourney');
  if (!form) return;
  var filter = document.getElementById('team-filter');
  var countEl = document.getElementById('pick-count');
  var clearLink = document.getElementById('pick-clear');
  var boxes = form.querySelectorAll('input[name="existing_teams"]');

  function updateCount(){
    if (!countEl) return;
    var n = 0;
    boxes.forEach(function(b){ if (b.checked) n++; });
    countEl.textContent = n;
  }
  boxes.forEach(function(b){ b.addEventListener('change', updateCount); });
  updateCount();

  if (filter) {
    filter.addEventListener('input', function(){
      var q = filter.value.trim().toLowerCase();
      document.querySelectorAll('.pick-row').forEach(function(row){
        row.style.display = row.getAttribute('data-name').indexOf(q) !== -1 ? 'flex' : 'none';
      });
    });
  }
  if (clearLink) {
    clearLink.addEventListener('click', function(e){
      e.preventDefault();
      boxes.forEach(function(b){ b.checked = false; });
      updateCount();
    });
  }

  // "Surprise me": a squad of fun fictional club names, dropped straight
  // into the new-teams box so nobody has to stare at a blank textarea.
  var SQUADS = [
    "Thunder United,Crimson Hawks,Iron Wolves,Sunset FC,Midnight Rovers,Phantom City,Golden Tigers,Blue Meteors",
    "Shadow Strikers,Royal Falcons,Volcano FC,Silver Sharks,Night Owls United,Red Comets,Atlas Lions,Storm Riders",
    "Copper Dragons,Frost Giants FC,Desert Scorpions,Emerald Kings,Neon Panthers,Steel Ravens,Solar Eagles,Lunar Wolves",
    "Granite City,Velvet Jaguars,Obsidian United,Coral Reef FC,Arctic Foxes,Crimson Phoenix,Iron Bulls,Pacific Storm"
  ];
  var surprise = document.getElementById('surprise-me');
  var teamsBox = document.getElementById('teams');
  if (surprise && teamsBox) {
    surprise.addEventListener('click', function(e){
      e.preventDefault();
      var squad = SQUADS[Math.floor(Math.random() * SQUADS.length)];
      teamsBox.value = squad.split(',').join('\\n');
    });
  }
})();
</script>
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
    {% if vibe %}<p class="muted" style="margin:2px 0 0;font-size:.85rem">&#127881; {{ vibe }}</p>{% endif %}
  </div>
</div>

{% if t['status'] == 'completed' %}
<div class="card champ" data-party="{{ t['id'] }}" onclick="launchConfetti()" title="Click for confetti!" style="border-color:#5a4a18;margin-bottom:16px">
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

{% if awards %}
<h2>&#127941; Fun awards</h2>
<div class="grid cols4">
  {% for icon, title, who, sub in awards %}
  <div class="card stat award"><div class="label">{{ icon }} {{ title }}</div>
    <div class="value">{{ who }}</div><div class="small">{{ sub }}</div></div>
  {% endfor %}
</div>
{% endif %}

<h2>League table</h2>
{% if title_race and t['status'] == 'ongoing' %}
<div class="card race" style="margin-bottom:12px">
  {% if title_race['clinched'] %}&#128081; <strong>{{ title_race['clinched'] }}</strong> have clinched the title. Nobody can catch them!
  {% else %}&#127937; Title race: <strong>{{ title_race['alive'] }}</strong> teams can still win the league.{% endif %}
</div>
{% endif %}
<div class="card scroll" style="padding:6px 10px">
<table>
  <thead><tr>
    <th>#</th><th class="team">Team</th><th>P</th><th>W</th><th>D</th><th>L</th>
    <th>GF</th><th>GA</th><th>GD</th><th>Pts</th><th>Form</th>
  </tr></thead>
  <tbody>
  {% for r in table %}
    <tr class="{{ 'first' if r['pos'] == 1 and match_count else '' }}">
      <td class="pos">{{ r['pos'] }}{% if r['move'] > 0 %}<span class="up" title="Up since last result">&#9650;{{ r['move'] }}</span>{% elif r['move'] < 0 %}<span class="down" title="Down since last result">&#9660;{{ -r['move'] }}</span>{% endif %}</td>
      <td class="team">{{ r['name']|emoji }} <strong>{{ r['name'] }}</strong>
        {% if r['badge'] %}<span class="{{ 'flame' if r['badge'] == '🔥' else '' }}" title="{{ r['badge_tip'] }}">{{ r['badge'] }}</span>{% endif %}
        {% if r['title_status'] == 'clinched' %}<span title="Champions!">&#128081;</span>{% elif r['title_status'] == 'out' %}<span class="muted" title="Can no longer catch the leader">&#10006;</span>{% endif %}</td>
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
<p class="muted" style="font-size:.8rem">Win = 3 pts, draw = 1 pt. Ties are broken by goal difference, then goals scored.
  &#128293; 3+ wins in a row &middot; &#129398; 3+ defeats in a row &middot; &#128737;&#65039; unbeaten in 5 &middot; &#9650;&#9660; movement since the last result.</p>

{% if is_admin() and t['status'] == 'ongoing' %}
<h2>Add match result</h2>
<form method="post" action="{{ url_for('add_match', tid=t['id']) }}" class="card">
  <div class="scan-widget">
    <label class="scan-btn">&#128247; Scan match screenshot
      <input type="file" accept="image/*" onchange="EFOOTBALL_SCAN.handle(this)">
    </label>
    <span class="muted" style="font-size:.78rem">Upload an eFootball result screen to auto-fill the score (and stats, if readable) below &mdash; always double-check the numbers before saving.</span>
  </div>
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
  {% if fixtures_total and fixtures_played < fixtures_total %}
  <div class="muted" style="font-size:.75rem;margin-top:8px">&#128302; The % next to upcoming fixtures is each team's Elo win chance, based on all past results.</div>
  {% endif %}
  {% for round_no, fx in rounds %}
  <div style="margin-top:16px">
    <div class="fx-round">Round {{ round_no }}</div>
    {% for f in fx %}
    <div class="fx {{ 'done' if f['match_id'] else '' }}">
      <span class="h">{% if f['ph'] is not none %}<span class="odds" title="Elo win chance">{{ f['ph'] }}%</span>{% endif %}{{ f['home_name'] }} {{ f['home_name']|emoji }}</span>
      {% if f['match_id'] %}
        <span class="score">{{ f['hg'] }} - {{ f['ag'] }}</span>
        <span>{{ f['away_name']|emoji }} {{ f['away_name'] }}{% if f['ph'] is not none %}<span class="odds" title="Elo win chance">{{ 100 - f['ph'] }}%</span>{% endif %}</span>
        <span class="badge completed" style="background:#12301f;color:#9be6b8">Played</span>
      {% elif is_admin() and t['status'] == 'ongoing' %}
        <form method="post" action="{{ url_for('fixture_result', fid=f['id']) }}" id="fx{{ f['id'] }}">
          <input type="number" name="home_goals" min="0" max="99" value="0" required aria-label="Home goals">
          <span class="vs">-</span>
          <input type="number" name="away_goals" min="0" max="99" value="0" required aria-label="Away goals">
          <label class="fx-scan" title="Scan screenshot to auto-fill this score">&#128247;
            <input type="file" accept="image/*" onchange="EFOOTBALL_SCAN.handle(this)">
          </label>
        </form>
        <span>{{ f['away_name']|emoji }} {{ f['away_name'] }}{% if f['ph'] is not none %}<span class="odds" title="Elo win chance">{{ 100 - f['ph'] }}%</span>{% endif %}</span>
        <button class="small" type="submit" form="fx{{ f['id'] }}">Save</button>
      {% else %}
        <span class="vs">vs</span>
        <span>{{ f['away_name']|emoji }} {{ f['away_name'] }}{% if f['ph'] is not none %}<span class="odds" title="Elo win chance">{{ 100 - f['ph'] }}%</span>{% endif %}</span>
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
          <span>{{ loop.index }}. {{ r['name']|emoji }} {{ r['name'] }}</span><strong>{{ r['gf'] }}</strong></div>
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
            <span>{{ m['home_name']|emoji }} {{ m['home_name'] }}</span>
            <span class="score">{{ m['home_goals'] }} - {{ m['away_goals'] }}</span>
            <span>{{ m['away_name']|emoji }} {{ m['away_name'] }}</span>
            {% if m['tag'] %}<span class="tag">{{ m['tag'] }}</span>{% endif %}
            <div class="muted" style="font-size:.75rem">
              {{ m['played_at'] }}
              {% if m['stats'] %}
              <details style="display:inline">
                <summary class="stats-toggle" style="display:inline-block">&#128202; Stats</summary>
                <div class="scan-preview">
                  {% for key, label, suffix in stat_fields %}
                    {% if m['stats'][key] %}
                    {% set home_v, away_v = m['stats'][key] %}
                    {% set tot = (home_v + away_v) if (home_v + away_v) else 1 %}
                    <div class="statrow">
                      <span class="right">{{ home_v|round|int }}{{ suffix }}</span>
                      <span class="bar2">
                        <span class="l" style="width:{{ (home_v / tot * 100)|round|int }}%"></span>
                        <span class="r" style="width:{{ (away_v / tot * 100)|round|int }}%"></span>
                      </span>
                      <span>{{ away_v|round|int }}{{ suffix }}</span>
                    </div>
                    <div class="muted" style="font-size:.65rem;text-align:center;margin-top:-4px">{{ label }}</div>
                    {% endif %}
                  {% endfor %}
                </div>
              </details>
              {% endif %}
            </div>
          </div>
          {% if is_admin() and t['status'] == 'ongoing' %}
          <div style="display:flex;gap:6px;flex-shrink:0;align-items:flex-start">
            <details>
              <summary class="small" style="display:inline-block;padding:4px 10px;border-radius:8px;background:#2a3858;cursor:pointer;font-size:.8rem">Edit</summary>
              <form method="post" action="{{ url_for('edit_match', mid=m['id']) }}" class="edit-row" style="margin-top:8px">
                <input type="number" name="home_goals" min="0" max="99" value="{{ m['home_goals'] }}" required aria-label="Home goals">
                <span class="vs">-</span>
                <input type="number" name="away_goals" min="0" max="99" value="{{ m['away_goals'] }}" required aria-label="Away goals">
                <button class="small" type="submit">Save</button>
              </form>
            </details>
            <form method="post" action="{{ url_for('delete_match', mid=m['id']) }}"
                  onsubmit="return confirm('Delete this result?')">
              <button class="danger small" type="submit">Delete</button>
            </form>
          </div>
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

{% if records %}
<h2>&#128220; Record books</h2>
<div class="grid cols4">
  {% for icon, title, who, sub in records %}
  <div class="card stat award"><div class="label">{{ icon }} {{ title }}</div>
    <div class="value">{{ who }}</div><div class="small">{{ sub }}</div></div>
  {% endfor %}
</div>
{% endif %}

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
      <td class="team"><span class="trophy">&#127942;</span> {{ c['winner_name']|emoji }} <strong>{{ c['winner_name'] }}</strong></td>
      <td>{{ c['winner_points'] }}</td>
      <td class="team">{{ c['top_scorer_name']|emoji }} {{ c['top_scorer_name'] }}</td>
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
    <th>P</th><th>W</th><th>D</th><th>L</th><th>GF</th><th>GA</th><th title="Elo power rating, everyone starts at 1000">&#9889; Elo</th></tr></thead>
  <tbody>
  {% for s in all_time %}
    <tr>
      <td class="pos">{{ loop.index }}</td>
      <td class="team">{{ s['name']|emoji }} <strong>{{ s['name'] }}</strong></td>
      <td>{% if s['titles'] %}<span class="trophy">&#127942;</span> {{ s['titles'] }}{% else %}0{% endif %}</td>
      <td>{{ s['scorer_awards'] }}</td>
      <td>{{ s['p'] }}</td><td>{{ s['w'] }}</td><td>{{ s['d'] }}</td><td>{{ s['l'] }}</td>
      <td>{{ s['gf'] }}</td><td>{{ s['ga'] }}</td><td><strong>{{ s['elo'] }}</strong></td>
    </tr>
  {% endfor %}
  </tbody>
</table>
{% else %}<p class="muted" style="padding:8px">No data yet.</p>{% endif %}
</div>
<p class="muted" style="font-size:.8rem">Teams are matched across tournaments by name (case-insensitive).
  &#9889; Elo is a power rating built from every result ever played: beat strong teams and it climbs, big wins move it more.</p>
{% endblock %}""",

    "h2h.html": """{% extends "base.html" %}
{% block title %}Head to head{% endblock %}
{% block content %}
<h1>&#9876;&#65039; Head to head</h1>
<p class="sub">Pick any two teams to see their all-time rivalry across every tournament.</p>
<form method="get" class="card">
  <div class="row2">
    <div><label for="a">Team A</label>
      <select id="a" name="a" required>
        <option value="" disabled {{ 'selected' if not a }}>Select</option>
        {% for k, n in options %}<option value="{{ k }}" {{ 'selected' if k == a }}>{{ n|emoji }} {{ n }}</option>{% endfor %}
      </select></div>
    <div class="vsbig">VS</div>
    <div><label for="b">Team B</label>
      <select id="b" name="b" required>
        <option value="" disabled {{ 'selected' if not b }}>Select</option>
        {% for k, n in options %}<option value="{{ k }}" {{ 'selected' if k == b }}>{{ n|emoji }} {{ n }}</option>{% endfor %}
      </select></div>
  </div>
  <div class="actions"><button type="submit">Settle it &#9876;&#65039;</button></div>
</form>

{% if res %}
<div class="card" style="margin-top:16px">
  <div style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap">
    <strong>{{ res['an']|emoji }} {{ res['an'] }}</strong><span class="muted">{{ res['total'] }} meeting{{ '' if res['total'] == 1 else 's' }}</span><strong>{{ res['bn'] }} {{ res['bn']|emoji }}</strong>
  </div>
  {% if res['total'] %}
  <div class="h2h-bar">
    <div class="a" style="width:{{ res['apct'] }}%">{{ res['aw'] if res['aw'] else '' }}</div>
    <div class="d" style="width:{{ res['dpct'] }}%">{{ res['d'] if res['d'] else '' }}</div>
    <div class="b" style="width:{{ res['bpct'] }}%">{{ res['bw'] if res['bw'] else '' }}</div>
  </div>
  <div style="display:flex;justify-content:space-between" class="muted">
    <span>{{ res['agf'] }} goals</span><span>draws in grey</span><span>{{ res['bgf'] }} goals</span>
  </div>
  {% else %}
  <p class="muted">These two have never met. Time to schedule a derby!</p>
  {% endif %}
  <p style="margin-bottom:0">&#128302; Elo says: <strong>{{ res['an'] }} {{ res['ea'] }}%</strong> vs <strong>{{ res['bn'] }} {{ 100 - res['ea'] }}%</strong></p>
</div>

{% if res['meetings'] %}
<h2>Past meetings</h2>
<div class="card">
  {% for m in res['meetings'] %}
  <div class="match"><div style="flex:1">
    <span>{{ m['hn'] }}</span><span class="score">{{ m['hg'] }} - {{ m['ag'] }}</span><span>{{ m['an'] }}</span>
    <span class="tag">{{ m['tn'] }}</span>
    <div class="muted" style="font-size:.75rem">{{ m['played_at'] }}</div></div></div>
  {% endfor %}
</div>
{% endif %}
{% elif a and b %}
<p class="muted" style="margin-top:14px">Pick two different teams.</p>
{% endif %}
{% endblock %}""",
}

app.jinja_env.loader = DictLoader(TEMPLATES)

# Make sure tables exist whether run with `python app.py` or a WSGI server.
init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=False)
