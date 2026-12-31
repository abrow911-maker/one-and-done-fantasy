import os
import json
import sqlite3
import requests
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
import bcrypt

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me-in-production")
DB_PATH = os.path.join(os.path.dirname(__file__), "fantasy.db")

# Scoring: half-PPR by default. Sleeper provides pts_half_ppr, pts_ppr, pts_std
SCORING_KEY = {
    "std": "pts_std",
    "half": "pts_half_ppr",
    "ppr": "pts_ppr"
}

ROSTER_SLOTS = [
    ("QB", "QB"),
    ("RB", "RB"),
    ("RB", "RB"),
    ("WR", "WR"),
    ("WR", "WR"),
    ("TE", "TE"),
    ("FLEX", "FLEX"),
    ("FLEX", "FLEX"),
    ("DEF", "DEF")
]

POSITION_ELIGIBILITY = {
    "QB": ["QB"],
    "RB": ["RB"],
    "WR": ["WR"],
    "TE": ["TE"],
    "FLEX": ["RB", "WR", "TE"],
    "DEF": ["DEF"]
}

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS leagues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            season TEXT NOT NULL,
            commissioner_id INTEGER,
            scoring TEXT DEFAULT 'half',
            created_at TEXT,
            FOREIGN KEY (commissioner_id) REFERENCES users(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS league_members (
            league_id INTEGER,
            user_id INTEGER,
            PRIMARY KEY (league_id, user_id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS used_players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            league_id INTEGER,
            player_id TEXT,
            week INTEGER,
            season TEXT,
            UNIQUE(user_id, league_id, player_id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS lineups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            league_id INTEGER,
            week INTEGER,
            season TEXT,
            slot_index INTEGER,
            position TEXT,
            player_id TEXT,
            player_name TEXT,
            points REAL DEFAULT 0,
            UNIQUE(user_id, league_id, week, season, slot_index)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS matchups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            league_id INTEGER,
            week INTEGER,
            season TEXT,
            home_id INTEGER,
            away_id INTEGER,
            home_score REAL DEFAULT 0,
            away_score REAL DEFAULT 0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS week_locks (
            league_id INTEGER,
            week INTEGER,
            season TEXT,
            first_game_start TEXT,
            locked INTEGER DEFAULT 0,
            PRIMARY KEY (league_id, week, season)
        )
    """)
    conn.commit()
    conn.close()

init_db()

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def get_current_nfl_state():
    try:
        r = requests.get("https://api.sleeper.app/v1/state/nfl", timeout=8)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print("Sleeper state error:", e)
        return {"week": 1, "season": "2026", "season_type": "regular"}

def get_players():
    """Cached full NFL player map from Sleeper (filtered to fantasy-relevant positions)."""
    if not hasattr(get_players, "cache"):
        try:
            r = requests.get("https://api.sleeper.app/v1/players/nfl", timeout=45)
            r.raise_for_status()
            data = r.json()
            players = {}
            for pid, p in data.items():
                pos = p.get("position")
                if pos in ["QB", "RB", "WR", "TE", "DEF"] or p.get("fantasy_positions"):
                    name = p.get("full_name") or ((p.get("first_name") or "") + " " + (p.get("last_name") or "")).strip()
                    players[pid] = {
                        "id": pid,
                        "name": name,
                        "position": pos or (p.get("fantasy_positions") or [None])[0],
                        "team": p.get("team") or "FA",
                        "search_rank": p.get("search_rank") or 9999,
                        "status": p.get("status"),
                        "injury_status": p.get("injury_status"),
                        "years_exp": p.get("years_exp"),
                    }
            get_players.cache = players
            print(f"Loaded {len(players)} fantasy-relevant players from Sleeper")
        except Exception as e:
            print("Player fetch error:", e)
            get_players.cache = {}
    return get_players.cache

def get_trending_players(limit=15):
    """Trending adds from Sleeper (last 24h)."""
    try:
        r = requests.get(
            f"https://api.sleeper.app/v1/players/nfl/trending/add?lookback_hours=24&limit={limit}",
            timeout=10,
        )
        r.raise_for_status()
        return r.json() or []
    except Exception as e:
        print("Trending fetch error:", e)
        return []

def get_week_projections(season, week, scoring="half"):
    """Weekly projections from Sleeper's (undocumented but stable) projections endpoint.
    Returns dict keyed by player_id -> {pts, opponent, team, injury_status}.
    """
    cache_key = f"{season}_{week}_{scoring}"
    if not hasattr(get_week_projections, "cache"):
        get_week_projections.cache = {}
    if cache_key in get_week_projections.cache:
        return get_week_projections.cache[cache_key]
    try:
        url = f"https://api.sleeper.app/projections/nfl/{season}/{week}?season_type=regular"
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        data = r.json() or []
        scoring_field = SCORING_KEY.get(scoring, "pts_half_ppr")
        result = {}
        for row in data:
            pid = row.get("player_id")
            stats = row.get("stats") or {}
            pts = stats.get(scoring_field)
            if pid and pts is not None:
                result[pid] = {
                    "pts": round(float(pts), 1),
                    "opponent": row.get("opponent"),
                    "team": row.get("team"),
                    "injury_status": (row.get("player") or {}).get("injury_status"),
                }
        get_week_projections.cache[cache_key] = result
        return result
    except Exception as e:
        print("Projections fetch error:", e)
        return {}

def get_week_stats(season, week):
    try:
        r = requests.get(f"https://api.sleeper.app/v1/stats/nfl/regular/{season}/{week}", timeout=15)
        r.raise_for_status()
        return r.json() or {}
    except Exception as e:
        print("Stats fetch error:", e)
        return {}

def get_espn_injuries():
    """Fetch current NFL injury report from ESPN.
    Returns dict keyed by player full name (lower) -> {status, shortComment, team}.
    """
    if not hasattr(get_espn_injuries, "cache"):
        get_espn_injuries.cache = None
    if get_espn_injuries.cache is not None:
        return get_espn_injuries.cache
    try:
        r = requests.get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries", timeout=15)
        r.raise_for_status()
        data = r.json()
        result = {}
        for team in data.get("injuries", []):
            team_name = team.get("displayName", "")
            for inj in team.get("injuries", []):
                athlete = inj.get("athlete", {})
                name = athlete.get("displayName") or f"{athlete.get('firstName','')} {athlete.get('lastName','')}".strip()
                if name:
                    result[name.lower()] = {
                        "status": inj.get("status"),
                        "comment": inj.get("shortComment") or inj.get("longComment", ""),
                        "team": team_name,
                    }
        get_espn_injuries.cache = result
        print(f"Loaded {len(result)} injury entries from ESPN")
        return result
    except Exception as e:
        print("ESPN injuries error:", e)
        get_espn_injuries.cache = {}
        return {}

def get_team_kickoffs(season, week):
    """Return dict of team abbreviation -> ISO kickoff datetime string for the week (ESPN)."""
    cache_key = f"{season}_{week}"
    if not hasattr(get_team_kickoffs, "cache"):
        get_team_kickoffs.cache = {}
    if cache_key in get_team_kickoffs.cache:
        return get_team_kickoffs.cache[cache_key]
    try:
        url = f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?seasontype=2&week={week}&dates={season}"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        data = r.json()
        kickoffs = {}
        for ev in data.get("events", []):
            date_str = ev.get("date")
            if not date_str:
                continue
            comps = ev.get("competitions", [{}])[0].get("competitors", [])
            for c in comps:
                abbr = c.get("team", {}).get("abbreviation")
                if abbr:
                    kickoffs[abbr] = date_str
        get_team_kickoffs.cache[cache_key] = kickoffs
        return kickoffs
    except Exception as e:
        print("Kickoff fetch error:", e)
        return {}

def player_has_started(player_id, season, week, players=None):
    """Return True if the player's game has already kicked off."""
    if players is None:
        players = get_players()
    p = players.get(player_id)
    if not p or not p.get("team") or p["team"] == "FA":
        return False
    kickoffs = get_team_kickoffs(season, week)
    kickoff = kickoffs.get(p["team"])
    if not kickoff:
        return False
    now = datetime.now(timezone.utc).isoformat()
    return now >= kickoff

def mark_started_players_used(user_id, league_id, week, season):
    """Mark any players in the current lineup whose games have started as used."""
    conn = get_db()
    rows = conn.execute("""
        SELECT player_id FROM lineups
        WHERE user_id = ? AND league_id = ? AND week = ? AND season = ?
    """, (user_id, league_id, week, season)).fetchall()
    players = get_players()
    for row in rows:
        pid = row["player_id"]
        if pid and player_has_started(pid, season, week, players):
            try:
                conn.execute("""
                    INSERT INTO used_players (user_id, league_id, player_id, week, season)
                    VALUES (?, ?, ?, ?, ?)
                """, (user_id, league_id, pid, week, season))
            except sqlite3.IntegrityError:
                pass
    conn.commit()
    conn.close()

@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("index.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        if not username or not password:
            flash("Username and password required")
            return redirect(url_for("register"))
        pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
        conn = get_db()
        try:
            conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                         (username, pw_hash, datetime.utcnow().isoformat()))
            conn.commit()
            flash("Registered! Please log in.")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("Username taken")
        finally:
            conn.close()
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if user and bcrypt.checkpw(password.encode(), user["password_hash"].encode()):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("dashboard"))
        flash("Invalid credentials")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/dashboard")
@login_required
def dashboard():
    conn = get_db()
    leagues = conn.execute("""
        SELECT l.* FROM leagues l
        JOIN league_members m ON l.id = m.league_id
        WHERE m.user_id = ?
    """, (session["user_id"],)).fetchall()
    conn.close()
    state = get_current_nfl_state()

    # Determine if this user can create leagues
    admin_username = os.environ.get("ADMIN_USERNAME", "").strip().lower()
    current = session.get("username", "").lower()
    can_create = False
    if admin_username:
        can_create = (current == admin_username)
    else:
        conn = get_db()
        first = conn.execute("SELECT username FROM users ORDER BY id ASC LIMIT 1").fetchone()
        conn.close()
        can_create = first and (current == first["username"].lower())

    return render_template("dashboard.html", leagues=leagues, state=state, can_create_league=can_create)

@app.route("/create_league", methods=["GET", "POST"])
@login_required
def create_league():
    # Only the admin (or first user if no ADMIN_USERNAME is set) can create leagues
    admin_username = os.environ.get("ADMIN_USERNAME", "").strip().lower()
    current = session.get("username", "").lower()
    if admin_username:
        if current != admin_username:
            flash("Only the league admin can create new leagues.")
            return redirect(url_for("dashboard"))
    else:
        # Fallback: only the earliest registered user can create leagues
        conn = get_db()
        first = conn.execute("SELECT username FROM users ORDER BY id ASC LIMIT 1").fetchone()
        conn.close()
        if first and current != first["username"].lower():
            flash("Only the original admin can create new leagues.")
            return redirect(url_for("dashboard"))

    if request.method == "POST":
        name = request.form["name"].strip()
        season = request.form.get("season") or get_current_nfl_state().get("season", "2026")
        scoring = request.form.get("scoring", "half")
        if not name:
            flash("League name required")
            return redirect(url_for("create_league"))
        conn = get_db()
        c = conn.cursor()
        c.execute("INSERT INTO leagues (name, season, commissioner_id, scoring, created_at) VALUES (?, ?, ?, ?, ?)",
                  (name, season, session["user_id"], scoring, datetime.utcnow().isoformat()))
        league_id = c.lastrowid
        c.execute("INSERT INTO league_members (league_id, user_id) VALUES (?, ?)", (league_id, session["user_id"]))
        conn.commit()
        conn.close()
        flash("League created!")
        return redirect(url_for("league", league_id=league_id))
    return render_template("create_league.html")

@app.route("/league/<int:league_id>")
@login_required
def league(league_id):
    try:
        conn = get_db()
        league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
        if not league:
            flash("League not found")
            return redirect(url_for("dashboard"))
        members = conn.execute("""
            SELECT u.id, u.username FROM users u
            JOIN league_members m ON u.id = m.user_id
            WHERE m.league_id = ?
        """, (league_id,)).fetchall()
        if not any(m["id"] == session["user_id"] for m in members):
            flash("Not a member")
            return redirect(url_for("dashboard"))
        state = get_current_nfl_state()
        week = int(request.args.get("week") or state.get("week", 1))
        season = league["season"]
        matchups = conn.execute("""
            SELECT m.*, uh.username as home_name, ua.username as away_name
            FROM matchups m
            JOIN users uh ON m.home_id = uh.id
            JOIN users ua ON m.away_id = ua.id
            WHERE m.league_id = ? AND m.week = ? AND m.season = ?
        """, (league_id, week, season)).fetchall()
        conn.close()

        invite_link = None
        if session["user_id"] == league["commissioner_id"]:
            invite_link = request.url_root.rstrip("/") + url_for("league", league_id=league_id)

        return render_template("league.html", league=league, members=members, matchups=matchups,
                               week=week, state=state, invite_link=invite_link)
    except Exception as e:
        print("League page error:", e)
        flash("Could not load league. Please try again.")
        return redirect(url_for("dashboard"))

@app.route("/join/<int:league_id>", methods=["POST"])
@login_required
def join_league(league_id):
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) FROM league_members WHERE league_id = ?", (league_id,)).fetchone()[0]
    if count >= 10:
        flash("League full")
    else:
        try:
            conn.execute("INSERT INTO league_members (league_id, user_id) VALUES (?, ?)", (league_id, session["user_id"]))
            conn.commit()
            flash("Joined!")
        except sqlite3.IntegrityError:
            flash("Already a member")
    conn.close()
    return redirect(url_for("league", league_id=league_id))

@app.route("/generate_matchups/<int:league_id>/<int:week>", methods=["POST"])
@login_required
def generate_matchups(league_id, week):
    conn = get_db()
    league = conn.execute("SELECT * FROM leagues WHERE id = ? AND commissioner_id = ?", (league_id, session["user_id"])).fetchone()
    if not league:
        flash("Only commissioner can generate")
        return redirect(url_for("league", league_id=league_id))
    members = [r["user_id"] for r in conn.execute("SELECT user_id FROM league_members WHERE league_id = ?", (league_id,)).fetchall()]
    if len(members) < 2:
        flash("Need at least 2 members")
        conn.close()
        return redirect(url_for("league", league_id=league_id))
    import random
    random.shuffle(members)
    conn.execute("DELETE FROM matchups WHERE league_id = ? AND week = ? AND season = ?", (league_id, week, league["season"]))
    for i in range(0, len(members) - 1, 2):
        conn.execute("INSERT INTO matchups (league_id, week, season, home_id, away_id) VALUES (?, ?, ?, ?, ?)",
                     (league_id, week, league["season"], members[i], members[i+1]))
    conn.commit()
    conn.close()
    flash("Matchups generated")
    return redirect(url_for("league", league_id=league_id, week=week))

@app.route("/set_lineup/<int:league_id>/<int:week>")
@login_required
def set_lineup(league_id, week):
    conn = get_db()
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
    is_member = conn.execute("SELECT 1 FROM league_members WHERE league_id = ? AND user_id = ?", (league_id, session["user_id"])).fetchone()
    if not is_member:
        return redirect(url_for("dashboard"))
    season = league["season"]
    mark_started_players_used(session["user_id"], league_id, week, season)
    existing = conn.execute("""
        SELECT slot_index, position, player_id, player_name FROM lineups
        WHERE user_id = ? AND league_id = ? AND week = ? AND season = ?
        ORDER BY slot_index
    """, (session["user_id"], league_id, week, season)).fetchall()
    used = {r["player_id"] for r in conn.execute("""
        SELECT player_id FROM used_players WHERE user_id = ? AND league_id = ? AND season = ?
    """, (session["user_id"], league_id, season)).fetchall()}
    conn.close()
    players = get_players()
    available = {pid: p for pid, p in players.items() if pid not in used and p["position"] in ["QB","RB","WR","TE","DEF"]}
    available_list = sorted(available.values(), key=lambda x: x["search_rank"])[:400]

    # Attach projections and ESPN injuries
    projections = get_week_projections(season, week, league["scoring"])
    espn_injuries = get_espn_injuries()
    for p in available_list:
        proj = projections.get(p["id"])
        if proj:
            p["proj_pts"] = proj["pts"]
            p["opponent"] = proj.get("opponent")
        else:
            p["proj_pts"] = None
            p["opponent"] = None
        # Prefer ESPN injury status if available
        inj = espn_injuries.get(p["name"].lower())
        if inj:
            p["injury_status"] = inj["status"]
            p["injury_comment"] = inj["comment"]
        else:
            p["injury_comment"] = None

    # Trending adds (useful context)
    trending_raw = get_trending_players(20)
    trending = []
    for t in trending_raw:
        pid = t.get("player_id")
        if pid in players and pid not in used:
            pl = players[pid].copy()
            pl["add_count"] = t.get("count", 0)
            proj = projections.get(pid)
            pl["proj_pts"] = proj["pts"] if proj else None
            trending.append(pl)
            if len(trending) >= 10:
                break

    # Compute which existing slots are locked
    locked_slots = set()
    for row in existing:
        if row["player_id"] and player_has_started(row["player_id"], season, week, players):
            locked_slots.add(row["slot_index"])

    return render_template("set_lineup.html", league=league, week=week, existing=existing,
                           available=available_list, slots=ROSTER_SLOTS, locked_slots=locked_slots,
                           projections=projections, trending=trending)

@app.route("/save_lineup/<int:league_id>/<int:week>", methods=["POST"])
@login_required
def save_lineup(league_id, week):
    conn = get_db()
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
    season = league["season"]
    players = get_players()
    # Get current lineup so we only replace unlocked slots
    current = {}
    for row in conn.execute("""
        SELECT slot_index, player_id FROM lineups
        WHERE user_id = ? AND league_id = ? AND week = ? AND season = ?
    """, (session["user_id"], league_id, week, season)).fetchall():
        current[row["slot_index"]] = row["player_id"]
    for i, (slot_name, _) in enumerate(ROSTER_SLOTS):
        current_pid = current.get(i)
        # If this slot already has a player whose game has started, keep it locked
        if current_pid and player_has_started(current_pid, season, week, players):
            continue
        pid = request.form.get(f"slot_{i}")
        if pid and pid in players:
            p = players[pid]
            # Upsert the slot
            conn.execute("""
                INSERT INTO lineups (user_id, league_id, week, season, slot_index, position, player_id, player_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, league_id, week, season, slot_index)
                DO UPDATE SET position=excluded.position, player_id=excluded.player_id, player_name=excluded.player_name
            """, (session["user_id"], league_id, week, season, i, slot_name, pid, p["name"]))
        else:
            # Clear the slot if empty and unlocked
            conn.execute("""
                DELETE FROM lineups WHERE user_id=? AND league_id=? AND week=? AND season=? AND slot_index=?
            """, (session["user_id"], league_id, week, season, i))
    conn.commit()
    conn.close()
    # Immediately mark any that have already started
    mark_started_players_used(session["user_id"], league_id, week, season)
    flash("Lineup updated. Slots lock individually when each player's game kicks off.")
    return redirect(url_for("league", league_id=league_id, week=week))

@app.route("/matchup/<int:league_id>/<int:week>/<int:home_id>/<int:away_id>")
@login_required
def view_matchup(league_id, week, home_id, away_id):
    conn = get_db()
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
    season = league["season"]
    # Ensure started players are marked used
    mark_started_players_used(home_id, league_id, week, season)
    mark_started_players_used(away_id, league_id, week, season)
    players = get_players()
    def get_lineup(uid, for_viewer):
        rows = conn.execute("""
            SELECT position, player_name, player_id, points FROM lineups
            WHERE user_id=? AND league_id=? AND week=? AND season=? ORDER BY slot_index
        """, (uid, league_id, week, season)).fetchall()
        result = []
        for row in rows:
            started = player_has_started(row["player_id"], season, week, players) if row["player_id"] else False
            # Reveal to everyone once started; always show your own full lineup
            show = (for_viewer == uid) or started
            result.append({
                "position": row["position"],
                "player_name": row["player_name"] if show else "Hidden",
                "player_id": row["player_id"] if show else None,
                "points": row["points"] if show else 0,
                "started": started,
                "hidden": not show
            })
        return result
    user_id = session["user_id"]
    home_lineup = get_lineup(home_id, user_id)
    away_lineup = get_lineup(away_id, user_id)
    # Update scores for started players
    stats = get_week_stats(season, week)
    scoring = SCORING_KEY.get(league["scoring"], "pts_half_ppr")
    def update_points(uid, lineup):
        total = 0.0
        for entry in lineup:
            if entry["started"] and entry["player_id"]:
                st = stats.get(entry["player_id"], {})
                pts = st.get(scoring, 0) or 0
                total += pts
                conn.execute("""
                    UPDATE lineups SET points = ?
                    WHERE user_id=? AND league_id=? AND week=? AND season=? AND player_id=?
                """, (pts, uid, league_id, week, season, entry["player_id"]))
                entry["points"] = pts
            elif entry["started"]:
                total += entry["points"]
        return total
    home_score = update_points(home_id, home_lineup)
    away_score = update_points(away_id, away_lineup)
    conn.execute("""
        UPDATE matchups SET home_score=?, away_score=?
        WHERE league_id=? AND week=? AND season=? AND home_id=? AND away_id=?
    """, (home_score, away_score, league_id, week, season, home_id, away_id))
    conn.commit()
    home_name = conn.execute("SELECT username FROM users WHERE id=?", (home_id,)).fetchone()["username"]
    away_name = conn.execute("SELECT username FROM users WHERE id=?", (away_id,)).fetchone()["username"]
    conn.close()
    return render_template("matchup.html",
                           league=league, week=week,
                           home_name=home_name, away_name=away_name,
                           home_lineup=home_lineup, away_lineup=away_lineup,
                           home_score=home_score, away_score=away_score)

@app.route("/api/players")
@login_required
def api_players():
    q = request.args.get("q", "").lower()
    pos = request.args.get("pos", "")
    players = get_players()
    results = []
    for p in players.values():
        if q and q not in p["name"].lower():
            continue
        if pos and p["position"] != pos and not (pos == "FLEX" and p["position"] in ["RB","WR","TE"]):
            continue
        results.append(p)
        if len(results) > 50:
            break
    return jsonify(sorted(results, key=lambda x: x["search_rank"])[:50])

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=True, host="0.0.0.0", port=port)
