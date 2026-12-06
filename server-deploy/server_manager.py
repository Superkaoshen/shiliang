"""Linux 管理服务：配置、子进程、受认证的管理页面。"""
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time

import requests
from flask import Flask, jsonify, render_template, request

from account_pool import AccountHealth, load_accounts
from manager_core import ConfigStore, atomic_write

LOG = logging.getLogger(__name__)
APP_DIR = Path(__file__).resolve().parent


class Runtime:
    def __init__(self, root, api_key):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = ConfigStore(self.root)
        if not self.store.path.exists():
            atomic_write(self.store.path, (APP_DIR / 'config.example.ini').read_text(encoding='utf-8'))
        self.api_key = api_key
        self.lock = threading.RLock()
        self.api = None
        self.browsers = {}
        self.closing = threading.Event()
        self.error = ''
        self.state_path = self.root / 'runtime-settings.json'
        self.desired = json.loads(self.state_path.read_text()).get('enabled', False) if self.state_path.exists() else False
        self.next_attempt = 0

    def persist(self, enabled):
        atomic_write(self.state_path, json.dumps({'enabled': enabled}))
        self.desired = enabled

    def api_alive(self):
        return self.api is not None and self.api.poll() is None

    def local(self, path):
        with requests.Session() as client:
            client.trust_env = False
            response = client.get('http://127.0.0.1:7090' + path,
                                  headers={'Authorization': 'Bearer ' + self.api_key}, timeout=3)
            response.raise_for_status()
            return response.json()

    def status(self):
        data = {}
        if self.api_alive():
            try:
                data = self.local('/status').get('data', {})
            except requests.RequestException:
                pass
        return {'running': self.api_alive(), 'desired': self.desired,
                'paused': (self.root / 'paused').exists(), 'error': self.error,
                'data': data, 'accounts': self.store.accounts()}

    def validate(self):
        accounts = [a for a in load_accounts(self.store.read()) if a.enabled]
        if not accounts or any(not (a.password or a.cookie) for a in accounts):
            raise ValueError('请先为启用账号配置密码或 VK Cookie')
        # 与实际上传复用同一套配置校验，不在管理进程初始化调度器。
        from vectorizer_server import OSSResultStorage
        OSSResultStorage(self.store.read())

    def spawn(self, args, log_name, env=None):
        with (self.root / log_name).open('ab') as log:
            return subprocess.Popen(args, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, start_new_session=True)

    @staticmethod
    def terminate(process):
        if process is None:
            return
        # 进程组只包含本管理器启动的子进程；同时回收浏览器的 renderer。
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    def open_browsers(self, account_id=None):
        with self.lock:
            accounts = load_accounts(self.store.read())
            if account_id is not None and not any(a.id == account_id for a in accounts):
                raise ValueError('账号不存在')
            account_health = AccountHealth(self.root / 'account_health.sqlite3')
            account_health.recover_single_account(a.key for a in accounts if a.enabled)
            health = account_health.snapshot()
            for account in accounts:
                if account_id is not None:
                    if account.id != account_id:
                        continue
                elif not account.enabled or health.get(account.key, {}).get('is_open'):
                    continue
                for port in account.ports:
                    key = (account.key, port)
                    process = self.browsers.get(key)
                    if process is not None and process.poll() is None:
                        continue
                    if process is not None:
                        self.terminate(process)
                    profile = self.root / 'profiles' / f'{account.key}-{port}'
                    args = [os.environ.get('CHROME_BIN', '/usr/bin/chromium'),
                            '--no-sandbox', '--disable-dev-shm-usage', '--no-first-run',
                            '--no-default-browser-check', '--password-store=basic',
                            '--remote-debugging-address=127.0.0.1', f'--remote-debugging-port={port}',
                            f'--user-data-dir={profile}', '--window-size=1280,850', 'https://vectorizer.ai/']
                    self.browsers[key] = self.spawn(args, 'browser-console.log')

    def prepare_browsers(self):
        self.open_browsers()
        health = AccountHealth(self.root / 'account_health.sqlite3').snapshot()
        ports = [p for a in load_accounts(self.store.read()) if a.enabled and not health.get(a.key, {}).get('is_open') for p in a.ports]
        deadline = time.monotonic() + 45
        with requests.Session() as client:
            client.trust_env = False
            while ports and time.monotonic() < deadline and not self.closing.is_set():
                for port in ports[:]:
                    try:
                        response = client.get(f'http://127.0.0.1:{port}/json/version', timeout=1)
                        if response.ok and response.json().get('webSocketDebuggerUrl'):
                            ports.remove(port)
                    except (requests.RequestException, ValueError):
                        pass
                if ports:
                    self.closing.wait(.5)
        if ports:
            raise ValueError('浏览器启动超时，请查看 browser-console.log')

    def start(self):
        with self.lock:
            self.validate()
            self.persist(True)
            (self.root / 'paused').unlink(missing_ok=True)
            self.error = ''
            self.next_attempt = 0

    def stop(self):
        with self.lock:
            (self.root / 'paused').touch()
            if self.api_alive():
                state = self.local('/status').get('data', {})
                if state.get('queue_size', 0) or state.get('processing_tasks', 0) or state.get('active_submissions', 0):
                    raise ValueError('已暂停接收新任务；请等排队和处理中任务完成后再次停止。全部熔断时先解除账号熔断。')
            self.persist(False)
            self.terminate(self.api)
            self.api = None
            for process in self.browsers.values():
                self.terminate(process)
            self.browsers.clear()

    def require_stopped(self):
        if self.desired or self.api_alive() or any(p.poll() is None for p in self.browsers.values()):
            raise ValueError('请先停止 API，再修改账号或 OSS 配置；解除熔断不需要停止')

    def restart_browser(self, key, port):
        with self.lock:
            account = next((a for a in load_accounts(self.store.read()) if a.key == key and port in a.ports), None)
            if account is None:
                raise ValueError('浏览器不属于已配置账号')
            self.terminate(self.browsers.pop((key, port), None))
            self.open_browsers(account.id)

    def rotate_console_logs(self):
        for name in ('api-console.log', 'browser-console.log'):
            path = self.root / name
            if path.exists() and path.stat().st_size > 10 * 1024 * 1024:
                shutil.copyfile(path, path.with_suffix('.log.1'))
                # 子进程以 append 模式持有文件；清空原 inode 后继续写入。
                with path.open('r+b') as stream:
                    stream.truncate(0)

    def monitor(self):
        while not self.closing.wait(2):
            with self.lock:
                self.rotate_console_logs()
                if not self.desired or time.monotonic() < self.next_attempt:
                    continue
                try:
                    self.open_browsers()
                    if not self.api_alive():
                        self.validate()
                        self.prepare_browsers()
                        if self.closing.is_set():
                            break
                        self.api = self.spawn([sys.executable, str(APP_DIR / 'server_api.py')], 'api-console.log')
                        self.error = ''
                        self.next_attempt = time.monotonic() + 15
                except Exception as exc:
                    LOG.exception('后台服务启动失败')
                    self.error = str(exc)
                    self.next_attempt = time.monotonic() + 30

    def close(self):
        self.closing.set()
        with self.lock:
            self.terminate(self.api)
            for process in self.browsers.values():
                self.terminate(process)


def create_app(runtime, username, password):
    if len(password) < 16:
        raise ValueError('管理密码至少需要 16 个字符，请运行 setup.sh')
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 64 * 1024
    csrf = secrets.token_urlsafe(32)

    @app.before_request
    def auth():
        if request.path == '/healthz':
            return None
        if request.path == '/internal/browser/restart':
            if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), ('Bearer ' + runtime.api_key).encode()):
                return jsonify(error='无效内部密钥'), 401
            return None
        supplied = request.authorization
        if (not supplied or supplied.type.lower() != 'basic'
                or not hmac.compare_digest((supplied.username or '').encode(), username.encode())
                or not hmac.compare_digest((supplied.password or '').encode(), password.encode())):
            return '需要管理员登录', 401, {'WWW-Authenticate': 'Basic realm="Vectorizer Manager", charset="UTF-8"'}
        if request.method == 'POST' and not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), csrf):
            return jsonify(error='页面已失效，请刷新后重试'), 403

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        return response

    @app.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.get('/healthz')
    def health():
        return jsonify(status='healthy')

    @app.get('/auth')
    def authentication_check():
        return '', 204

    @app.post('/internal/browser/restart')
    def restart_browser():
        data = request.get_json() or {}
        runtime.restart_browser(data.get('account_key'), int(data.get('port', 0)))
        return jsonify(ok=True)

    @app.get('/')
    def home():
        return render_template('index.html', csrf=csrf)

    @app.get('/manage/status')
    def status():
        return jsonify(runtime.status())

    @app.post('/manage/service/<action>')
    def service(action):
        if action not in ('start', 'stop'):
            raise ValueError('未知操作')
        getattr(runtime, action)()
        return jsonify(ok=True)

    @app.post('/manage/accounts')
    def accounts():
        data = request.get_json() or {}
        with runtime.lock:
            runtime.require_stopped()
            runtime.store.save_account(data.get('email', ''), data.get('password', ''),
                                       data.get('id') or None, enabled=bool(data.get('enabled', True)),
                                       cookie=data.get('cookie', ''))
        return jsonify(ok=True)

    @app.post('/manage/accounts/<account_id>/<action>')
    def account_action(account_id, action):
        with runtime.lock:
            if action == 'reset':
                runtime.store.reset_account(account_id)
            elif action == 'browser':
                runtime.open_browsers(account_id)
            elif action == 'delete':
                runtime.require_stopped()
                runtime.store.delete_account(account_id)
            else:
                raise ValueError('未知操作')
        return jsonify(ok=True)

    @app.get('/manage/oss')
    def storage():
        config = runtime.store.read()
        keys = ('endpoint', 'bucket_name', 'public_base_url', 'signed_url_expiration', 'allowed_input_hosts')
        result = {key: config.get('oss', key, fallback='') for key in keys}
        result['enabled'] = config.getboolean('oss', 'enabled', fallback=False)
        result['credentials_set'] = bool(config.get('oss', 'access_key_id', fallback='') and config.get('oss', 'access_key_secret', fallback=''))
        return jsonify(result)

    @app.post('/manage/oss')
    def save_storage():
        from vectorizer_server import OSSResultStorage
        data = request.get_json() or {}
        with runtime.lock:
            runtime.require_stopped()
            config = runtime.store.read()
            for key in ('endpoint', 'bucket_name', 'public_base_url', 'allowed_input_hosts'):
                config.set('oss', key, str(data.get(key, '')).strip())
            expiration = int(data.get('signed_url_expiration', 3600))
            if not 0 <= expiration <= 604800:
                raise ValueError('签名有效期应为 0 到 604800 秒')
            config.set('oss', 'signed_url_expiration', str(expiration))
            config.set('oss', 'enabled', str(bool(data.get('enabled'))).lower())
            for key in ('access_key_id', 'access_key_secret'):
                if data.get(key):
                    config.set('oss', key, str(data[key]).strip())
            for key in ('endpoint', 'public_base_url'):
                value = config.get('oss', key)
                if value and not value.startswith('https://'):
                    raise ValueError('OSS 地址必须以 https:// 开头')
            OSSResultStorage(config)
            runtime.store.write(config)
            runtime.store.path.chmod(0o600)
        return jsonify(ok=True)

    @app.post('/manage/oss/test')
    def test_storage():
        from vectorizer_server import OSSResultStorage
        storage = OSSResultStorage(runtime.store.read())
        if not storage.enabled:
            raise ValueError('请先保存并启用 OSS')
        # 使用真实上传验证权限；保留一个小对象，避免请求额外的删除权限。
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'connection-test.txt'
            path.write_text('Vectorizer OSS connection test', encoding='utf-8')
            try:
                uploaded = storage.upload('connection-test', str(path))
                with requests.get(uploaded['url'], timeout=(10, 20), stream=True) as response:
                    response.raise_for_status()
            except Exception:
                LOG.warning('OSS 上传或读取检查失败')
                raise ValueError('OSS 检查失败，请核对地域、Bucket、读写权限和公网域名；私有 Bucket 建议留空公网域名并使用签名链接')
        return jsonify(ok=True, message='上传及链接访问通过（Bucket 内保留一个小测试文件）')

    @app.get('/manage/logs')
    def logs():
        name = request.args.get('name', 'vectorizer_app.log')
        if name not in ('vectorizer_app.log', 'api-console.log', 'browser-console.log', 'manager.log'):
            raise ValueError('未知日志')
        path = runtime.root / name
        content = ''
        if path.is_file():
            with path.open('rb') as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - 50000))
                content = stream.read().decode('utf-8', 'replace')
        return jsonify(text=content)

    return app


def main():
    from waitress import serve
    os.umask(0o077)
    root = Path(os.environ.get('DATA_DIR', '/data')).resolve()
    os.chdir(root)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(root / 'manager.log', maxBytes=5_000_000, backupCount=2), logging.StreamHandler()])
    runtime = Runtime(root, os.environ.get('API_KEY', ''))
    if len(runtime.api_key) < 32:
        raise ValueError('API_KEY 至少需要 32 个字符')
    app = create_app(runtime, os.environ.get('ADMIN_USER', 'admin'), os.environ.get('ADMIN_PASSWORD', ''))
    threading.Thread(target=runtime.monitor, daemon=True).start()
    def shutdown(*_):
        runtime.close()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    serve(app, host='127.0.0.1', port=7070, threads=8)


if __name__ == '__main__':
    main()
