"""服务器 API 入口：只启动一个调度器，HTTP 请求使用线程池。"""
import hmac
import os
import time
import threading
from pathlib import Path

import requests

from flask import g, jsonify, request
import vectorizer_server as service


class LinuxWorker(service.VectorizerWorker):
    """浏览器进程统一交给管理器，禁止 DrissionPage 自行创建临时资料目录。"""
    def _init_browser(self):
        options = service.ChromiumOptions().set_address(f'127.0.0.1:{self.browser_port}').existing_only()
        self.page = service.ChromiumPage(options)
        with self._download_lock:
            self.page.set.download_path(self.temp_folder)
        self._set_browser_download_path()
        self.page.set.timeouts(self.timeout)

    def _reconnect_browser(self, reason):
        with self.browser_lock:
            if self.page:
                try:
                    self.page.disconnect()
                except Exception:
                    pass
            self.page = None
            self.last_login_check = 0
            try:
                self._init_browser()
            except Exception:
                with requests.Session() as client:
                    client.trust_env = False
                    response = client.post('http://127.0.0.1:7070/internal/browser/restart',
                        json={'account_key': self.account_key, 'port': self.browser_port},
                        headers={'Authorization': 'Bearer ' + os.environ['API_KEY']}, timeout=30)
                    response.raise_for_status()
                deadline = time.monotonic() + 45
                while True:
                    try:
                        self._init_browser()
                        break
                    except Exception:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(1)
            self.page.get('https://vectorizer.ai/')


def configure_api(app, root, api_key):
    if len(api_key) < 32:
        raise ValueError('API_KEY 至少需要 32 个字符')
    admission_lock = threading.Lock()
    submissions = 0

    @app.before_request
    def authorize():
        nonlocal submissions
        if request.path == '/healthz':
            return None
        supplied = request.headers.get('Authorization', '')
        if not hmac.compare_digest(supplied.encode(), ('Bearer ' + api_key).encode()):
            return jsonify(code=-1, message='需要有效的 Bearer API 密钥'), 401
        if request.path == '/add_task':
            with admission_lock:
                if (root / 'paused').exists():
                    return jsonify(code=-1, message='服务正在暂停接单，请稍后重试'), 503
                submissions += 1
                g.submission_registered = True

    @app.teardown_request
    def finish_submission(_error):
        nonlocal submissions
        if g.pop('submission_registered', False):
            with admission_lock:
                submissions -= 1

    @app.after_request
    def submission_status(response):
        if request.path == '/status' and response.status_code == 200:
            payload = response.get_json(silent=True)
            if payload and isinstance(payload.get('data'), dict):
                with admission_lock:
                    payload['data']['active_submissions'] = submissions
                response.set_data(app.json.dumps(payload))
        return response


def main():
    from waitress import serve
    root = Path(os.environ.get('DATA_DIR', '/data')).resolve()
    os.chdir(root)
    os.umask(0o077)
    configure_api(service.app, root, os.environ.get('API_KEY', ''))
    service.configure_logging()
    service.VectorizerWorker = LinuxWorker
    service.initialize_processor(str(root / 'config.ini'))
    serve(service.app, host='127.0.0.1', port=7090, threads=12,
          max_request_body_size=service.max_upload_mb * 1024 * 1024)


if __name__ == '__main__':
    main()
