import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

sandbox = tempfile.TemporaryDirectory()
with patch.dict(os.environ, EFOOTBALL_DB=os.path.join(sandbox.name, "test.db")):
    import app


class LeagueTest(unittest.TestCase):
    def setUp(self):
        database = patch.object(app, 'DB_PATH', os.path.join(sandbox.name, self.id() + '.db'))
        database.start()
        self.addCleanup(database.stop)
        app.init_db()
        app.app.testing = True
        self.client = app.app.test_client()
        self.db = sqlite3.connect(app.DB_PATH)
        self.addCleanup(self.db.close)
        self.db.executemany("INSERT INTO users VALUES (?, 'Player', ?, 'hash')",
                            [(i, f'p{i}@example.org') for i in range(1, 6)])
        self.db.commit()

    def post(self, uid, path, status=200, **fields):
        with self.client.session_transaction() as session:
            session.update(user_id=uid, _csrf='token')
        response = self.client.post(path, data=dict(_csrf='token', **fields), follow_redirects=True)
        self.assertEqual(response.status_code, status, response.get_data(as_text=True)[-500:])

    def test_registration_and_results(self):
        self.post(1, '/tournament/new', name='Five', max_members=3, max_teams=3)
        tid, code = self.db.execute('SELECT tournament_id, code FROM league_invites').fetchone()
        path = f'/tournament/{tid}'
        self.post(1, path + '/teams', team='North')
        self.post(2, '/join', code=code, team='South')
        fid, = self.db.execute('SELECT id FROM fixtures').fetchone()
        self.post(1, f'/fixture/{fid}/result', home_goals=3, away_goals=1)
        history = 'SELECT * FROM fixtures JOIN matches ON match_id = matches.id'
        played = self.db.execute(history).fetchall()
        self.assertEqual(len(played), 1)
        self.post(3, '/join', 400, code=code, team='SOUTH')
        self.post(3, '/join', code=code)
        self.post(3, path + '/teams', team='West')
        self.post(4, '/join', 400, code=code)
        self.post(2, path + '/limits', 403, max_teams=4)
        self.post(1, path + '/limits', max_teams=3, max_members=4)
        self.post(4, '/join', 400, code=code, team='East')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM league_memberships').fetchone()[0], 3)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM fixtures').fetchone()[0], 3)
        team, = self.db.execute('SELECT id FROM teams WHERE manager_id=2').fetchone()
        self.post(3, path + f'/teams/{team}/remove', 403)
        self.post(1, path + f'/teams/{team}/remove')
        self.post(2, '/join', 403, code=code)
        self.post(4, '/join', code=code, team='East')
        self.assertEqual(self.db.execute(history).fetchall(), played)
        pending = self.db.execute('SELECT home_id, away_id FROM fixtures WHERE match_id IS NULL').fetchall()
        self.assertEqual(len(pending), 3)
        self.assertEqual(len(set(map(frozenset, pending))), 3)
        self.assertTrue(all(team not in pair for pair in pending))
        with app.app.app_context():
            table, _ = app.compute_table(app.get_db(), tid)
            self.assertEqual(sum(row['p'] for row in table), 1)

    def test_google_link(self):
        google = Mock()
        google.authorize_access_token.return_value = dict(userinfo=dict(
            sub='google-id', email='p1@example.org', email_verified=True))
        with patch.object(app, 'google_client', google):
            self.assertIn(b'/auth/google', self.client.get('/login').data)
            with self.client.session_transaction() as session:
                session.update(user_id=1, google_link_user=1)
            self.client.get('/auth/google/callback')
            with self.client.session_transaction() as session:
                session.clear()
            self.client.get('/auth/google/callback')
            with self.client.session_transaction() as session:
                self.assertEqual(session['user_id'], 1)
