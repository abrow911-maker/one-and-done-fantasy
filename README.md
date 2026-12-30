# One-and-Done Fantasy Football App

A simple web app for friends (up to 10) to play weekly head-to-head one-and-done fantasy football.

## Features
- No draft: pick any players each week
- Once used, a player is gone for the rest of the season
- Roster: QB, 2 RB, 2 WR, TE, 2 FLEX (RB/WR/TE), DEF
- Weekly H2H matchups
- **Per-player hidden lineups**: Both your players and your opponent's stay hidden until *that player's individual game* kicks off. A Thursday night player is revealed Thursday at kickoff; the rest of the roster remains hidden until their own games start.
- Each roster slot stays editable until the selected player's game starts, so you can make last-minute changes right up to kickoff.
- Once a player's game starts, that player is locked in and marked as used for the season.
- Scoring from Sleeper API (std / half-PPR / PPR)
- Player list from Sleeper (with injury status)
- **Weekly projections** from Sleeper shown in the lineup setter
- **Trending adds** (last 24h) displayed for context

## Local Setup
1. Python 3.8+
2. `pip install -r requirements.txt`
3. `python app.py`
4. Open http://localhost:5000
5. Register, create a league, share the league URL so friends can join, generate matchups, set lineups.

## Deploy to Render (recommended)
1. Push this folder to a GitHub repo.
2. On [render.com](https://render.com) create a new **Web Service**.
3. Connect the repo.
4. Settings:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn app:app --bind 0.0.0.0:$PORT` (or just leave blank if Procfile is present)
   - **Environment Variables**:
     - `SECRET_KEY` = a long random string (required for sessions)
5. Deploy.

### Important notes for Render
- The free tier uses an ephemeral filesystem. The SQLite database (`fantasy.db`) **will reset** on every redeploy or service restart. Fine for testing; for a real season use a paid plan with a persistent disk, or switch the DB to Render Postgres.
- Set `SECRET_KEY` in the environment or sessions will be insecure/invalidated.
- The app auto-detects the current NFL week/season from the Sleeper API.

## Notes
- Stats update when you view a matchup after games start (pulls from Sleeper).
- Players are marked used only after their individual game kicks off.
- Current season/week auto-detected from Sleeper.

Enjoy the strategy of saving your studs for the right week!
