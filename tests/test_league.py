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
        return response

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

    def test_fixture_approval_and_permissions(self):
        self.post(1, '/tournament/new', name='Cup', teams='North, South', result_mode='admin')
        tid, code = self.db.execute('SELECT tournament_id, code FROM league_invites').fetchone()
        path = f'/tournament/{tid}'
        for uid in (2, 3, 4):
            self.post(uid, '/join', code=code)
        fid, home, away = self.db.execute('SELECT id, home_id, away_id FROM fixtures').fetchone()
        for team, uid in [(home, 2), (away, 3)]:
            self.post(1, f'{path}/teams/{team}/assign', manager=uid)
        submit = f'/fixture/{fid}/result'
        score = dict(home_goals=2, away_goals=1)
        self.post(2, submit, 403, **score)
        self.post(1, path + '/limits', result_mode='own')
        self.post(4, submit, 403, **score)
        self.post(5, submit, 404, **score)
        self.post(2, submit, **score)
        first = self.db.execute('SELECT id FROM result_proposals').fetchone()[0]
        self.post(3, submit, proposal_id=first, home_goals=3, away_goals=1)
        second = self.db.execute('SELECT id FROM result_proposals').fetchone()[0]
        self.post(1, f'/proposal/{first}/review', 409, decision='approve')
        self.post(2, f'/proposal/{second}/review', 403, decision='approve')
        self.post(4, path + '/teams', team='West')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM fixtures').fetchone()[0], 3)
        self.assertIn(b'Awaiting approval', self.owner_page(path))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM matches').fetchone()[0], 0)
        self.post(1, f'/proposal/{second}/review', decision='approve')
        self.post(1, f'/proposal/{second}/review', 409, decision='approve')
        mid, = self.db.execute('SELECT id FROM matches').fetchone()
        self.post(2, submit, 403, match_id=mid, **score)
        self.post(1, path + '/limits', result_mode='any')
        for decision in ('reject', 'approve'):
            self.post(4, submit, match_id=mid, **score)
            pid, = self.db.execute('SELECT id FROM result_proposals').fetchone()
            self.assertEqual(self.db.execute('SELECT home_goals FROM matches').fetchone()[0], 3)
            self.post(1, f'/proposal/{pid}/review', decision=decision)
        self.assertEqual(self.db.execute('SELECT id, home_goals, away_goals FROM matches').fetchall(),
                         [(mid, 2, 1)])
        self.post(1, path + '/finish')
        self.post(2, submit, 403, match_id=mid, **score)

    def owner_page(self, path):
        with self.client.session_transaction() as session:
            session['user_id'] = 1
        return self.client.get(path).data

    def play_round(self, stage):
        games = self.db.execute('SELECT id FROM fixtures WHERE stage = ? AND match_id IS NULL', (stage,)).fetchall()
        self.assertTrue(games)
        for fid, in games:
            self.post(1, f'/fixture/{fid}/result', home_goals=0, away_goals=1)

    def test_odd_cup(self):
        self.post(1, '/tournament/new', name='Cup', teams='A,B,C,D,E', format='cup', result_mode='any')
        tid, code = self.db.execute('SELECT tournament_id, code FROM league_invites').fetchone()
        path = f'/tournament/{tid}'
        self.post(2, '/join', code=code)
        fid, = self.db.execute('SELECT id FROM fixtures LIMIT 1').fetchone()
        route = f'/fixture/{fid}/result'
        self.post(1, route, home_goals=1, away_goals=1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM matches').fetchone()[0], 0)
        self.post(2, route, home_goals=1, away_goals=0)
        pid, = self.db.execute('SELECT id FROM result_proposals').fetchone()
        self.post(1, f'/proposal/{pid}/review', decision='approve')
        self.post(1, path + '/finish', 409)
        self.play_round(1)
        self.post(1, '/match/1/delete', 409)
        self.play_round(2)
        self.play_round(3)
        self.assertEqual(self.db.execute('SELECT COUNT(DISTINCT team_id) FROM cup_byes').fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM matches').fetchone()[0], 4)
        self.post(1, path + '/finish')
        winner = self.db.execute('SELECT name FROM teams WHERE id=(SELECT away_id FROM fixtures WHERE stage=3)').fetchone()[0]
        self.assertEqual(self.db.execute('SELECT winner_name FROM tournaments').fetchone()[0], winner)

    def test_playoffs(self):
        self.post(1, '/tournament/new', name='Playoffs', teams='A,B,C,D,E', format='playoff', qualifiers=4)
        path = '/tournament/1'
        self.post(1, path + '/playoffs', 409)
        self.play_round(0)
        with app.app.app_context():
            table, _ = app.compute_table(app.get_db(), 1)
        self.post(1, path + '/playoffs')
        self.post(1, path + '/playoffs', 409)
        first = self.db.execute('SELECT home_id, away_id FROM fixtures WHERE stage=1 ORDER BY id').fetchall()
        self.assertEqual(first, [(table[0]['id'], table[3]['id']), (table[1]['id'], table[2]['id'])])
        self.play_round(1)
        self.play_round(2)
        with app.app.app_context():
            self.assertEqual(app.compute_table(app.get_db(), 1, league_only=True)[0], table)
        self.post(1, path + '/finish')
        self.assertEqual(self.db.execute('SELECT winner_name FROM tournaments').fetchone()[0], table[2]['name'])

    def test_qualifiers_only_for_playoffs(self):
        page = self.owner_page('/tournament/new')
        self.assertIn(b'id="qualifier-settings" hidden', page)
        self.assertIn(b'name="qualifiers" disabled', page)
        for mode in ('league', 'cup'):
            self.post(1, '/tournament/new', name='Two', format=mode, qualifiers=99, max_teams=2)
        self.post(1, '/tournament/new', 400, name='Playoffs', format='playoff', qualifiers=3, max_teams=2)
        self.assertEqual(self.db.execute('SELECT format FROM tournaments ORDER BY id').fetchall(),
                         [('league',), ('cup',)])

    def test_delete_only_selected_league(self):
        self.post(1, '/tournament/new', name='Cup', teams='A,B,C,D,E', format='cup', result_mode='any')
        tid, code = self.db.execute('SELECT tournament_id, code FROM league_invites').fetchone()
        path = f'/tournament/{tid}/delete'
        self.post(2, '/join', code=code)
        self.post(1, '/fixture/1/result', home_goals=3, away_goals=2)
        self.post(2, '/fixture/2/result', home_goals=0, away_goals=2)
        self.post(2, path, 403, confirm=tid)
        self.assertNotIn(b'Delete league', self.client.get('/').data)
        self.post(1, '/tournament/new', name='Keep me', teams='A,B')
        self.assertIn(path.encode(), self.owner_page('/'))
        self.assertIn(b'Permanently delete league', self.owner_page(path))
        self.post(1, path, confirm=tid + 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM tournaments').fetchone()[0], 2)
        self.post(1, path, confirm=tid)
        self.assertEqual(self.db.execute('SELECT name FROM tournaments').fetchall(), [('Keep me',)])
        for table in ('teams', 'fixtures', 'matches', 'league_invites', 'league_memberships', 'cup_byes'):
            self.assertIsNone(self.db.execute(f'SELECT 1 FROM {table} WHERE tournament_id=?', (tid,)).fetchone())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM result_proposals').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM users').fetchone()[0], 5)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_reclaim_storage(self):
        self.db.execute('PRAGMA auto_vacuum = NONE')
        self.db.execute('VACUUM')
        result = app.app.test_cli_runner().invoke(args=['compact-db'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.db.execute('PRAGMA auto_vacuum').fetchone()[0], 1)
        self.post(1, '/tournament/new', name='Large', max_teams=32, teams=','.join(map(str, range(32))))
        before = os.path.getsize(app.DB_PATH)
        self.post(1, '/tournament/1/delete', confirm=1)
        self.assertLess(os.path.getsize(app.DB_PATH), before)

    def test_eight_team_playoff_seeding_and_adjustable_qualifiers(self):
        # Playoff league with fewer teams than qualifiers can adjust qualifiers before starting knockouts.
        self.post(1, '/tournament/new', name='Small', teams='X,Y,Z', format='playoff', qualifiers=4, max_teams=6)
        self.play_round(0)
        self.post(1, '/tournament/1/playoffs', 409)
        self.post(1, '/tournament/1/limits', max_teams=6, qualifiers=2)
        self.assertEqual(self.db.execute('SELECT qualifiers FROM tournaments WHERE id=1').fetchone()[0], 2)
        self.post(1, '/tournament/1/playoffs')
        # Once knockouts begin, qualifiers cannot be changed.
        self.post(1, '/tournament/1/limits', max_teams=6, qualifiers=4)
        self.assertEqual(self.db.execute('SELECT qualifiers FROM tournaments WHERE id=1').fetchone()[0], 2)

        # 8-team bracket keeps #1 and #2 on opposite halves so they meet in the Final.
        self.post(1, '/tournament/new', name='Eight', teams='T1,T2,T3,T4,T5,T6,T7,T8',
                  format='playoff', qualifiers=8, max_teams=8)
        teams = {name: tid for tid, name in self.db.execute('SELECT id, name FROM teams WHERE tournament_id=2')}
        order = {teams[f'T{i}']: i for i in range(1, 9)}
        for fid, home, away in self.db.execute(
            'SELECT id, home_id, away_id FROM fixtures WHERE tournament_id=2'
        ).fetchall():
            hg, ag = (2, 0) if order[home] < order[away] else (0, 2)
            self.post(1, f'/fixture/{fid}/result', home_goals=hg, away_goals=ag)
        self.post(1, '/tournament/2/playoffs')
        qf = self.db.execute(
            'SELECT home_id, away_id FROM fixtures WHERE tournament_id=2 AND stage=1 ORDER BY id'
        ).fetchall()
        self.assertEqual([(order[h], order[a]) for h, a in qf], [(1, 8), (4, 5), (2, 7), (3, 6)])
        for fid, in self.db.execute(
            'SELECT id FROM fixtures WHERE tournament_id=2 AND stage=1 ORDER BY id'
        ).fetchall():
            self.post(1, f'/fixture/{fid}/result', home_goals=2, away_goals=0)
        sf = self.db.execute(
            'SELECT home_id, away_id FROM fixtures WHERE tournament_id=2 AND stage=2 ORDER BY id'
        ).fetchall()
        self.assertEqual([(order[h], order[a]) for h, a in sf], [(1, 4), (2, 3)])
        for fid, in self.db.execute(
            'SELECT id FROM fixtures WHERE tournament_id=2 AND stage=2 ORDER BY id'
        ).fetchall():
            self.post(1, f'/fixture/{fid}/result', home_goals=2, away_goals=0)
        final = self.db.execute(
            'SELECT home_id, away_id FROM fixtures WHERE tournament_id=2 AND stage=3 ORDER BY id'
        ).fetchall()
        self.assertEqual([(order[h], order[a]) for h, a in final], [(1, 2)])
        page = self.owner_page('/tournament/2')
        self.assertIn(b'Quarter-finals', page)
        self.assertIn(b'Semi-finals', page)
        self.assertIn(b'Final', page)

    def test_knockout_validation_order_and_edit_draw(self):
        self.post(1, '/tournament/new', name='Final Only', teams='Alpha,Beta', format='cup')
        fid, = self.db.execute('SELECT id FROM fixtures').fetchone()
        resp = self.post(1, f'/fixture/{fid}/result', home_goals='', away_goals='')
        body = resp.get_data(as_text=True)
        self.assertIn('role="alert">Goals must be whole numbers between 0 and 99.<', body)
        self.assertNotIn('role="alert">Knockouts need a winner.', body)
        self.post(1, f'/fixture/{fid}/result', home_goals=2, away_goals=1)
        mid, = self.db.execute('SELECT id FROM matches').fetchone()
        edit_resp = self.post(1, f'/match/{mid}/edit', home_goals=1, away_goals=1)
        self.assertIn('role="alert">Knockouts need a winner.', edit_resp.get_data(as_text=True))
        self.assertEqual(self.db.execute('SELECT home_goals, away_goals FROM matches WHERE id=?', (mid,)).fetchone(),
                         (2, 1))

    def test_hall_of_fame_tiebreaker_and_user_isolation(self):
        self.post(1, '/tournament/new', name='Public1', teams='Zebra,Alpha')
        fid1, = self.db.execute('SELECT id FROM fixtures WHERE tournament_id=1').fetchone()
        self.post(1, f'/fixture/{fid1}/result', home_goals=3, away_goals=3)
        self.post(2, '/tournament/new', name='Private2', teams='SecretFC,HiddenFC')
        fid2, = self.db.execute('SELECT id FROM fixtures WHERE tournament_id=2').fetchone()
        self.post(2, f'/fixture/{fid2}/result', home_goals=10, away_goals=0)
        hall = self.owner_page('/hall-of-fame').decode()
        self.assertNotIn('SecretFC', hall)
        self.assertIn('Most goals all-time', hall)
        idx = hall.index('Most goals all-time')
        self.assertIn('Alpha', hall[idx:idx + 140])
        h2h = self.owner_page('/head-to-head?a=alpha&b=zebra').decode()
        self.assertNotIn('SecretFC', h2h)
        self.assertIn('1 meeting', h2h)
        self.assertIn('3 goals', h2h)

    def test_auth_csrf_and_login_rate_limiting(self):
        # Missing CSRF token is rejected with 400.
        self.assertEqual(self.client.post('/logout').status_code, 400)
        with self.client.session_transaction() as session:
            session['_csrf'] = 'tok'
        resp = self.client.post('/register', data=dict(
            _csrf='tok', name='Alice', email='alice@example.org', password='correct-horse-battery'
        ), follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        # Successful logins do not exhaust the failed-attempt rate limit.
        for _ in range(16):
            with self.client.session_transaction() as session:
                session.clear()
                session['_csrf'] = 'tok'
            login_resp = self.client.post('/login', data=dict(
                _csrf='tok', email='alice@example.org', password='correct-horse-battery'
            ))
            self.assertEqual(login_resp.status_code, 302)
        # 15 failed attempts are allowed; the 16th is rate-limited with 429.
        for attempt in range(16):
            with self.client.session_transaction() as session:
                session.clear()
                session['_csrf'] = 'tok'
            fail_resp = self.client.post('/login', data=dict(
                _csrf='tok', email='alice@example.org', password='wrong-password-123'
            ))
            self.assertEqual(fail_resp.status_code, 429 if attempt == 15 else 400)

    def test_delete_match_respects_cleared_fixtures_and_sanitize_stats(self):
        self.post(1, '/tournament/new', name='Manual', teams='North,South')
        self.post(1, '/tournament/1/fixtures/clear')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM fixtures').fetchone()[0], 0)
        teams = [r[0] for r in self.db.execute('SELECT id FROM teams ORDER BY id')]
        self.post(1, '/tournament/1/match', home_id=teams[0], away_id=teams[1],
                  home_goals=2, away_goals=1, stats_json='{"passes":[250,180],"unknown":[1,2]}')
        mid, stats = self.db.execute('SELECT id, stats_json FROM matches').fetchone()
        self.assertEqual(stats, '{"passes": [250.0, 180.0]}')
        self.post(1, f'/match/{mid}/delete')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM fixtures').fetchone()[0], 0)
        self.assertIsNone(app.sanitize_stats('{"possession":["NaN",50]}'))
        self.assertIsNone(app.sanitize_stats('{"possession":["Infinity",50]}'))
        self.assertIsNone(app.sanitize_stats('{"shots":[-1,5]}'))
        self.assertIsNone(app.sanitize_stats('{"passes":[1000,50]}'))
        self.assertIsNone(app.sanitize_stats('not-json'))
        indexes = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue({'matches_by_league', 'fixtures_by_league', 'fixtures_by_match'}.issubset(indexes))

    def test_seo_routes_and_metadata(self):
        with patch.dict(os.environ, SITE_URL='https://leaguesim.pythonanywhere.com',
                        GOOGLE_SITE_VERIFICATION='verify-token-123'):
            robots = self.client.get('/robots.txt')
            self.assertEqual(robots.status_code, 200)
            self.assertIn('Sitemap: https://leaguesim.pythonanywhere.com/sitemap.xml', robots.get_data(as_text=True))
            self.assertIn('Disallow: /tournament/', robots.get_data(as_text=True))

            sitemap = self.client.get('/sitemap.xml')
            self.assertEqual(sitemap.status_code, 200)
            self.assertIn('<loc>https://leaguesim.pythonanywhere.com/</loc>', sitemap.get_data(as_text=True))

            verify = self.client.get('/googled53d6ddd03338920.html')
            self.assertEqual(verify.status_code, 200)
            self.assertEqual(verify.get_data(as_text=True), 'google-site-verification: googled53d6ddd03338920.html')

            landing = self.client.get('/').get_data(as_text=True)
            self.assertIn('<meta name="robots" content="index, follow">', landing)
            self.assertIn('<link rel="canonical" href="https://leaguesim.pythonanywhere.com/">', landing)
            self.assertIn('<meta name="google-site-verification" content="verify-token-123">', landing)
            self.assertIn('"@type": "WebApplication"', landing)

            login_page = self.client.get('/login').get_data(as_text=True)
            self.assertIn('<meta name="robots" content="noindex, nofollow">', login_page)
            dash = self.owner_page('/').decode()
            self.assertIn('<meta name="robots" content="noindex, nofollow">', dash)
