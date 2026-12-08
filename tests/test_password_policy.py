import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import desktop
from provider import APIError
from server_auth import PASSWORD_MINIMUM_ENV, ServerAuth, minimum_password_length


class PasswordPolicyTests(unittest.TestCase):
    def test_default_rejects_eleven_characters_and_accepts_twelve(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ):
            os.environ.pop(PASSWORD_MINIMUM_ENV, None)
            auth = ServerAuth(Path(directory))
            self.assertEqual(auth.min_password_length, 12)
            with self.assertRaises(APIError):
                auth.set_password('a' * 11)
            auth.set_password('a' * 12)
            self.assertTrue(ServerAuth(Path(directory), required=True).login('a' * 12))

    def test_setting_applies_to_setup_and_rotation_but_not_existing_login(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(os.environ, {PASSWORD_MINIMUM_ENV: '8'}):
                with self.assertRaises(APIError):
                    ServerAuth(root).set_password('a' * 7)
                ServerAuth(root).set_password('a' * 8)
                auth = ServerAuth(root, required=True)
                with self.assertRaises(APIError):
                    auth.change_password('a' * 8, 'b' * 7, 'b' * 7)
                self.assertTrue(auth.login('a' * 8))
                auth.change_password('a' * 8, 'b' * 8, 'b' * 8)
            with patch.dict(os.environ, {PASSWORD_MINIMUM_ENV: '12'}):
                self.assertTrue(ServerAuth(root, required=True).login('b' * 8))

    def test_configuration_rejects_invalid_values_and_allows_upper_bound(self):
        for value in ('', '7', '1025', '8.5', '1_024'):
            with self.subTest(value=value), patch.dict(os.environ, {PASSWORD_MINIMUM_ENV: value}):
                with self.assertRaisesRegex(APIError, PASSWORD_MINIMUM_ENV):
                    minimum_password_length()
        with TemporaryDirectory() as directory, patch.dict(os.environ, {PASSWORD_MINIMUM_ENV: '1024'}):
            auth = ServerAuth(Path(directory))
            with self.assertRaises(APIError):
                auth.set_password('a' * 1023)
            auth.set_password('a' * 1024)
            with self.assertRaises(APIError):
                auth.set_password('a' * 1025)

    def test_reset_cli_uses_configured_prompt_and_accepts_eight_characters(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {PASSWORD_MINIMUM_ENV: '8'}):
            with patch('desktop.getpass.getpass', side_effect=['a' * 8, 'a' * 8]) as prompt:
                self.assertEqual(desktop.main(['--data-dir', directory, '--set-password']), 0)
            self.assertIn('8+ characters', prompt.call_args_list[0].args[0])
            self.assertTrue(ServerAuth(Path(directory), required=True).login('a' * 8))
