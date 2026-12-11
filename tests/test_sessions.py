"""Persistent session credentials and revocation use disposable data."""
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from server_auth import SESSION_SECONDS, ServerAuth


class SessionTests(unittest.TestCase):
    password = 'disposable-session-fixture'

    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        ServerAuth(self.root).set_password(self.password)
        self.auth = ServerAuth(self.root, required=True)

    def login(self, device=''):
        return 'gpt_local_session=' + self.auth.login(self.password, device)

    def test_restart_persists_only_hash_and_updates_last_seen(self):
        with patch('server_auth.time.time', return_value=1000):
            cookie = self.login('Mozilla/5.0 (Macintosh) Chrome/130.0.0.0 Safari/537.36')
        with patch('server_auth.time.time', return_value=1060):
            restarted = ServerAuth(self.root, required=True)
            self.assertTrue(restarted.authenticated(cookie))
            session, = restarted.sessions(cookie)
        self.assertEqual((session['created_at'], session['last_seen'], session['expires_at']),
                         (1000, 1060, 1000 + SESSION_SECONDS))
        self.assertEqual(session['device'], 'Chrome · macOS')
        self.assertTrue(session['current'])
        self.assertNotIn('token_hash', session)
        token = cookie.partition('=')[2].encode()
        for path in self.root.glob('sessions.sqlite3*'):
            self.assertNotIn(token, path.read_bytes())
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_logout_and_password_change_revoke_across_instances(self):
        first, second = self.login(), self.login()
        other = ServerAuth(self.root, required=True)
        other.logout(first)
        self.assertFalse(self.auth.authenticated(first))
        self.assertTrue(other.authenticated(second))
        other.change_password(self.password, 'disposable-new-password', 'disposable-new-password')
        self.assertFalse(self.auth.authenticated(second))
        with sqlite3.connect(self.auth.session_path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 0)

    def test_revoke_one_then_all_others_and_current(self):
        current, tablet, phone = self.login(), self.login('iPad Safari/604'), self.login('iPhone Safari/604')
        tablet_id = next(row['id'] for row in self.auth.sessions(current) if 'iPad' in row['device'])
        self.assertFalse(self.auth.revoke(current, tablet_id))
        self.assertFalse(self.auth.authenticated(tablet))
        self.assertTrue(self.auth.authenticated(phone))
        self.assertFalse(self.auth.revoke(current, others=True))
        self.assertFalse(self.auth.authenticated(phone))
        session, = self.auth.sessions(current)
        self.assertTrue(self.auth.revoke(current, session['id']))
        self.assertFalse(self.auth.authenticated(current))

    def test_expired_sessions_are_pruned_and_logins_are_capped(self):
        with patch('server_auth.time.time', return_value=1000), patch('server_auth.MAX_SESSIONS', 2):
            first, second, third = self.login(), self.login(), self.login()
            self.assertFalse(self.auth.authenticated(first))
            self.assertTrue(self.auth.authenticated(second))
        with patch('server_auth.time.time', return_value=1000 + SESSION_SECONDS):
            self.assertFalse(self.auth.authenticated(third))
        with sqlite3.connect(self.auth.session_path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 0)
