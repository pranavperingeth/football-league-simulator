eFootball League Manager

A small website with a database for running eFootball tournaments. Enter the result after each match and the league table updates automatically. Winners and top scoring teams are saved permanently.

Built with Flask and SQLite, in a single file (app.py). There is no database server to install.

Features
Create any number of tournaments, each with its own set of teams
Add a match result (home team, away team, goals) and the league table updates instantly
League table with Pos, Team, P, W, D, L, GF, GA, GD, Pts and the last 5 results (W/D/L)
Top scoring teams ranking, plus cards for the leader, top scoring team and best defence
Match history with the option to delete a wrong result (the table recalculates)
Finish a tournament to save its champion and top scoring team
Reopen a finished tournament if you finished it by mistake
Hall of Fame page with every past winner and all-time team records (titles, top-scorer awards, W/D/L, goals)
Optional admin password, so everyone can view but only you can edit
Requirements
Python 3.8 or newer
Flask
Setup and run
bash
pip install flask
python app.py

Open http://localhost:5000 in your browser.

The database file efootball.db is created automatically in the same folder the first time you run the app.

How to use
On the Tournaments page, enter a name and the teams (one per line, or comma separated), then click Create tournament.
Open the tournament. Under Add match result, choose the home and away team, enter the goals and click Save result.
Repeat after every match. The league table, top scoring teams and stat cards update automatically.
Made a mistake? Click Delete next to the result in the Results list and add it again.
When the league is over, click Finish tournament & save winner. The champion and the top scoring team are stored and appear on the Hall of Fame page.
Table rules
Win = 3 points, draw = 1 point, loss = 0
Teams are ranked by points, then goal difference, then goals scored, then name
Head-to-head is not used as a tiebreaker
The same two teams can play each other more than once (for example in a double round-robin)
The champion is the team in 1st place when you finish the tournament
The top scoring team is the team with the most goals scored (GF)
On the Hall of Fame page, teams are matched across tournaments by name (case-insensitive), so use the same spelling each season
Configuration (optional)

Set these as environment variables before running:

Variable	Purpose	Default
ADMIN_PASSWORD	If set, only logged-in admins can create tournaments and add or delete results. Everyone else can view.	not set (anyone can edit)
SECRET_KEY	Secret used to sign login sessions. Set this to a long random string when using ADMIN_PASSWORD.	a built-in placeholder
EFOOTBALL_DB	Path of the SQLite database file	efootball.db next to app.py
PORT	Port to run on	5000

Example (Linux / macOS):

bash
ADMIN_PASSWORD=mypassword SECRET_KEY=some-long-random-string python app.py

Example (Windows PowerShell):

powershell
$env:ADMIN_PASSWORD="mypassword"; $env:SECRET_KEY="some-long-random-string"; python app.py

When a password is set, an Admin login link appears in the top navigation.

Sharing it
Same Wi-Fi: the app listens on all network interfaces, so friends can open http://<your-computer-ip>:5000. You may need to allow Python through your firewall.
Public link: deploy app.py to a host such as Render or PythonAnywhere. Keep the .db file on persistent storage, otherwise results can be lost when the host restarts. If you use a WSGI server such as gunicorn, point it at app:app.
Always set ADMIN_PASSWORD and SECRET_KEY before putting it on the internet.
Database

SQLite file with three tables:

Table	Columns
tournaments	id, name, status (ongoing / completed), created_at, finished_at, winner_name, winner_points, top_scorer_name, top_scorer_goals
teams	id, tournament_id, name (unique within a tournament)
matches	id, tournament_id, home_id, away_id, home_goals, away_goals, played_at

The league table is calculated from the matches table every time a page loads, so it can never get out of sync with the results.

Backup and reset
Backup: copy efootball.db somewhere safe.
Reset everything: stop the app and delete efootball.db. A new empty one is created on the next run.
Project structure
efootball-league/
├── app.py        # the whole app: routes, database code, HTML templates
├── README.md
└── efootball.db  # created automatically on first run
Routes
Route	Description
/	List of tournaments and the create form
/tournament/<id>	League table, add result form, results, top scorers
/hall-of-fame	Past winners and all-time team records
/login, /logout	Admin login (only active when ADMIN_PASSWORD is set)