# Matchday · eFootball League Manager

Matchday uses Flask, Jinja, SQLite, and plain CSS and JavaScript. Each account has a dashboard for the leagues it owns or joins. Create a league with at least two teams, then open **Invite players** on the league page to copy its join code. Friends can sign in, choose **Join with a code**, and enter the code to add that league to their dashboard.

Owners manage fixtures, add and correct results, and finish or reopen leagues. Members can read standings, fixtures, and results. Replacing a join code disables the old code and keeps current members enrolled. The Hall of Fame and Head to Head only use leagues the signed-in account can access.

The table awards three points for a win and one for a draw. Ties are broken by goal difference, goals scored, then team name. Manual score entry works without an external service. The optional screenshot scanner downloads its OCR engine in the browser and processes the image there.

## Run locally

Use Python 3.10 or later.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:8080` and create an account. Accounts can use email and password or Google sign-in when Google is configured. The app does not send email verification or password-reset messages.

| Variable | Purpose |
| --- | --- |
| `EFOOTBALL_DB` | SQLite path. Defaults to `efootball.db` next to `app.py`. |
| `SECRET_KEY` | Random session-signing secret. Set a stable value to keep sessions across restarts. Local runs without a key generate one in memory. |
| `EFOOTBALL_SECURE_COOKIES` | Set to `1` for HTTPS deployments. Requires a `SECRET_KEY` of at least 32 characters. |
| `EFOOTBALL_PYTHONANYWHERE` | Set to `1` only behind the PythonAnywhere load balancer, which sets the [client IP header](https://help.pythonanywhere.com/pages/WebAppClientIPAddresses/). |
| `PORT` | Local development port. Defaults to `8080`. |

## Enable Google sign-in

Create a **Web application** OAuth client in [Google Cloud](https://console.cloud.google.com/auth/clients) and configure its consent screen. Add the exact callback URL under **Authorized redirect URIs**. For PythonAnywhere, use `https://YOUR_USERNAME.pythonanywhere.com/auth/google/callback` with your actual host. For local development on the default port, use `http://127.0.0.1:8080/auth/google/callback` and open the site at that same host and port.

Set these environment variables before importing or running the app. On PythonAnywhere, add them to the WSGI file above `from app import app as application` and reload.

| Variable | Purpose |
| --- | --- |
| `GOOGLE_CLIENT_ID` | OAuth client ID from Google Cloud. |
| `GOOGLE_CLIENT_SECRET` | OAuth client secret. Keep it in your private configuration. |
| `GOOGLE_REDIRECT_URI` | Exact callback URL registered in Google Cloud. |

If the consent screen is in Testing, add the Google accounts you intend to use as test users. Existing password users can sign in and choose **Connect Google** from the account menu to link the same verified email address and keep their leagues. [Google OpenID Connect documentation](https://developers.google.com/identity/openid-connect/openid-connect)

## Bring your existing leagues across

Keep a backup of your existing SQLite file. Start the updated app against the same database. The app adds the account tables automatically and keeps the existing leagues, teams, fixtures, and scores. Imported leagues stay private until you assign each one to a registered account.

After the intended owner registers and you confirm their account, run the following from the project directory using the same database path as the web app. Change the example email to the owner's account email. League 1 is BIGD in the bundled database.

```bash
sqlite3 /absolute/path/to/efootball.db 'SELECT id, name FROM tournaments;'
EFOOTBALL_DB=/absolute/path/to/efootball.db python -m flask --app app assign-league 1 owner@example.com
```

The assigned league appears on the owner's dashboard with a new join code.

To reserve an imported league for a Gmail account before its owner signs in, add `--google-only` to the assignment command. This creates an account that activates only after Google verifies the assigned email. The invitation code is created on first Google sign-in. The bundled database already reserves BIGD. If deploying from a separate copy of the database that predates the assignment, repeat the reservation on that copy.

## Deploy on PythonAnywhere

Follow the [PythonAnywhere guide for existing Flask apps](https://help.pythonanywhere.com/pages/Flask/). Upload the project including `templates/` and `static/` to `/home/YOUR_USERNAME/efootball-laegue`. Pick a supported Python version and match it in the Bash console and the Web tab. For example, with Python 3.13:

```bash
cd ~/efootball-laegue
mkvirtualenv --python=/usr/bin/python3.13 matchday
python -m pip install -r requirements.txt
python -c 'import secrets; print(secrets.token_hex(32))'
mkdir -p ~/matchday-data
```

If you are carrying over results, place your backed-up database at `~/matchday-data/efootball.db` before the first reload. Keep that database outside the code directory so later uploads cannot overwrite it.

In the **Web** tab, add a web app using **Manual configuration** and set the virtualenv to `/home/YOUR_USERNAME/.virtualenvs/matchday`. Replace the contents of the WSGI configuration file linked there with the following, substituting your username and the generated secret. Keep the WSGI file and its secret out of version control.

```python
import os
import sys

sys.path.insert(0, "/home/YOUR_USERNAME/efootball-laegue")
os.environ["EFOOTBALL_DB"] = "/home/YOUR_USERNAME/matchday-data/efootball.db"
os.environ["SECRET_KEY"] = "paste-the-generated-secret-here"
os.environ["EFOOTBALL_SECURE_COOKIES"] = "1"
os.environ["EFOOTBALL_PYTHONANYWHERE"] = "1"

from app import app as application
```

Enable [Force HTTPS](https://help.pythonanywhere.com/pages/ForcingHTTPS/) and reload the site. Flask serves the static assets through WSGI. You can also map `/static/` to the project's `static/` folder in the Web tab.
