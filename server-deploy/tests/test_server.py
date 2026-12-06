"""服务器管理、认证与生命周期回归；不调用真实网站。"""
import base64
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from flask import Flask
from server_manager import Runtime, create_app
from server_api import configure_api, LinuxWorker


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = 'test-api-key-' + 'a' * 32
        self.runtime = Runtime(self.root, self.key)
        self.app = create_app(self.runtime, 'admin', 'test-password-123456789')
        self.client = self.app.test_client()
        self.headers = {'Authorization': 'Basic ' + base64.b64encode(b'admin:test-password-123456789').decode()}
        page = self.client.get('/', headers=self.headers)
        self.csrf = json.loads(re.search(r'const csrf=("[^"]+");', page.text).group(1))
        self.post_headers = {**self.headers, 'X-CSRF-Token': self.csrf}

    def post(self, path, data=None):
        return self.client.post(path, json=data or {}, headers=self.post_headers)

    def add_account(self, email='a@example.com'):
        result = self.post('/manage/accounts', {'email': email, 'password': 'account-secret'})
        self.assertEqual(result.status_code, 200)
        return self.runtime.store.accounts()[-1]

    def test_auth_and_csrf_are_required(self):
        self.assertEqual(self.client.get('/manage/status').status_code, 401)
        self.assertEqual(self.client.get('/auth').status_code, 401)
        self.assertEqual(self.client.get('/healthz').status_code, 200)
        self.assertEqual(self.client.post('/manage/accounts', json={}, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get('/auth', headers=self.headers).status_code, 204)

    def test_account_three_browsers_and_no_password_in_status(self):
        account = self.add_account()
        self.assertEqual(account['ports'], [9222, 9223, 9224])
        status = self.client.get('/manage/status', headers=self.headers)
        self.assertNotIn('account-secret', status.text)
        self.assertNotIn(self.key, status.text)

    def test_cookie_only_account_is_saved_without_exposing_cookie(self):
        cookie = 'VK=private-session-value'
        result = self.post('/manage/accounts', {'cookie': cookie})
        self.assertEqual(result.status_code, 200)
        account = self.runtime.store.accounts()[0]
        self.assertTrue(account['cookie_set'])
        self.assertEqual(account['email'], '')
        self.assertEqual(self.runtime.store.read().get('channel:account_1', 'cookie'), cookie)
        status = self.client.get('/manage/status', headers=self.headers)
        self.assertNotIn(cookie, status.text)

    def test_invalid_cookie_format_is_rejected(self):
        result = self.post('/manage/accounts', {'cookie': 'session=not-a-vk-cookie'})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.runtime.store.accounts(), [])

    def test_cookie_injection_sets_site_cookie_and_marks_it_applied(self):
        worker = object.__new__(LinuxWorker)
        worker.channel_id = 'cookie-test'
        worker.cookie = 'VK=private-session-value; other=second-value'
        worker.cookie_applied = False
        worker.page = Mock()
        worker.page.run_cdp.return_value = {'success': True}

        worker._apply_login_cookie()

        self.assertEqual(worker.page.run_cdp.call_count, 2)
        self.assertEqual(worker.page.run_cdp.call_args_list[0].args[0], 'Network.setCookie')
        self.assertEqual(worker.page.run_cdp.call_args_list[0].kwargs['name'], 'VK')
        self.assertEqual(worker.page.run_cdp.call_args_list[0].kwargs['value'], 'private-session-value')
        self.assertEqual(worker.page.run_cdp.call_args_list[0].kwargs['url'], 'https://vectorizer.ai/')
        self.assertTrue(worker.cookie_applied)

    def test_runtime_validation_accepts_cookie_only_account(self):
        self.runtime.store.save_account('', account_id=None, enabled=True, cookie='VK=session-value')
        self.runtime.validate()

    def test_duplicate_account_is_rejected(self):
        self.add_account()
        result = self.post('/manage/accounts', {'email': 'A@example.com', 'password': 'new'})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(len(self.runtime.store.accounts()), 1)

    def test_edit_during_running_is_rejected(self):
        self.runtime.desired = True
        self.assertEqual(self.post('/manage/accounts', {'email': 'a@example.com', 'password': 'x'}).status_code, 400)

    def test_manual_browser_must_stop_before_editing(self):
        self.runtime.browsers[('demo', 9222)] = Mock(poll=Mock(return_value=None))
        with self.assertRaises(ValueError):
            self.runtime.require_stopped()

    def test_fused_account_reset_preserves_task_files(self):
        from account_pool import AccountHealth
        account = self.add_account()
        self.runtime.store.save_account('b@example.com', 'test-only')
        health = AccountHealth(self.root / 'account_health.sqlite3')
        health.trip(account['key'], 'login failed')
        self.assertTrue(self.runtime.store.accounts()[0]['circuit_open'])
        self.assertEqual(self.post('/manage/accounts/' + account['id'] + '/reset').status_code, 200)
        self.assertFalse(self.runtime.store.accounts()[0]['circuit_open'])

    def test_stop_drains_and_does_not_kill_active_task(self):
        process = Mock(poll=Mock(return_value=None))
        self.runtime.api = process
        self.runtime.desired = True
        with patch.object(self.runtime, 'local', return_value={'data': {'queue_size': 1, 'processing_tasks': 2}}), patch.object(self.runtime, 'terminate') as terminate:
            result = self.post('/manage/service/stop')
        self.assertEqual(result.status_code, 400)
        self.assertTrue((self.root / 'paused').exists())
        self.assertTrue(self.runtime.desired)
        terminate.assert_not_called()

    def test_start_persists_intent_and_clears_pause(self):
        self.add_account()
        (self.root / 'paused').touch()
        self.assertEqual(self.post('/manage/service/start').status_code, 200)
        self.assertTrue(Runtime(self.root, self.key).desired)
        self.assertFalse((self.root / 'paused').exists())

    def test_idle_stop_closes_owned_processes_only(self):
        process = Mock(poll=Mock(return_value=None))
        self.runtime.api = process
        browser = Mock()
        self.runtime.browsers[('demo', 9222)] = browser
        with patch.object(self.runtime, 'local', return_value={'data': {'queue_size': 0, 'processing_tasks': 0}}), patch.object(self.runtime, 'terminate') as terminate:
            self.assertEqual(self.post('/manage/service/stop').status_code, 200)
            self.assertEqual([c.args[0] for c in terminate.call_args_list], [process, browser])
        self.assertFalse(Runtime(self.root, self.key).desired)

    def test_private_oss_configuration_preserves_secrets_without_echoing(self):
        data = {'enabled': True, 'endpoint': 'https://oss-cn-guangzhou.aliyuncs.com', 'bucket_name': 'test-bucket',
                'public_base_url': '', 'signed_url_expiration': 3600, 'allowed_input_hosts': 'assets.example.com',
                'access_key_id': 'test-access', 'access_key_secret': 'test-storage-secret'}
        self.assertEqual(self.post('/manage/oss', data).status_code, 200)
        data.update(access_key_id='', access_key_secret='')
        self.assertEqual(self.post('/manage/oss', data).status_code, 200)
        self.assertEqual(self.runtime.store.read().get('oss', 'access_key_secret'), 'test-storage-secret')
        result = self.client.get('/manage/oss', headers=self.headers)
        self.assertNotIn('test-storage-secret', result.text)
        self.assertTrue(result.json['credentials_set'])

    def test_invalid_oss_never_overwrites_good_configuration(self):
        before = self.runtime.store.path.read_bytes()
        result = self.post('/manage/oss', {'enabled': True, 'endpoint': 'http://invalid'})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.runtime.store.path.read_bytes(), before)

    def test_log_path_traversal_is_rejected(self):
        result = self.client.get('/manage/logs?name=../config.ini', headers=self.headers)
        self.assertEqual(result.status_code, 400)

    def test_browser_restart_requires_internal_bearer(self):
        self.assertEqual(self.post('/internal/browser/restart').status_code, 401)
        with patch.object(self.runtime, 'restart_browser') as restart:
            result = self.client.post('/internal/browser/restart', json={'account_key': 'demo', 'port': 9222}, headers={'Authorization': 'Bearer ' + self.key})
            self.assertEqual(result.status_code, 200)
            restart.assert_called_once_with('demo', 9222)

    def test_browser_profiles_are_distinct_and_fused_accounts_skip_autostart(self):
        from account_pool import AccountHealth
        first = self.add_account()
        second = self.add_account('b@example.com')
        health = AccountHealth(self.root / 'account_health.sqlite3')
        health.trip(first['key'], 'failed')
        with patch.object(self.runtime, 'spawn', side_effect=lambda *args: Mock(poll=Mock(return_value=None))) as spawn:
            self.runtime.open_browsers()
            self.assertEqual(spawn.call_count, 3)
            commands = [call.args[0] for call in spawn.call_args_list]
            profiles = [next(a for a in command if a.startswith('--user-data-dir=')) for command in commands]
            self.assertEqual(len(set(profiles)), 3)
            self.assertTrue(all(second['key'] in path for path in profiles))
            self.runtime.open_browsers()
            self.assertEqual(spawn.call_count, 3)

    def test_browser_restart_rejects_foreign_port(self):
        account = self.add_account()
        with patch.object(self.runtime, 'terminate') as terminate:
            with self.assertRaises(ValueError):
                self.runtime.restart_browser(account['key'], 5555)
            terminate.assert_not_called()

    def test_linux_worker_connects_existing_browser_only(self):
        worker = object.__new__(LinuxWorker)
        worker.browser_port = 9222
        worker.temp_folder = str(self.root)
        worker.timeout = 30
        with patch('server_api.service.ChromiumPage') as page, patch.object(worker, '_set_browser_download_path'):
            worker._init_browser()
            options = page.call_args.args[0]
            self.assertTrue(options.is_existing_only)


class APITests(unittest.TestCase):
    def test_status_tracks_inflight_downloads_during_drain(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Flask(__name__)
            configure_api(app, Path(directory), 'a' * 32)
            entered, release = threading.Event(), threading.Event()
            def upload():
                entered.set()
                release.wait(timeout=3)
                return 'ok'
            app.add_url_rule('/add_task', view_func=upload, methods=['POST'])
            app.add_url_rule('/status', endpoint='status', view_func=lambda: {'data': {}})
            headers = {'Authorization': 'Bearer ' + 'a' * 32}
            worker = threading.Thread(target=lambda: app.test_client().post('/add_task', headers=headers))
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                Path(directory, 'paused').touch()
                client = app.test_client()
                self.assertEqual(client.get('/status', headers=headers).json['data']['active_submissions'], 1)
                self.assertEqual(client.post('/add_task', headers=headers).status_code, 503)
            finally:
                release.set()
                worker.join(timeout=4)
            self.assertEqual(app.test_client().get('/status', headers=headers).json['data']['active_submissions'], 0)

    def test_bearer_auth_and_drain_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Flask(__name__)
            key = 'a' * 32
            configure_api(app, Path(directory), key)
            app.add_url_rule('/add_task', view_func=lambda: 'ok', methods=['POST'])
            app.add_url_rule('/healthz', endpoint='health', view_func=lambda: 'healthy')
            client = app.test_client()
            self.assertEqual(client.get('/healthz').status_code, 200)
            self.assertEqual(client.post('/add_task').status_code, 401)
            headers = {'Authorization': 'Bearer ' + key}
            self.assertEqual(client.post('/add_task', headers=headers).status_code, 200)
            Path(directory, 'paused').touch()
            self.assertEqual(client.post('/add_task', headers=headers).status_code, 503)


if __name__ == '__main__':
    unittest.main()
