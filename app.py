"""Flask and SQLite application for managing private eFootball leagues."""
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from functools import wraps
from time import time
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

import click

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("EFOOTBALL_DB", os.path.join(BASE_DIR, "efootball.db"))

app = Flask(__name__)
secure_cookies = os.environ.get("EFOOTBALL_SECURE_COOKIES") == "1"
secret_key = os.environ.get("SECRET_KEY")
if secure_cookies and (not secret_key or len(secret_key) < 32):
    raise RuntimeError("Set a random SECRET_KEY of at least 32 characters for HTTPS deployment.")
app.config.update(
    SECRET_KEY=secret_key or secrets.token_hex(32),
    SESSION_COOKIE_NAME="efootball_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=secure_cookies,
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=128 * 1024,
    PYTHONANYWHERE=os.environ.get("EFOOTBALL_PYTHONANYWHERE") == "1",
)
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(32))

google_client_id = os.environ.get("GOOGLE_CLIENT_ID")
google_client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
google_redirect_uri = os.environ.get("GOOGLE_REDIRECT_URI")
google_client = None
google_errors = ()
if any((google_client_id, google_client_secret, google_redirect_uri)):
    if not all((google_client_id, google_client_secret, google_redirect_uri)):
        raise RuntimeError("Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REDIRECT_URI together.")
    redirect_uri = urlsplit(google_redirect_uri)
    https = redirect_uri.scheme == "https"
    local_http = redirect_uri.scheme == "http" and redirect_uri.hostname in {"localhost", "127.0.0.1"}
    if not (
        (https or (local_http and not secure_cookies))
        and redirect_uri.hostname
        and redirect_uri.path == "/auth/google/callback"
        and not (redirect_uri.username or redirect_uri.password or redirect_uri.query or redirect_uri.fragment)
    ):
        raise RuntimeError("Use the app's full /auth/google/callback URL, with HTTPS outside local development.")

    from authlib.common.errors import AuthlibBaseError
    from authlib.integrations.flask_client import OAuth
    from joserfc.errors import JoseError
    from requests import RequestException

    google_errors = (AuthlibBaseError, JoseError, RequestException)
    google_client = OAuth(app).register(
        "google",
        client_id=google_client_id,
        client_secret=google_client_secret,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256", "default_timeout": 10},
    )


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
CREATE INDEX IF NOT EXISTS matches_by_league ON matches(tournament_id);

CREATE TABLE IF NOT EXISTS fixtures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    round_no INTEGER NOT NULL,
    home_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    away_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    match_id INTEGER REFERENCES matches(id) ON DELETE SET NULL,
    CHECK (home_id != away_id)
);
CREATE INDEX IF NOT EXISTS fixtures_by_league ON fixtures(tournament_id);
CREATE INDEX IF NOT EXISTS fixtures_by_match ON fixtures(match_id);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS google_accounts (
    subject TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS cup_byes (
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    stage INTEGER NOT NULL,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    PRIMARY KEY (tournament_id, stage)
);

CREATE TABLE IF NOT EXISTS result_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id INTEGER NOT NULL UNIQUE REFERENCES fixtures(id) ON DELETE CASCADE,
    submitted_by INTEGER NOT NULL REFERENCES users(id),
    home_score INTEGER NOT NULL,
    away_score INTEGER NOT NULL,
    stats_json TEXT
);

CREATE TABLE IF NOT EXISTS league_memberships (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'member')),
    PRIMARY KEY (user_id, tournament_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS league_one_owner
    ON league_memberships(tournament_id) WHERE role = 'owner';
CREATE INDEX IF NOT EXISTS memberships_by_league ON league_memberships(tournament_id);

CREATE TABLE IF NOT EXISTS league_invites (
    tournament_id INTEGER PRIMARY KEY REFERENCES tournaments(id) ON DELETE CASCADE,
    code TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS attempts (
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    window INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (action, actor, window)
);
CREATE INDEX IF NOT EXISTS attempts_by_window ON attempts(window);
"""


def init_db():
    with sqlite3.connect(DB_PATH, timeout=15) as con:
        if con.execute("PRAGMA page_count").fetchone()[0] == 0:
            con.execute("PRAGMA auto_vacuum = FULL")
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in con.execute("PRAGMA table_info(matches)")}
        if "stats_json" not in columns:
            con.execute("ALTER TABLE matches ADD COLUMN stats_json TEXT")
        for table, fields in {
            "tournaments": {
                "max_members": "INTEGER", "max_teams": "INTEGER NOT NULL DEFAULT 64",
                "format": "TEXT NOT NULL DEFAULT 'league'",
                "qualifiers": "INTEGER NOT NULL DEFAULT 4",
                "result_mode": "TEXT NOT NULL DEFAULT 'own'",
            },
            "fixtures": {"stage": "INTEGER NOT NULL DEFAULT 0"},
            "teams": {"manager_id": "INTEGER REFERENCES users(id)", "removed": "INTEGER NOT NULL DEFAULT 0"},
        }.items():
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            for field, definition in fields.items():
                if field not in columns:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {field} {definition}")
        con.execute("""CREATE UNIQUE INDEX IF NOT EXISTS team_manager
                       ON teams(tournament_id, manager_id) WHERE removed = 0""")
    con.close()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=15)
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


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


@app.before_request
def load_session():
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = get_db().execute(
            """SELECT id, name, email, EXISTS(
                   SELECT 1 FROM google_accounts WHERE user_id = users.id
               ) AS google_connected FROM users WHERE id = ?""",
            (user_id,),
        ).fetchone()
    if request.method == "POST":
        expected = session.get("_csrf")
        received = request.form.get("_csrf", "")
        if not expected or not hmac.compare_digest(expected.encode(), received.encode()):
            abort(400, "This form has expired. Open the page again and retry.")


@app.after_request
def response_headers(response):
    if request.endpoint in ("robots_txt", "sitemap_xml", "google_verification_file"):
        response.headers["Cache-Control"] = "public, max-age=3600"
    elif request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def public_base_url():
    configured = os.environ.get("SITE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    if app.config["PYTHONANYWHERE"]:
        return f"https://{request.host}"
    return request.url_root.rstrip("/")


_asset_versions = {}


def asset_url(filename):
    version = _asset_versions.get(filename)
    if version is None:
        path = os.path.join(app.static_folder, filename)
        version = int(os.path.getmtime(path)) if os.path.exists(path) else 1
        _asset_versions[filename] = version
    return url_for("static", filename=filename, v=version)


def round_title(count):
    return {2: "Final", 4: "Semi-finals", 8: "Quarter-finals"}.get(count, f"Round of {count}")


@app.context_processor
def inject_globals():
    return {
        "csrf_token": csrf_token,
        "google_enabled": google_client is not None,
        "asset_url": asset_url,
        "round_title": round_title,
        "public_base_url": public_base_url,
        "google_site_verification": os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip(),
    }


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def client_address():
    if app.config["PYTHONANYWHERE"]:
        # PythonAnywhere's load balancer sets this to the connecting IP.
        return request.headers.get("X-Real-IP") or request.remote_addr or ""
    return request.remote_addr or ""


def is_rate_limited(action, actor, limit):
    """Return True if actor has already reached limit in the current 15-minute window."""
    window = int(time()) // 900
    row = get_db().execute(
        "SELECT count FROM attempts WHERE action = ? AND actor = ? AND window = ?",
        (action, actor, window),
    ).fetchone()
    return bool(row and row["count"] >= limit)


def record_attempt(action, actor, limit):
    """Count attempts across WSGI workers in a fifteen-minute window."""
    db = get_db()
    window = int(time()) // 900
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM attempts WHERE window < ?", (window,))
        db.execute(
            """INSERT INTO attempts (action, actor, window, count) VALUES (?, ?, ?, 1)
               ON CONFLICT(action, actor, window) DO UPDATE SET count = MIN(count + 1, ?)""",
            (action, actor, window, limit + 1),
        )
        count = db.execute(
            "SELECT count FROM attempts WHERE action = ? AND actor = ? AND window = ?",
            (action, actor, window),
        ).fetchone()["count"]
    return count <= limit


def new_invite(db, tid):
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
        if not db.execute("SELECT 1 FROM league_invites WHERE code = ?", (code,)).fetchone():
            db.execute(
                """INSERT INTO league_invites (tournament_id, code) VALUES (?, ?)
                   ON CONFLICT(tournament_id) DO UPDATE SET code = excluded.code""",
                (tid, code),
            )
            return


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
            if not (0 <= n <= (999 if key in ("passes", "successful_passes") else 100)):
                pair = None
                break
            pair.append(n)
        if pair:
            clean[key] = pair
    return json.dumps(clean) if clean else None


def get_tournament(db, tid, *, owner=False):
    t = db.execute(
        """SELECT t.*, lm.role FROM tournaments t
           JOIN league_memberships lm ON lm.tournament_id = t.id
           WHERE t.id = ? AND lm.user_id = ?""",
        (tid, g.user["id"]),
    ).fetchone()
    if t is None:
        abort(404)
    if owner and t["role"] != "owner":
        abort(403)
    return t


def league_owner_required(view):
    @login_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        # Serialize league writes before reading league status or fixture state.
        get_db().execute("BEGIN IMMEDIATE")
        return view(*args, **kwargs)
    return wrapped


def parse_team_names(raw):
    """Split on new lines / commas, strip, remove duplicates (case-insensitive)."""
    seen, names = set(), []
    for part in (raw or "").replace(",", "\n").splitlines():
        name = " ".join(part.split())
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    return names


def get_known_teams(db):
    """Every team that has ever played, matched case-insensitively, with how
    many tournaments they've been in and how many titles they've won -
    powers the 'pick existing teams' list when creating a tournament."""
    stats = {}
    for r in db.execute(
        """SELECT tm.name FROM teams tm JOIN league_memberships lm
           ON lm.tournament_id = tm.tournament_id WHERE lm.user_id = ?""",
        (g.user["id"],),
    ):
        key = r["name"].strip().casefold()
        if key not in stats:
            stats[key] = {"name": r["name"], "tournaments": 0, "titles": 0}
        stats[key]["tournaments"] += 1
    for r in db.execute(
        """SELECT t.winner_name FROM tournaments t JOIN league_memberships lm
           ON lm.tournament_id = t.id WHERE t.winner_name IS NOT NULL AND lm.user_id = ?""",
        (g.user["id"],),
    ):
        key = r["winner_name"].strip().casefold()
        if key in stats:
            stats[key]["titles"] += 1
    return sorted(
        stats.values(), key=lambda s: (-s["tournaments"], s["name"].casefold())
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


def compute_table(db, tid, skip_last=False, league_only=False):
    """Build the league table: 3 pts win, 1 pt draw.
    Sorted by Points, Goal Difference, Goals For, then name."""
    teams = db.execute(
        "SELECT id, name, removed, manager_id FROM teams WHERE tournament_id = ?", (tid,)
    ).fetchall()
    rows = {
        t["id"]: {"id": t["id"], "name": t["name"], "manager_id": t["manager_id"], "p": 0, "w": 0, "d": 0,
                  "l": 0, "gf": 0, "ga": 0, "gd": 0, "pts": 0, "form": []}
        for t in teams
    }
    matches = db.execute(
        """SELECT m.* FROM matches m LEFT JOIN fixtures f ON f.match_id = m.id
           WHERE m.tournament_id = ? AND (? = 0 OR COALESCE(f.stage, 0) = 0) ORDER BY m.id""",
        (tid, league_only)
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
        (rows[t["id"]] for t in teams if not t["removed"]),
        key=lambda r: (-r["pts"], -r["gd"], -r["gf"], r["name"].casefold()),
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


def compute_elo_from_matches(rows):
    """Replay match rows (with hn, an, hg, ag) in chronological order and
    return ({casefolded name: elo}, {casefolded name: display name})."""
    elo, names = {}, {}
    for r in rows:
        hk, ak = r["hn"].casefold(), r["an"].casefold()
        names.setdefault(hk, r["hn"])
        names.setdefault(ak, r["an"])
        rh, ra = elo.get(hk, 1000.0), elo.get(ak, 1000.0)
        exp = win_chance(rh, ra)
        score = 1.0 if r["hg"] > r["ag"] else (0.5 if r["hg"] == r["ag"] else 0.0)
        k = 24 * (1 + 0.25 * min(abs(r["hg"] - r["ag"]), 4))  # big wins count more
        elo[hk] = rh + k * (score - exp)
        elo[ak] = ra - k * (score - exp)
    return elo, names


def compute_elo(db, tid=None):
    """Replay visible matches (teams matched by
    name) and return ({casefolded name: elo}, {casefolded name: nice name})."""
    rows = db.execute(
        """SELECT h.name AS hn, a.name AS an, m.home_goals AS hg, m.away_goals AS ag
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id
           JOIN league_memberships lm ON lm.tournament_id = m.tournament_id
           WHERE lm.user_id = ? AND (? IS NULL OR m.tournament_id = ?)
           ORDER BY m.id""", (g.user["id"], tid, tid),
    ).fetchall()
    return compute_elo_from_matches(rows)


TEAM_EMOJIS = ["⚽", "🦁", "🐯", "🦅", "🐺", "🦈", "🐉", "🔥", "⭐", "🌟",
               "👑", "🏹", "🛡️", "🥇", "🎯", "🚀", "💎", "🦂", "🐍", "🐻",
               "🦍", "🐘", "🦏", "🦜", "🐊", "🦚", "🧨", "⚡", "🌪️", "🧊"]

def team_emoji(name):
    """Deterministic fun 'crest' for a team name, same name = same emoji,
    case-insensitive, so it travels with a team across tournaments."""
    key = (name or "").strip().lower()
    if not key:
        return "⚽"
    h = int(hashlib.md5(key.encode("utf-8")).hexdigest(), 16)
    return TEAM_EMOJIS[h % len(TEAM_EMOJIS)]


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
def sign_in(user_id):
    session.clear()
    session["user_id"] = user_id
    session.permanent = True
    return redirect(url_for("index"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("index"))
    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        ip = client_address()
        if is_rate_limited("login", ip, 30) or (email and is_rate_limited("login_email", email, 15)):
            return render_template("auth.html", email=email, error="Too many attempts. Try again in a few minutes."), 429
        if len(email) <= 254 and len(password) <= 128:
            user = get_db().execute(
                "SELECT id, password_hash FROM users WHERE email = ?", (email,)
            ).fetchone()
            stored_hash = user["password_hash"] if user else ""
            valid = check_password_hash(stored_hash or DUMMY_PASSWORD_HASH, password)
            if stored_hash and valid:
                return sign_in(user["id"])
        ip_ok = record_attempt("login", ip, 30)
        email_ok = record_attempt("login_email", email, 15) if email else True
        if not (ip_ok and email_ok):
            return render_template("auth.html", email=email, error="Too many attempts. Try again in a few minutes."), 429
        return render_template("auth.html", email=email, error="Email or password is incorrect."), 400
    return render_template("auth.html", email=email)


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("index"))
    name = email = ""
    if request.method == "POST":
        name = " ".join(request.form.get("name", "").split())
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        error = ""
        if not record_attempt("register", client_address(), 15):
            return render_template("auth.html", register=True, name=name, email=email,
                                   error="Too many attempts. Try again in a few minutes."), 429
        if not 1 <= len(name) <= 50 or len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
            error = "Enter a display name and a valid email address."
        elif not 12 <= len(password) <= 128:
            error = "Use a password between 12 and 128 characters."
        else:
            db = get_db()
            try:
                with db:
                    user = db.execute(
                        "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                        (name, email, generate_password_hash(password)),
                    )
            except sqlite3.IntegrityError:
                error = "This account could not be created. Try signing in if you already have an account."
            else:
                return sign_in(user.lastrowid)
        return render_template("auth.html", register=True, name=name, email=email, error=error), 400
    return render_template("auth.html", register=True, name=name, email=email)


@app.route("/auth/google", methods=["GET", "POST"])
def google_start():
    if google_client is None:
        abort(404)
    if request.method == "POST":
        if g.user is None:
            return redirect(url_for("login"))
        if g.user["google_connected"]:
            return redirect(url_for("index"))
        session["google_link_user"] = g.user["id"]
    elif g.user is not None:
        return redirect(url_for("index"))

    try:
        return google_client.authorize_redirect(google_redirect_uri, prompt="select_account")
    except google_errors:
        session.pop("google_link_user", None)
        flash("Google sign-in is temporarily unavailable. Try again shortly.", "error")
        return redirect(url_for("index" if g.user else "login"))


@app.get("/auth/google/callback")
def google_callback():
    if google_client is None:
        abort(404)
    link_user = session.pop("google_link_user", None)
    current_user = g.user["id"] if g.user else None
    return_page = "index" if g.user else "login"
    if link_user != current_user:
        flash("The Google sign-in session expired. Start again.", "error")
        return redirect(url_for(return_page))

    try:
        # Authlib exchanges the code and verifies state, nonce and the signed ID token.
        identity = google_client.authorize_access_token().get("userinfo") or {}
    except google_errors:
        flash("Google sign-in could not be completed. Try again.", "error")
        return redirect(url_for(return_page))

    subject = identity.get("sub")
    email = str(identity.get("email") or "").strip().lower()
    if not (
        isinstance(subject, str) and 1 <= len(subject) <= 255
        and identity.get("email_verified") is True
        and len(email) <= 254 and EMAIL_PATTERN.fullmatch(email)
    ):
        flash("Choose a Google account with a verified email address.", "error")
        return redirect(url_for(return_page))

    name = " ".join(str(identity.get("name") or "").split())[:50] or email.split("@", 1)[0][:50]
    user_id, error = connect_google_account(subject, email, name, link_user)
    if error:
        flash(error, "error")
        return redirect(url_for(return_page))
    response = sign_in(user_id)
    if link_user is not None:
        flash("Google is connected to your account.", "ok")
    return response


def connect_google_account(subject, email, name, link_user):
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        linked = db.execute(
            "SELECT user_id FROM google_accounts WHERE subject = ?", (subject,)
        ).fetchone()
        if linked:
            if link_user is None or link_user == linked["user_id"]:
                return linked["user_id"], None
            return None, "This Google account is already connected to another Gaffer account."

        account = db.execute(
            """SELECT id, password_hash,
                      EXISTS(SELECT 1 FROM google_accounts WHERE user_id = users.id) AS google_connected
               FROM users WHERE email = ?""",
            (email,),
        ).fetchone()
        if link_user is not None:
            if account is None or account["id"] != link_user:
                return None, "Choose the Google account with the same email address as your Gaffer account."
            if account["google_connected"]:
                return None, "This Gaffer account already has a connected Google account."
        elif account is not None:
            if account["google_connected"]:
                return None, "This email is connected to a different Google account."
            if account["password_hash"]:
                return None, "Sign in with your password, then choose Connect Google from the account menu."

        if account is None:
            user_id = db.execute(
                "INSERT INTO users (name, email, password_hash) VALUES (?, ?, '')",
                (name, email),
            ).lastrowid
        else:
            user_id = account["id"]
            if not account["password_hash"]:
                db.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))
                for league in db.execute(
                    """SELECT lm.tournament_id FROM league_memberships lm
                       LEFT JOIN league_invites li ON li.tournament_id = lm.tournament_id
                       WHERE lm.user_id = ? AND lm.role = 'owner' AND li.tournament_id IS NULL""",
                    (user_id,),
                ).fetchall():
                    new_invite(db, league["tournament_id"])

        db.execute("INSERT INTO google_accounts (subject, user_id) VALUES (?, ?)", (subject, user_id))
    return user_id, None


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.cli.command("assign-league")
@click.argument("league_id", type=int)
@click.argument("email")
def assign_league(league_id, email):
    """Assign an imported league to a registered account."""
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute("SELECT id FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
        league = db.execute("SELECT name FROM tournaments WHERE id = ?", (league_id,)).fetchone()
        if not user or not league:
            raise click.ClickException("League and account must both exist.")
        if db.execute("SELECT 1 FROM league_memberships WHERE tournament_id = ?", (league_id,)).fetchone():
            raise click.ClickException("League already assigned.")
        db.execute("INSERT INTO league_memberships VALUES (?, ?, 'owner')", (user["id"], league_id))
        new_invite(db, league_id)
    click.echo(f"Assigned {league['name']} to {email}.")


@app.cli.command("set-password")
@click.argument("email")
@click.password_option(confirmation_prompt=True)
def set_password(email, password):
    """Activate an existing passwordless account from the server console."""
    if not 12 <= len(password) <= 128:
        raise click.ClickException("Use 12 to 128 characters.")
    db = get_db()
    password_hash = generate_password_hash(password)
    with db:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute(
            "SELECT id FROM users WHERE email = ? AND password_hash = ''", (email.strip().lower(),)
        ).fetchone()
        if not user:
            raise click.ClickException("No passwordless account found for this email.")
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user["id"]))
        leagues = db.execute(
            """SELECT lm.tournament_id FROM league_memberships lm
               LEFT JOIN league_invites li ON li.tournament_id = lm.tournament_id
               WHERE lm.user_id = ? AND lm.role = 'owner' AND li.code IS NULL""",
            (user["id"],),
        ).fetchall()
        for league in leagues:
            new_invite(db, league["tournament_id"])
    click.echo("Password set. You can now sign in.")


# ----------------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------------
@app.get("/googled53d6ddd03338920.html")
def google_verification_file():
    return app.response_class(
        "google-site-verification: googled53d6ddd03338920.html",
        mimetype="text/html",
    )


@app.get("/robots.txt")
def robots_txt():
    base = public_base_url()
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /login",
        "Disallow: /register",
        "Disallow: /auth/",
        "Disallow: /join",
        "Disallow: /tournament/",
        "Disallow: /fixture/",
        "Disallow: /proposal/",
        "Disallow: /match/",
        "Disallow: /hall-of-fame",
        "Disallow: /head-to-head",
        f"Sitemap: {base}/sitemap.xml",
        "",
    ])
    return app.response_class(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap_xml():
    base = xml_escape(public_base_url())
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{base}/</loc>\n"
        "    <changefreq>weekly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return app.response_class(body, mimetype="application/xml")


@app.route("/")
def index():
    if not g.user:
        return render_template("landing.html")
    db = get_db()
    tournaments = db.execute(
        """SELECT t.*, lm.role,
                  (SELECT COUNT(*) FROM teams WHERE tournament_id = t.id AND removed = 0) AS team_count,
                  (SELECT COUNT(*) FROM matches WHERE tournament_id = t.id) AS match_count,
                  (SELECT COUNT(*) FROM league_memberships WHERE tournament_id = t.id) AS member_count
           FROM tournaments t JOIN league_memberships lm ON lm.tournament_id = t.id
           WHERE lm.user_id = ? ORDER BY t.id DESC""",
        (g.user["id"],),
    ).fetchall()
    return render_template("index.html", tournaments=tournaments)


def cup_stage(db, tid):
    return db.execute("SELECT COALESCE(MAX(stage), 0) FROM fixtures WHERE tournament_id = ?", (tid,)).fetchone()[0]


def bracket_order(n):
    """Return standard knockout match order for n pairings so top seeds meet in the final."""
    order = [0]
    while len(order) < n:
        size = len(order) * 2
        order = [slot for seed in order for slot in (seed, size - 1 - seed)]
    return [slot for slot in order if slot < n]


def draw_round(db, tid, ids, stage):
    """Persist one random bye when odd. Avoid a second bye while others have had none."""
    if len(ids) < 2:
        return
    if len(ids) % 2:
        previous = {row[0] for row in db.execute("SELECT team_id FROM cup_byes WHERE tournament_id = ?", (tid,))}
        lucky = secrets.choice([team for team in ids if team not in previous] or ids)
        ids.remove(lucky)
        db.execute("INSERT INTO cup_byes VALUES (?, ?, ?)", (tid, stage, lucky))
    if stage == 1:
        # Pair top vs bottom seeds and place top seeds on opposite halves of the bracket.
        half = len(ids) // 2
        pairs = list(zip(ids[:half], reversed(ids)))
        ids = [team for idx in bracket_order(half) for team in pairs[idx]]
    number = db.execute("SELECT COALESCE(MAX(round_no), 0) + 1 FROM fixtures WHERE tournament_id = ?",
                        (tid,)).fetchone()[0]
    db.executemany("""INSERT INTO fixtures (tournament_id, round_no, home_id, away_id, stage)
                      VALUES (?, ?, ?, ?, ?)""",
                   [(tid, number, home, away, stage) for home, away in zip(ids[::2], ids[1::2])])


def survivors(db, tid, stage):
    rows = db.execute("""SELECT f.home_id, f.away_id, m.home_goals, m.away_goals
                         FROM fixtures f LEFT JOIN matches m ON m.id = f.match_id
                         WHERE f.tournament_id = ? AND f.stage = ? ORDER BY f.id""", (tid, stage)).fetchall()
    if not rows or any(row["home_goals"] is None for row in rows):
        return []
    winners = [home if hg > ag else away for home, away, hg, ag in rows]
    bye = db.execute("SELECT team_id FROM cup_byes WHERE tournament_id = ? AND stage = ?", (tid, stage)).fetchone()
    if bye:
        winners.append(bye[0])
    return winners


def roster_locked(db, league):
    if league["format"] == "playoff":
        return bool(cup_stage(db, league["id"]))
    return league["format"] == "cup" and bool(db.execute(
        """SELECT 1 FROM fixtures f LEFT JOIN result_proposals p ON p.fixture_id = f.id
           WHERE f.tournament_id = ? AND (f.match_id IS NOT NULL OR p.id IS NOT NULL)""",
        (league["id"],)).fetchone())


def ready_for_playoffs(db, league, table):
    if league["format"] != "playoff" or len(table) < league["qualifiers"] or cup_stage(db, league["id"]):
        return False
    return not db.execute("""SELECT 1 FROM fixtures f LEFT JOIN result_proposals p ON p.fixture_id = f.id
                             WHERE f.tournament_id = ? AND (f.match_id IS NULL OR p.id IS NOT NULL)""",
                          (league["id"],)).fetchone()


@app.post("/tournament/<int:tid>/playoffs")
@league_owner_required
def start_playoffs(tid):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    table, _ = compute_table(db, tid)
    if league["status"] != "ongoing" or not ready_for_playoffs(db, league, table):
        abort(409, "Finish the league fixtures and review all scores before starting knockouts.")
    seeds = [row["id"] for row in table[:league["qualifiers"]]]
    draw_round(db, tid, seeds, 1)
    db.commit()
    return redirect(url_for("tournament", tid=tid, _anchor="bracket"))


def rebuild_schedule(db, tid):
    """Keep completed fixtures in their rounds and schedule all remaining pairs."""
    team_ids = [r["id"] for r in db.execute(
        "SELECT id FROM teams WHERE tournament_id = ? AND removed = 0", (tid,)).fetchall()]
    league = db.execute("SELECT * FROM tournaments WHERE id = ?", (tid,)).fetchone()
    if roster_locked(db, league):
        abort(409, "The knockout draw is locked.")
    if league["format"] == "cup":
        db.execute("DELETE FROM fixtures WHERE tournament_id = ?", (tid,))
        db.execute("DELETE FROM cup_byes WHERE tournament_id = ?", (tid,))
        random.shuffle(team_ids)
        draw_round(db, tid, team_ids, 1)
        return len(team_ids) // 2, int(len(team_ids) >= 2)
    # pairs that already have a result are not scheduled again
    played = {frozenset((m["home_id"], m["away_id"])) for m in db.execute(
        "SELECT home_id, away_id FROM matches WHERE tournament_id = ?", (tid,)).fetchall()}
    # Keep pending fixtures in place so an approval always refers to the same sides.
    db.execute("""DELETE FROM fixtures WHERE tournament_id = ? AND match_id IS NULL
                  AND id NOT IN (SELECT fixture_id FROM result_proposals)""", (tid,))
    played.update(frozenset(pair) for pair in db.execute(
        "SELECT home_id, away_id FROM fixtures WHERE tournament_id = ? AND match_id IS NULL", (tid,)
    ))
    last_round = db.execute(
        "SELECT COALESCE(MAX(round_no), 0) FROM fixtures WHERE tournament_id = ?", (tid,)
    ).fetchone()[0]
    round_no = last_round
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
    return created, round_no - last_round


def league_limits():
    teams = request.form.get("max_teams", "64").strip()
    members = request.form.get("max_members", "", type=str).strip()
    if not re.fullmatch(r"[0-9]{1,2}", teams) or not 2 <= int(teams) <= 64:
        raise ValueError("Choose a team limit between 2 and 64.")
    if members and not re.fullmatch(r"[1-9][0-9]{0,5}", members):
        raise ValueError("Choose 2–64 teams and a positive member limit up to 999999.")
    mode = request.form.get("result_mode", "own")
    if mode not in ("admin", "own", "any"):
        raise ValueError("Choose a fixture result permission.")
    return int(teams), int(members) if members else None, mode


def register_team(db, league, name):
    tid = league["id"]
    uid = g.user["id"]
    if league["status"] != "ongoing" or roster_locked(db, league):
        raise ValueError("Registration is closed for this league.")
    if not 1 <= len(name) <= 60:
        raise ValueError("Enter a team name up to 60 characters.")
    teams = db.execute("SELECT * FROM teams WHERE tournament_id = ?", (tid,)).fetchall()
    if any(t["manager_id"] == uid for t in teams):
        raise ValueError("You already registered a team in this league.")
    if any(t["name"].casefold() == name.casefold() for t in teams):
        raise ValueError("That name is already in the league history. Choose another.")
    if sum(not t["removed"] for t in teams) >= league["max_teams"]:
        raise ValueError("All team spots are taken. Leave the team name blank to spectate.")
    db.execute("INSERT INTO teams (tournament_id, name, manager_id) VALUES (?, ?, ?)", (tid, name, uid))
    rebuild_schedule(db, tid)


@app.post("/tournament/<int:tid>/teams")
@login_required
def add_team(tid):
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        league = get_tournament(db, tid)
        try:
            register_team(db, league, " ".join(request.form.get("team", "").split()))
        except ValueError as error:
            flash(str(error), "error")
        else:
            flash("Team registered. Fixtures updated.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.post("/tournament/<int:tid>/limits")
@league_owner_required
def update_limits(tid):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    if league["status"] != "ongoing":
        abort(409)
    try:
        teams, members, mode = league_limits()
        qualifiers = league["qualifiers"]
        if league["format"] == "playoff":
            if not cup_stage(db, tid) and "qualifiers" in request.form:
                raw_q = request.form.get("qualifiers", "").strip()
                if not re.fullmatch(r"[0-9]{1,2}", raw_q) or not 2 <= int(raw_q) <= teams:
                    raise ValueError("Choose at least two qualifiers within your team limit.")
                qualifiers = int(raw_q)
            if teams < qualifiers:
                raise ValueError("Keep enough spots for the knockout qualifiers.")
        if teams < db.execute("SELECT COUNT(*) FROM teams WHERE tournament_id = ? AND removed = 0", (tid,)).fetchone()[0]:
            raise ValueError("Remove teams before lowering the team limit.")
        if members and members < db.execute("SELECT COUNT(*) FROM league_memberships WHERE tournament_id = ?", (tid,)).fetchone()[0]:
            raise ValueError("The limit must include all current members.")
    except ValueError as error:
        flash(str(error), "error")
    else:
        db.execute(
            "UPDATE tournaments SET max_teams = ?, max_members = ?, result_mode = ?, qualifiers = ? WHERE id = ?",
            (teams, members, mode, qualifiers, tid),
        )
        db.commit()
        flash("League settings saved.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.post("/tournament/<int:tid>/teams/<int:team_id>/assign")
@league_owner_required
def assign_manager(tid, team_id):
    db = get_db()
    if get_tournament(db, tid, owner=True)["status"] != "ongoing":
        abort(409)
    uid = request.form.get("manager", type=int)
    eligible = db.execute("""SELECT 1 FROM league_memberships WHERE tournament_id = ? AND user_id = ?
                             AND NOT EXISTS (SELECT 1 FROM teams WHERE tournament_id = ? AND manager_id = ?)""",
                          (tid, uid, tid, uid)).fetchone()
    if not eligible:
        abort(409, "Choose a league member without a team.")
    changed = db.execute("""UPDATE teams SET manager_id = ? WHERE id = ? AND tournament_id = ?
                            AND removed = 0 AND manager_id IS NULL""", (uid, team_id, tid)).rowcount
    if not changed:
        abort(409, "This team is no longer available.")
    db.commit()
    flash("Team manager assigned.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.post("/tournament/<int:tid>/teams/<int:team_id>/remove")
@league_owner_required
def remove_team(tid, team_id):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    if league["status"] != "ongoing":
        abort(409)
    if roster_locked(db, league):
        abort(409, "The knockout draw is locked.")
    team = db.execute("SELECT * FROM teams WHERE tournament_id = ? AND id = ? AND removed = 0",
                      (tid, team_id)).fetchone()
    if not team:
        abort(404)
    db.execute("UPDATE teams SET removed = 1 WHERE id = ?", (team_id,))
    if team["manager_id"] == g.user["id"]:
        db.execute("UPDATE teams SET manager_id = NULL WHERE id = ?", (team_id,))
    elif team["manager_id"]:
        db.execute("DELETE FROM league_memberships WHERE tournament_id = ? AND user_id = ? AND role = 'member'",
                   (tid, team["manager_id"]))
    db.execute("""DELETE FROM result_proposals
                  WHERE fixture_id IN (SELECT id FROM fixtures WHERE tournament_id = ?
                      AND (home_id = ? OR away_id = ? OR result_proposals.submitted_by = ?))""",
               (tid, team_id, team_id, team["manager_id"]))
    rebuild_schedule(db, tid)
    db.commit()
    flash("Team removed. Past results still count.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/join", methods=["GET", "POST"])
@login_required
def join_league():
    if request.method == "GET":
        return render_template("join.html")
    code = re.sub(r"[\s-]", "", request.form.get("code", "")).upper()
    if not record_attempt("join", str(g.user["id"]), 25):
        return render_template("join.html", error="Too many attempts. Try again in a few minutes."), 429
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    invite = db.execute("SELECT tournament_id FROM league_invites WHERE code = ?", (code,)).fetchone()
    if not invite:
        db.rollback()
        return render_template("join.html", error="That code is invalid. Check it with the league owner."), 400
    tid = invite["tournament_id"]
    league = db.execute("SELECT * FROM tournaments WHERE id = ?", (tid,)).fetchone()
    uid = g.user["id"]
    if db.execute("SELECT 1 FROM teams WHERE tournament_id = ? AND manager_id = ? AND removed = 1",
                  (tid, uid)).fetchone():
        db.rollback()
        return render_template("join.html", error="The owner removed you from this league."), 403
    added = db.execute(
        """INSERT INTO league_memberships (user_id, tournament_id, role) VALUES (?, ?, 'member')
           ON CONFLICT(user_id, tournament_id) DO NOTHING""",
        (g.user["id"], tid),
    ).rowcount
    count = db.execute("SELECT COUNT(*) FROM league_memberships WHERE tournament_id = ?", (tid,)).fetchone()[0]
    name = " ".join(request.form.get("team", "").split())
    try:
        if added and league["max_members"] and count > league["max_members"]:
            raise ValueError("This league has reached its member limit.")
        if name:
            register_team(db, league, name)
    except ValueError as error:
        db.rollback()
        return render_template("join.html", error=str(error)), 400
    db.commit()
    if added:
        flash("You joined the league.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.post("/tournament/<int:tid>/invite")
@league_owner_required
def rotate_invite(tid):
    db = get_db()
    get_tournament(db, tid, owner=True)
    new_invite(db, tid)
    db.commit()
    flash("A new join code is ready.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/new", methods=["GET", "POST"])
@login_required
def create_tournament():
    db = get_db()
    known_teams = get_known_teams(db)
    if request.method == "GET":
        return render_template("create.html", known_teams=known_teams)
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
        key = n.casefold()
        if n and key not in seen:
            seen.add(key)
            team_names.append(n)
    error = None
    if not 1 <= len(name) <= 80:
        error = "Enter a league name up to 80 characters."
    else:
        try:
            max_teams, max_members, mode = league_limits()
            format_name = request.form.get("format", "league")
            if format_name not in ("league", "cup", "playoff"):
                raise ValueError("Choose a competition format.")
            qualifiers = request.form.get("qualifiers", type=int) if format_name == "playoff" else 4
            if not qualifiers or (format_name == "playoff" and not 2 <= qualifiers <= max_teams):
                raise ValueError("Choose at least two qualifiers within your team limit.")
            if len(team_names) > max_teams or any(len(n) > 60 for n in team_names):
                error = "Check your team limit and use names up to 60 characters."
        except ValueError as exc:
            error = str(exc)
    if error:
        return render_template("create.html", known_teams=known_teams, error=error), 400
    db.execute("BEGIN IMMEDIATE")
    cur = db.execute(
        "INSERT INTO tournaments (name, created_at, max_teams, max_members, result_mode, format, qualifiers) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (name, now_str(), max_teams, max_members, mode, format_name, qualifiers),
    )
    tid = cur.lastrowid
    db.executemany(
        "INSERT INTO teams (tournament_id, name) VALUES (?, ?)",
        [(tid, n) for n in team_names],
    )
    db.execute(
        "INSERT INTO league_memberships (user_id, tournament_id, role) VALUES (?, ?, 'owner')",
        (g.user["id"], tid),
    )
    new_invite(db, tid)
    rebuild_schedule(db, tid)
    db.commit()
    flash("League created.", "ok")
    return redirect(url_for("tournament", tid=tid))


def standings_order(db, tid):
    table, _ = compute_table(db, tid)
    return [row["id"] for row in table]


def advance_cup(db, tid):
    stage = cup_stage(db, tid)
    if not stage or db.execute("""SELECT 1 FROM result_proposals p JOIN fixtures f ON p.fixture_id = f.id
                                  WHERE f.tournament_id = ?""", (tid,)).fetchone():
        return
    draw_round(db, tid, survivors(db, tid, stage), stage + 1)


def finish_result_change(db, tid, previous, action, match_id=None):
    advance_cup(db, tid)
    db.commit()
    session["table_change"] = {
        "tid": tid, "previous": previous, "action": action, "match_id": match_id,
    }


def table_quote(change, table, match):
    if change["action"] == "deleted":
        return "Chalk it off. Even the table gets a second chance."
    if not match or not table:
        return "New numbers on the board. Time to check the group chat."
    if change["action"] == "corrected" and match["home_goals"] == match["away_goals"]:
        return "The replay’s in. A point apiece, and the argument starts again."
    leader = table[0]
    if leader["move"] > 0:
        return f"{leader['name']} take the top spot. Screenshot it before the next kick-off."
    climber = max(table, key=lambda row: row["move"])
    if climber["move"] > 0:
        return f"{climber['name']} climb to No. {climber['pos']}. Mind the gap."
    home, away = match["home_goals"], match["away_goals"]
    if home == away:
        return "A point each. Both sides will tell you they deserved three." if home else "Two clean sheets. A tough day for the highlights reel."
    winner = match["home_name"] if home > away else match["away_name"]
    if abs(home - away) >= 4:
        return f"{winner} ran away with it. Someone check the keeper’s group chat."
    if min(home, away) == 0:
        return f"{winner} shut the door and kept the key."
    return f"Three points for {winner}. The post-match analysis can wait."


@app.route("/tournament/<int:tid>")
@login_required
def tournament(tid):
    db = get_db()
    db.execute("BEGIN")
    t = get_tournament(db, tid)
    fixture_rows = db.execute(
        """SELECT f.*, h.name AS home_name, a.name AS away_name,
                  h.manager_id AS home_manager, a.manager_id AS away_manager,
                  h.removed OR a.removed AS inactive,
                  p.id AS proposal_id, p.home_score, p.away_score, u.name AS submitter,
                  CASE WHEN m.home_id = f.home_id THEN m.home_goals ELSE m.away_goals END AS hg,
                  CASE WHEN m.home_id = f.home_id THEN m.away_goals ELSE m.home_goals END AS ag
           FROM fixtures f
           JOIN teams h ON h.id = f.home_id
           JOIN teams a ON a.id = f.away_id
           LEFT JOIN matches m ON m.id = f.match_id
           LEFT JOIN result_proposals p ON p.fixture_id = f.id
           LEFT JOIN users u ON u.id = p.submitted_by
           WHERE f.tournament_id = ? ORDER BY f.round_no, f.id""",
        (tid,),
    ).fetchall()
    stage = max((f["stage"] for f in fixture_rows), default=0)
    all_stats, match_count = compute_table(db, tid)
    table = compute_table(db, tid, league_only=True)[0] if stage and t["format"] == "playoff" else all_stats
    change = session.get("table_change")
    if change and change["tid"] == tid:
        session.pop("table_change")
        prev_pos = {team: i for i, team in enumerate(change["previous"], 1)}
    else:
        change = None
        if not stage and match_count >= 2:
            prev_table, _ = compute_table(db, tid, skip_last=True)
            prev_pos = {row["id"]: row["pos"] for row in prev_table}
        else:
            prev_pos = {}
    if stage:
        prev_pos = {}
    for row in table:
        row["move"] = prev_pos.get(row["id"], row["pos"]) - row["pos"]
    teams_sorted = sorted(table, key=lambda r: r["name"].casefold())
    matches = db.execute(
        """SELECT m.*, h.name AS home_name, a.name AS away_name
           FROM matches m
           JOIN teams h ON h.id = m.home_id
           JOIN teams a ON a.id = m.away_id
           WHERE m.tournament_id = ? ORDER BY m.id DESC""",
        (tid,),
    ).fetchall()
    scorers = sorted(all_stats, key=lambda r: (-r["gf"], r["name"].casefold()))
    played = [r for r in all_stats if r["p"] > 0]
    best_defence = min(played, key=lambda r: (r["ga"], r["name"].casefold())) if played else None
    elo, _names = compute_elo_from_matches(
        [{"hn": m["home_name"], "an": m["away_name"], "hg": m["home_goals"], "ag": m["away_goals"]}
         for m in reversed(matches)]
    )
    key_of = {r["id"]: r["name"].casefold() for r in table}
    rounds = {}
    for f in fixture_rows:
        f = dict(f)
        f["can_submit"] = f["stage"] == stage and can_submit(t, f)
        f["ph"] = None  # home win chance in %, only for upcoming fixtures
        if f["match_id"] is None:
            hk, ak = key_of[f["home_id"]], key_of[f["away_id"]]
            if hk in elo or ak in elo:
                f["ph"] = round(win_chance(elo.get(hk, 1000.0), elo.get(ak, 1000.0)) * 100)
        rounds.setdefault(f["round_no"], []).append(f)
    fixtures_total = len(fixture_rows)
    fixtures_played = sum(1 for f in fixture_rows if f["match_id"] is not None)
    title_race = build_title_race(table, fixture_rows, match_count) if t["format"] == "league" else None
    byes, bye_ids = {}, {}
    if stage:
        for row in db.execute(
            """SELECT b.stage, b.team_id, t.name FROM cup_byes b
               JOIN teams t ON t.id = b.team_id WHERE b.tournament_id = ?""",
            (tid,),
        ):
            byes[row["stage"]] = row["name"]
            bye_ids[row["stage"]] = row["team_id"]
    cup_rounds = [games for games in rounds.values() if games[0]["stage"]]
    stage_games = [f for f in fixture_rows if f["stage"] == stage] if stage else []
    winners = []
    if stage and stage_games and all(f["match_id"] is not None for f in stage_games):
        winners = [f["home_id"] if f["hg"] > f["ag"] else f["away_id"] for f in stage_games]
        if stage in bye_ids:
            winners.append(bye_ids[stage])
    champion = next((r for r in table if winners == [r["id"]]), None)
    if t["format"] == "playoff":
        locked = bool(stage)
    else:
        locked = t["format"] == "cup" and any(
            f["match_id"] is not None or f["proposal_id"] is not None for f in fixture_rows
        )
    ready = (
        t["format"] == "playoff"
        and len(table) >= t["qualifiers"]
        and not stage
        and all(f["match_id"] is not None and f["proposal_id"] is None for f in fixture_rows)
    )
    current_matches = {f["match_id"] for f in fixture_rows if f["stage"] == stage}
    frozen = {m["id"] for m in matches if stage and m["id"] not in current_matches}
    future = []
    if cup_rounds:
        remaining = len(cup_rounds[-1]) + int(stage in byes)
        while remaining > 1:
            future.append(remaining)
            remaining = (remaining + 1) // 2
    awards = build_awards(all_stats, matches) if match_count and all_stats else []
    def _with_extras(m):
        stats = None
        if m["stats_json"]:
            try:
                stats = json.loads(m["stats_json"])
            except ValueError:
                stats = None
        return dict(m, tag=match_tag(m["home_goals"], m["away_goals"]), stats=stats)

    matches = [_with_extras(m) for m in matches]
    featured = matches[0] if matches else None
    if change and change["match_id"]:
        featured = next((m for m in matches if m["id"] == change["match_id"]), None)
    quote = table_quote(change, table, featured) if change and not stage else None
    invite = None
    members = {}
    if t["role"] == "owner":
        members = dict(db.execute("""SELECT u.id, u.name FROM users u JOIN league_memberships lm
                                     ON lm.user_id = u.id WHERE lm.tournament_id = ? ORDER BY u.name""", (tid,)))
        invite = db.execute("SELECT code FROM league_invites WHERE tournament_id = ?", (tid,)).fetchone()
        member_count = len(members)
    else:
        member_count = db.execute(
            "SELECT COUNT(*) FROM league_memberships WHERE tournament_id = ?", (tid,)
        ).fetchone()[0]
    return render_template(
        "tournament.html", t=t, featured=featured, quote=quote, change=change, table=table, teams=teams_sorted, matches=matches,
        stage=stage, future=future, cup_rounds=cup_rounds, byes=byes, champion=champion, locked=locked, frozen=frozen,
        ready=ready, match_count=match_count, scorers=scorers, best_defence=best_defence,
        pending=[f for f in fixture_rows if f["proposal_id"]],
        rounds=sorted(rounds.items()), fixtures_total=fixtures_total,
        fixtures_played=fixtures_played, title_race=title_race, awards=awards,
        members=members, role=t["role"], invite=invite, member_count=member_count, stat_fields=MATCH_STAT_FIELDS,
    )


@app.route("/tournament/<int:tid>/match", methods=["POST"])
@league_owner_required
def add_match(tid):
    db = get_db()
    t = get_tournament(db, tid, owner=True)
    if t["format"] == "cup" or cup_stage(db, tid):
        abort(409, "Enter knockout scores on their fixtures.")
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
        "SELECT COUNT(*) AS c FROM teams WHERE tournament_id = ? AND removed = 0 AND id IN (?, ?)",
        (tid, home_id, away_id),
    ).fetchone()["c"]
    if valid != 2:
        flash("Invalid teams for this tournament.", "error")
        return redirect(url_for("tournament", tid=tid))
    stats_json = sanitize_stats(request.form.get("stats_json"))
    previous = standings_order(db, tid)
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
    discard_proposal(db, cur.lastrowid)
    finish_result_change(db, tid, previous, "saved", cur.lastrowid)
    return redirect(url_for("tournament", tid=tid))


@app.route("/tournament/<int:tid>/fixtures/generate", methods=["POST"])
@league_owner_required
def generate_fixtures(tid):
    db = get_db()
    t = get_tournament(db, tid, owner=True)
    if t["status"] != "ongoing":
        flash("Reopen the tournament before generating fixtures.", "error")
        return redirect(url_for("tournament", tid=tid))
    created, round_no = rebuild_schedule(db, tid)
    db.commit()
    if created:
        flash(f"Fixtures generated: {created} games over {round_no} rounds.", "ok")
    else:
        flash("Every pair of teams has already played - nothing left to schedule.", "ok")
    return redirect(url_for("tournament", tid=tid))


def discard_proposal(db, mid):
    db.execute("DELETE FROM result_proposals WHERE fixture_id IN (SELECT id FROM fixtures WHERE match_id = ?)",
               (mid,))


def can_submit(league, fixture):
    if league["status"] != "ongoing" or fixture["inactive"] or league["role"] == "owner":
        return False
    if league["result_mode"] == "any":
        return True
    return (league["result_mode"] == "own" and fixture["match_id"] is None
            and g.user["id"] in (fixture["home_manager"], fixture["away_manager"]))


def publish_fixture(db, fixture, hg, ag, stats):
    tid = fixture["tournament_id"]
    previous = standings_order(db, tid)
    mid = fixture["match_id"]
    if mid is None:
        mid = db.execute(
            """INSERT INTO matches (tournament_id, home_id, away_id, home_goals, away_goals, played_at, stats_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (tid, fixture["home_id"], fixture["away_id"], hg, ag, now_str(), stats),
        ).lastrowid
        db.execute("UPDATE fixtures SET match_id = ? WHERE id = ?", (mid, fixture["id"]))
        action = "saved"
    else:
        # A manual result may have been entered in reverse fixture order.
        if db.execute("SELECT home_id FROM matches WHERE id = ?", (mid,)).fetchone()[0] != fixture["home_id"]:
            hg, ag = ag, hg
            if stats:
                stats = json.dumps({key: pair[::-1] for key, pair in json.loads(stats).items()})
        db.execute("""UPDATE matches SET home_goals = ?, away_goals = ?,
                      stats_json = COALESCE(?, stats_json) WHERE id = ?""", (hg, ag, stats, mid))
        action = "corrected"
    db.execute("DELETE FROM result_proposals WHERE fixture_id = ?", (fixture["id"],))
    finish_result_change(db, tid, previous, action, mid)


@app.post("/fixture/<int:fid>/result")
@login_required
def fixture_result(fid):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    f = db.execute(
        """SELECT f.*, h.manager_id AS home_manager, a.manager_id AS away_manager,
                  h.removed OR a.removed AS inactive, p.id AS proposal_id
           FROM fixtures f JOIN teams h ON h.id = f.home_id JOIN teams a ON a.id = f.away_id
           LEFT JOIN result_proposals p ON p.fixture_id = f.id WHERE f.id = ?""", (fid,)
    ).fetchone()
    if not f:
        abort(404)
    tid = f["tournament_id"]
    league = get_tournament(db, tid)
    owner = league["role"] == "owner"
    if not owner and not can_submit(league, f):
        abort(403)
    if league["status"] != "ongoing" or (owner and f["match_id"]):
        abort(409)
    hg = parse_goals(request.form.get("home_goals"))
    ag = parse_goals(request.form.get("away_goals"))
    stats = sanitize_stats(request.form.get("stats_json"))
    if f["stage"] < cup_stage(db, tid):
        abort(409, "This round has already advanced.")
    if hg is None or ag is None:
        flash("Goals must be whole numbers between 0 and 99.", "error")
    elif f["stage"] and hg == ag:
        flash("Knockouts need a winner. Include penalties in the score.", "error")
    elif (request.form.get("proposal_id", "") != str(f["proposal_id"] or "")
          or request.form.get("match_id", "") != str(f["match_id"] or "")):
        flash("The score changed. Check the latest submission and try again.", "error")
    elif owner:
        publish_fixture(db, f, hg, ag, stats)
    else:
        # Each edit gets a new ID so stale approval forms cannot accept a different score.
        if f["proposal_id"]:
            if stats is None:
                stats = db.execute("SELECT stats_json FROM result_proposals WHERE id = ?",
                                   (f["proposal_id"],)).fetchone()[0]
            db.execute("DELETE FROM result_proposals WHERE fixture_id = ?", (fid,))
        db.execute("""INSERT INTO result_proposals (fixture_id, submitted_by, home_score, away_score, stats_json)
                      VALUES (?, ?, ?, ?, ?)""", (fid, g.user["id"], hg, ag, stats))
        db.commit()
        flash("Score submitted for admin approval.", "ok")
    return redirect(url_for("tournament", tid=tid, _anchor="bracket" if owner and f["stage"] else "fixtures"))


@app.post("/proposal/<int:pid>/review")
@league_owner_required
def review_result(pid):
    db = get_db()
    f = db.execute("""SELECT f.*, p.home_score, p.away_score, p.stats_json
                      FROM fixtures f JOIN result_proposals p ON p.fixture_id = f.id
                      WHERE p.id = ?""", (pid,)).fetchone()
    if not f:
        abort(409, "This submission changed. Refresh the league before reviewing it.")
    tid = f["tournament_id"]
    if get_tournament(db, tid, owner=True)["status"] != "ongoing" or f["stage"] < cup_stage(db, tid):
        abort(409)
    decision = request.form.get("decision")
    if decision == "approve":
        publish_fixture(db, f, f["home_score"], f["away_score"], f["stats_json"])
    elif decision == "reject":
        db.execute("DELETE FROM result_proposals WHERE id = ?", (pid,))
        advance_cup(db, tid)
        db.commit()
        flash("Submission rejected.", "ok")
    else:
        abort(400)
    return redirect(url_for("tournament", tid=tid, _anchor="bracket" if f["stage"] else None))


@app.route("/tournament/<int:tid>/fixtures/clear", methods=["POST"])
@league_owner_required
def clear_fixtures(tid):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    if league["format"] != "league":
        abort(409, "This format uses a fixed schedule.")
    db.execute("DELETE FROM fixtures WHERE tournament_id = ?", (tid,))
    db.commit()
    flash("Fixtures cleared. Played results are kept.", "ok")
    return redirect(url_for("tournament", tid=tid))


@app.route("/match/<int:mid>/delete", methods=["POST"])
@league_owner_required
def delete_match(mid):
    db = get_db()
    m = db.execute("SELECT * FROM matches WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    t = get_tournament(db, m["tournament_id"], owner=True)
    stage = cup_stage(db, t["id"])
    if stage and not db.execute("SELECT 1 FROM fixtures WHERE match_id = ? AND stage = ?", (mid, stage)).fetchone():
        abort(409, "This round has already advanced.")
    if t["status"] != "ongoing":
        flash("Reopen the tournament before deleting results.", "error")
    else:
        previous = standings_order(db, t["id"])
        discard_proposal(db, mid)
        db.execute("DELETE FROM matches WHERE id = ?", (mid,))
        if not stage and db.execute("SELECT 1 FROM fixtures WHERE tournament_id = ?", (t["id"],)).fetchone():
            rebuild_schedule(db, t["id"])
        finish_result_change(db, t["id"], previous, "deleted")
    return redirect(url_for("tournament", tid=t["id"]))


@app.route("/match/<int:mid>/edit", methods=["POST"])
@league_owner_required
def edit_match(mid):
    """Correct an already-saved result - the safety net for when the
    screenshot scanner (or a fat thumb) got the score wrong."""
    db = get_db()
    m = db.execute("SELECT * FROM matches WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    t = get_tournament(db, m["tournament_id"], owner=True)
    stage = cup_stage(db, t["id"])
    if stage and not db.execute("SELECT 1 FROM fixtures WHERE match_id = ? AND stage = ?", (mid, stage)).fetchone():
        abort(409, "This round has already advanced.")
    if t["status"] != "ongoing":
        flash("Reopen the tournament before editing results.", "error")
        return redirect(url_for("tournament", tid=t["id"]))
    hg = parse_goals(request.form.get("home_goals"))
    ag = parse_goals(request.form.get("away_goals"))
    if hg is None or ag is None:
        flash("Goals must be whole numbers between 0 and 99.", "error")
        return redirect(url_for("tournament", tid=t["id"]))
    stats_json = sanitize_stats(request.form.get("stats_json"))
    if stage and hg == ag:
        flash("Knockouts need a winner. Include penalties in the score.", "error")
        return redirect(url_for("tournament", tid=t["id"]))
    if stats_json is None:
        stats_json = m["stats_json"]  # keep existing stats if none resubmitted
    previous = standings_order(db, t["id"])
    db.execute(
        "UPDATE matches SET home_goals = ?, away_goals = ?, stats_json = ? WHERE id = ?",
        (hg, ag, stats_json, mid),
    )
    discard_proposal(db, mid)
    finish_result_change(db, t["id"], previous, "corrected", mid)
    return redirect(url_for("tournament", tid=t["id"]))


@app.route("/tournament/<int:tid>/finish", methods=["POST"])
@league_owner_required
def finish_tournament(tid):
    db = get_db()
    t = get_tournament(db, tid, owner=True)
    table, match_count = compute_table(db, tid)
    if t["status"] != "ongoing":
        return redirect(url_for("tournament", tid=tid))
    if db.execute("""SELECT 1 FROM result_proposals p JOIN fixtures f ON f.id = p.fixture_id
                     WHERE f.tournament_id = ?""", (tid,)).fetchone():
        flash("Review pending scores before finishing the league.", "error")
        return redirect(url_for("tournament", tid=tid))
    if not table or match_count == 0:
        flash("Play at least one match before finishing the tournament.", "error")
        return redirect(url_for("tournament", tid=tid))
    winner = table[0]
    if t["format"] != "league":
        stage = cup_stage(db, tid)
        finalists = survivors(db, tid, stage) if stage else []
        if len(finalists) != 1:
            abort(409, "Play the knockout final before finishing.")
        winner = next(row for row in table if row["id"] == finalists[0])
    top = sorted(table, key=lambda r: (-r["gf"], r["name"].casefold()))[0]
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
@league_owner_required
def reopen_tournament(tid):
    db = get_db()
    get_tournament(db, tid, owner=True)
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


@app.cli.command("compact-db")
def compact_db():
    """Reclaim disk space and enable automatic page reclamation for older databases."""
    db = get_db()
    before = os.path.getsize(DB_PATH)
    try:
        db.execute("PRAGMA auto_vacuum = FULL")
        db.execute("VACUUM")
    except sqlite3.Error as error:
        raise click.ClickException(f"Could not compact {DB_PATH}: {error}") from error
    click.echo(f"{DB_PATH}: {before:,} → {os.path.getsize(DB_PATH):,} bytes")


@app.get("/tournament/<int:tid>/delete")
@login_required
def confirm_deletion(tid):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    counts = db.execute(
        """SELECT (SELECT COUNT(*) FROM teams WHERE tournament_id = ?) AS teams,
                  (SELECT COUNT(*) FROM fixtures WHERE tournament_id = ?) AS fixtures,
                  (SELECT COUNT(*) FROM matches WHERE tournament_id = ?) AS matches""",
        (tid, tid, tid),
    ).fetchone()
    return render_template("delete.html", league=league, counts=counts)


@app.post("/tournament/<int:tid>/delete")
@league_owner_required
def delete_tournament(tid):
    db = get_db()
    league = get_tournament(db, tid, owner=True)
    if request.form.get("confirm") != str(tid):
        return redirect(url_for("confirm_deletion", tid=tid))
    db.execute("DELETE FROM tournaments WHERE id = ?", (tid,))
    db.commit()
    flash(f"Deleted {league['name']} and its league data.", "ok")
    return redirect(url_for("index"))


@app.route("/hall-of-fame")
@login_required
def hall_of_fame():
    db = get_db()
    db.execute("BEGIN")
    champions = db.execute(
        """SELECT t.* FROM tournaments t JOIN league_memberships lm ON lm.tournament_id = t.id
           WHERE t.status = 'completed' AND lm.user_id = ? ORDER BY t.id DESC""",
        (g.user["id"],),
    ).fetchall()

    stats = {}

    def entry(name):
        key = name.casefold()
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
           JOIN league_memberships lm ON lm.tournament_id = t.id
           WHERE lm.user_id = ? ORDER BY m.id""", (g.user["id"],),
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
        key=lambda s: (-s["titles"], -s["scorer_awards"], -s["gf"], s["name"].casefold()),
    )
    elo, _names = compute_elo_from_matches(rows)
    for st in all_time:
        st["elo"] = round(elo.get(st["name"].casefold(), 1000))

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
        streaker = min(stats.values(), key=lambda x: (-x["best"], -x["gf"], x["name"].casefold()))
        if streaker["best"] >= 2:
            records.append(("🔥", "Longest win streak", streaker["name"],
                            f"{streaker['best']} wins in a row"))
        gunner = min(stats.values(), key=lambda x: (-x["gf"], x["name"].casefold()))
        if gunner["gf"] > 0:
            records.append(("🎯", "Most goals all-time", gunner["name"],
                            f"{gunner['gf']} goals"))
    return render_template("hall.html", champions=champions, all_time=all_time,
                           records=records)


@app.route("/head-to-head")
@login_required
def head_to_head():
    db = get_db()
    db.execute("BEGIN")
    names = {}
    for r in db.execute(
        """SELECT DISTINCT tm.name FROM teams tm JOIN league_memberships lm
           ON lm.tournament_id = tm.tournament_id WHERE lm.user_id = ?""",
        (g.user["id"],),
    ):
        names.setdefault(r["name"].casefold(), r["name"])
    options = sorted(names.items(), key=lambda kv: kv[1].casefold())
    ka = request.args.get("a", "").casefold()
    kb = request.args.get("b", "").casefold()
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
               JOIN league_memberships lm ON lm.tournament_id = t.id
               WHERE lm.user_id = ? ORDER BY m.id ASC""", (g.user["id"],),
        ).fetchall()
        elo, _n = compute_elo_from_matches(rows)
        for r in reversed(rows):
            hk, ak = r["hn"].casefold(), r["an"].casefold()
            if {hk, ak} != {ka, kb}:
                continue
            a_home = hk == ka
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
        res["ea"] = round(win_chance(elo.get(ka, 1000.0), elo.get(kb, 1000.0)) * 100)
    return render_template("h2h.html", options=options, a=ka, b=kb, res=res)


# Make sure tables exist whether run with `python app.py` or a WSGI server.
init_db()

@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
@app.errorhandler(413)
def error_page(error):
    messages = {
        400: "Open the page again and retry.",
        403: "Your league permissions do not allow this change.",
        409: error.description,
        404: "This page is unavailable to your account.",
        413: "The submitted form is too large.",
    }
    return render_template("error.html", status=error.code, message=messages[error.code]), error.code


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8080)), debug=False)
