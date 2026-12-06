#!/usr/bin/env python
# -*- coding: utf-8 -*-

import uuid
import os
import queue
import shutil
import time
import sys
import subprocess
import configparser
import logging
from logging.handlers import RotatingFileHandler
import threading
import traceback
import mimetypes
import sqlite3
import json
import requests
from contextlib import contextmanager
from urllib.parse import urlparse
from dataclasses import dataclass
from PIL import Image, UnidentifiedImageError
from account_pool import AccountHealth, AccountQueue, load_accounts
from pathlib import Path
from threading import Lock
from flask import Flask, request, jsonify, send_file, abort
from flask_cors import CORS
from DrissionPage import ChromiumPage, ChromiumOptions
from DrissionPage._units.waiter import wait_mission
try:
    from DrissionPage.errors import PageDisconnectedError, NoRectError
except ImportError:  # pragma: no cover - compatibility with older DrissionPage
    PageDisconnectedError = RuntimeError
    NoRectError = RuntimeError
from werkzeug.exceptions import BadRequest, HTTPException, RequestEntityTooLarge, UnsupportedMediaType

logger = logging.getLogger(__name__)


def configure_logging():
    """启动服务时配置日志，导入模块不启动浏览器或写业务目录。"""
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[RotatingFileHandler('vectorizer_app.log', maxBytes=10 * 1024 * 1024,
                                      backupCount=3, encoding='utf-8'), logging.StreamHandler()])

DEFAULT_CHANNELS = [
    {
        "channel_id": "aiwtsl_1",
        "browser_port": 9222,
        "email": "",
        "password": "",
    },
    {
        "channel_id": "aiwtsl_2",
        "browser_port": 9223,
        "email": "",
        "password": "",
    },
    {
        "channel_id": "aiwtsl_3",
        "browser_port": 9224,
        "email": "",
        "password": "",
    },
    {
        "channel_id": "outlook_1",
        "browser_port": 9225,
        "email": "",
        "password": "",
    },
    {
        "channel_id": "outlook_2",
        "browser_port": 9226,
        "email": "",
        "password": "",
    },
    {
        "channel_id": "outlook_3",
        "browser_port": 9227,
        "email": "",
        "password": "",
    },
]

DEFAULT_TASK_HANG_TIMEOUT = 600
DEFAULT_BROWSER_RETRY_COUNT = 1
DEFAULT_EXPORT_TIMEOUT = 90
DOWNLOAD_SCRIPT_TIMEOUT = 6
DOWNLOAD_EVENT_TIMEOUT = 8
DOWNLOAD_RESULT_TIMEOUT = 45
INPUT_DOWNLOAD_MAX_RETRIES = 3
INPUT_DOWNLOAD_RETRY_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class RetryableBrowserError(RuntimeError):
    """A browser failure that can be recovered without losing the API process."""


class InvalidTaskInputError(ValueError):
    """输入文件问题不应导致账号熔断。"""


def validate_input_image(path):
    try:
        with Image.open(path) as image:
            image.verify()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise InvalidTaskInputError(f"输入图片无效或无法读取：{exc}") from exc


class TaskPhase:
    QUEUED = 'queued'
    CHECKING_BROWSER = 'checking_browser'
    UPLOADING = 'uploading'
    VECTORIZING = 'vectorizing'
    EXPORTING = 'exporting'
    DOWNLOADING_RESULT = 'downloading_result'
    UPLOADING_RESULT = 'uploading_result'
    SUCCESS = 'success'
    FAILED = 'failed'


class TaskStore:
    """Small SQLite-backed task journal for restart-safe task state."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.lock = Lock()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self.lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    taskid INTEGER PRIMARY KEY,
                    input_path TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    input_url TEXT,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 1,
                    channel_id TEXT,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    message TEXT,
                    result_json TEXT
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)"
            )
            connection.commit()

    def max_task_id(self):
        with self.lock, self._connect() as connection:
            row = connection.execute("SELECT COALESCE(MAX(taskid), 0) FROM tasks").fetchone()
            return int(row[0] or 0)

    def create(self, task, input_url=None, max_retries=1):
        with self.lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO tasks (
                    taskid, input_path, output_path, input_url, status, phase,
                    retry_count, max_retries, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.taskid, task.inputpath, task.outputpath, input_url,
                    'queued', TaskPhase.QUEUED, task.retry_count,
                    max_retries, task.created_at,
                ),
            )
            connection.commit()

    def update(self, taskid, **values):
        allowed = {
            'status', 'phase', 'retry_count', 'channel_id', 'started_at',
            'finished_at', 'message', 'result_json', 'input_url',
        }
        values = {key: value for key, value in values.items() if key in allowed}
        if not values:
            return
        assignments = ', '.join(f'{key} = ?' for key in values)
        with self.lock, self._connect() as connection:
            connection.execute(
                f"UPDATE tasks SET {assignments} WHERE taskid = ?",
                [*values.values(), taskid],
            )
            connection.commit()

    def get(self, taskid):
        with self.lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE taskid = ?", (taskid,)
            ).fetchone()
        return dict(row) if row else None

    def recover_interrupted(self):
        """Return tasks that can safely be resumed after a process restart."""
        with self.lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                WHERE status IN ('queued', 'processing')
                ORDER BY created_at ASC
                """
            ).fetchall()
            recovered = []
            for row in rows:
                if not os.path.exists(row['input_path']):
                    connection.execute(
                        """
                        UPDATE tasks
                        SET status = 'failed', phase = ?, finished_at = ?,
                            message = ?
                        WHERE taskid = ?
                        """,
                        (
                            TaskPhase.FAILED,
                            time.time(),
                            'Service restarted but the local input file is missing',
                            row['taskid'],
                        ),
                    )
                    continue

                connection.execute(
                    """
                    UPDATE tasks
                    SET status = 'queued', phase = ?, channel_id = NULL,
                        started_at = NULL,
                        message = ?
                    WHERE taskid = ?
                    """,
                    (
                        TaskPhase.QUEUED,
                        'Recovered and requeued after service restart',
                        row['taskid'],
                    ),
                )
                recovered.append(row)
            connection.commit()

        return [
            VectorizerTask(
                row['taskid'], row['input_path'], row['output_path'],
                created_at=row['created_at'], input_url=row['input_url'],
                retry_count=row['retry_count'],
            )
            for row in recovered
        ]

    def summary(self):
        with self.lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
            ).fetchall()
        return {row['status']: int(row['count']) for row in rows}


class OSSResultStorage:
    """Upload completed exports to Alibaba Cloud OSS and return a client URL."""

    def __init__(self, config):
        def setting(name, env_name, fallback=''):
            # Secrets come from the process environment and never need to be
            # stored in config.ini or returned by an API.
            return os.environ.get(env_name, config.get('oss', name, fallback=fallback)).strip()

        self.enabled = os.environ.get(
            'VECTOR_RESULT_OSS_ENABLED',
            str(config.getboolean('oss', 'enabled', fallback=False)),
        ).lower() in ('1', 'true', 'yes', 'on')
        self.endpoint = setting('endpoint', 'STORAGE_ENDPOINT')
        self.region = setting('region', 'STORAGE_REGION')
        self.bucket_name = setting('bucket_name', 'STORAGE_BUCKET')
        self.access_key_id = setting('access_key_id', 'STORAGE_ACCESS_KEY')
        self.access_key_secret = setting('access_key_secret', 'STORAGE_SECRET_KEY')
        self.object_prefix = setting('object_prefix', 'STORAGE_OBJECT_PREFIX', 'vectorizer/results').strip('/')
        self.public_base_url = setting('public_base_url', 'STORAGE_DOMAIN').rstrip('/')
        self.allowed_input_hosts = {
            host.strip().lower()
            for host in config.get(
                'oss',
                'allowed_input_hosts',
                fallback='oss.mihuifang.com,oss-cn-guangzhou.aliyuncs.com,oss.huitujiang.com',
            ).split(',')
            if host.strip()
        }
        self.signed_url_expiration = config.getint('oss', 'signed_url_expiration', fallback=0)
        self._bucket = None

        if self.enabled:
            required = {
                'endpoint': self.endpoint,
                'bucket_name': self.bucket_name,
                'access_key_id': self.access_key_id,
                'access_key_secret': self.access_key_secret,
            }
            missing = ', '.join(key for key, value in required.items() if not value)
            if missing:
                raise ValueError(f'OSS is enabled but missing configuration: {missing}')
            if not self.public_base_url and self.signed_url_expiration <= 0:
                raise ValueError('OSS needs public_base_url or signed_url_expiration')

    def _get_bucket(self):
        if self._bucket is not None:
            return self._bucket
        try:
            import oss2
        except ImportError as exc:
            raise RuntimeError('OSS support requires the oss2 package') from exc

        auth = oss2.Auth(self.access_key_id, self.access_key_secret)
        self._bucket = oss2.Bucket(auth, self.endpoint, self.bucket_name)
        return self._bucket

    def upload(self, taskid, output_path):
        if not self.enabled:
            return None
        extension = Path(output_path).suffix.lower()
        object_key = '/'.join(
            part for part in (self.object_prefix, time.strftime('%Y/%m/%d'), f'{taskid}_{uuid.uuid4().hex}{extension}') if part
        )
        content_type = mimetypes.guess_type(output_path)[0] or 'application/octet-stream'
        bucket = self._get_bucket()
        last_error = None
        for attempt in range(1, 4):
            try:
                result = bucket.put_object_from_file(object_key, output_path, headers={'Content-Type': content_type})
                break
            except Exception as exc:
                last_error = exc
                if attempt >= 3:
                    raise
                logger.warning(f"OSS upload attempt {attempt} failed for task {taskid}; retrying: {exc}")
                time.sleep(attempt * 2)
        else:
            raise RuntimeError(f'OSS upload failed: {last_error}')
        if not (200 <= result.status < 300):
            raise RuntimeError(f'OSS upload failed with HTTP {result.status}')

        if self.public_base_url:
            result_url = f'{self.public_base_url}/{object_key}'
        else:
            result_url = bucket.sign_url('GET', object_key, self.signed_url_expiration)
        return {'url': result_url, 'object_key': object_key, 'size': os.path.getsize(output_path)}

    def presign_upload(self, filename, content_type, expires=900):
        if not self.enabled:
            raise RuntimeError('OSS storage is not enabled')
        extension = Path(filename or '').suffix.lower()
        safe_extension = extension if extension in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff'} else '.bin'
        object_key = '/'.join(
            part for part in (self.object_prefix, 'inputs', time.strftime('%Y/%m/%d'), f'{uuid.uuid4().hex}{safe_extension}') if part
        )
        content_type = content_type or mimetypes.guess_type(filename or '')[0] or 'application/octet-stream'
        bucket = self._get_bucket()
        signed_url = bucket.sign_url('PUT', object_key, expires, headers={'Content-Type': content_type})
        if self.public_base_url:
            public_url = f'{self.public_base_url}/{object_key}'
        else:
            public_url = bucket.sign_url('GET', object_key, expires)
        return {
            'object_key': object_key,
            'upload_url': signed_url,
            'input_url': public_url,
            'content_type': content_type,
            'expires_in': expires,
        }

def mask_email(email):
    """脱敏展示邮箱，避免状态接口泄露完整账号。"""
    if not email:
        return ""
    name, sep, domain = email.partition('@')
    if not sep:
        return "***"
    if len(name) <= 2:
        masked_name = name[:1] + "***"
    else:
        masked_name = name[:2] + "***"
    return f"{masked_name}@{domain}"

class VectorizerTask:
    """Vectorizer处理任务"""
    def __init__(
        self,
        taskid: int,
        inputpath: str,
        outputpath: str,
        created_at=None,
        input_url=None,
        retry_count=0,
    ):
        self.taskid = taskid
        self.inputpath = inputpath
        self.outputpath = outputpath
        self.created_at = created_at if created_at is not None else time.time()
        self.input_url = input_url
        self.retry_count = retry_count
        self.phase = TaskPhase.QUEUED
        self.account_key = None
        self.account_generation = 0
        self.account_failure = False

@dataclass
class VectorizerChannelConfig:
    """单个Vectorizer处理通道配置"""
    channel_id: str
    browser_port: int
    email: str
    password: str
    temp_folder: str
    timeout: int
    login_check_interval: int = 300
    task_hang_timeout: int = DEFAULT_TASK_HANG_TIMEOUT
    browser_retry_count: int = DEFAULT_BROWSER_RETRY_COUNT
    export_timeout: int = DEFAULT_EXPORT_TIMEOUT
    account_id: str = ''
    account_key: str = ''
    cookie: str = ''

class VectorizerWorker:
    """单个Vectorizer账号/浏览器通道"""

    # DrissionPage 的 TabDownloadSettings/下载路径设置是进程级全局单例
    # （key 通常落到同一个 'browser' 条目），多个 channel 共用一个 Python
    # 进程时会互相覆盖对方的下载路径/文件名，导致下载文件跑到别的 channel
    # 目录下。用这把跨实例的全局锁把"设置下载参数→点击下载→等待完成"
    # 这段区间串行化，避免竞态。
    _download_lock = Lock()

    def __init__(
        self,
        channel_config: VectorizerChannelConfig,
        task_queue: AccountQueue,
        finish_callback,
        restart_callback,
        progress_callback=None,
    ):
        """初始化单个处理通道"""
        self.channel_config = channel_config
        self.channel_id = channel_config.channel_id
        self.account_id = channel_config.account_id
        self.account_key = channel_config.account_key
        self.browser_port = channel_config.browser_port
        self.email = channel_config.email
        self.password = channel_config.password
        self.cookie = channel_config.cookie
        self.cookie_applied = False
        self.temp_folder = channel_config.temp_folder
        self.timeout = channel_config.timeout
        self.task_hang_timeout = channel_config.task_hang_timeout
        self.task_queue = task_queue
        self.finish_callback = finish_callback
        self.restart_callback = restart_callback
        self.progress_callback = progress_callback
        self.page = None
        self.browser_lock = Lock()
        self.busy = False
        self.current_task_id = None
        self.task_started_at = None
        self.last_progress_at = None
        self.current_phase = TaskPhase.QUEUED
        self.lock = Lock()
        self.restart_lock = Lock()
        self.restart_requested = False
        self.recovery_requested = False
        self.recovery_reason = ''
        self.last_login_check = 0  # 上次登录检查时间
        self.login_check_interval = channel_config.login_check_interval
        self.completed_count = 0
        self.failed_count = 0
        self.last_error = ""
        self.browser_retry_count = channel_config.browser_retry_count
        self.export_timeout = channel_config.export_timeout
        
        # 设置文件夹
        self._setup_folders()
        
        # 浏览器检查在工作线程内执行；坏账号不会阻塞其他账号或 API 启动。
        
        # 启动工作线程
        self.worker_thread = threading.Thread(target=self._work_loop, name=f"Vectorizer-{self.channel_id}")
        self.worker_thread.daemon = True
        self.worker_thread.start()
        self.watchdog_thread = threading.Thread(target=self._watchdog_loop, name=f"VectorizerWatchdog-{self.channel_id}")
        self.watchdog_thread.daemon = True
        self.watchdog_thread.start()
        
        logger.info(f"Vectorizer通道 {self.channel_id} 初始化完成")
    
    def _check_and_ensure_login(self):
        """检查并确保登录状态"""
        try:
            self._ensure_browser()
            current_time = time.time()
            if current_time - self.last_login_check < self.login_check_interval:
                return True

            logger.info(f"[{self.channel_id}] 检查登录状态...")
            if self.cookie and not self.cookie_applied:
                self._apply_login_cookie()
            try:
                self.page.refresh()
                time.sleep(2)
                if not self.page.url or 'vectorizer.ai' not in self.page.url:
                    self.page.get('https://vectorizer.ai/')
                    time.sleep(3)
            except Exception as e:
                logger.warning(f"[{self.channel_id}] 页面刷新失败，重新访问页面: {e}")
                try:
                    self.page.get('https://vectorizer.ai/')
                    time.sleep(3)
                except Exception as e2:
                    logger.warning(f"[{self.channel_id}] 重新访问页面也失败，重新初始化浏览器: {e2}")
                    self._reconnect_browser(f"page refresh failed: {e}")
                    self.page.get('https://vectorizer.ai/')
                    time.sleep(3)

            if self._login_form_visible() or self._login_entry_visible():
                if self.cookie:
                    logger.error(f"[{self.channel_id}] VK Cookie 已注入，但官网仍显示未登录，请检查 Cookie 是否有效")
                    return False
                logger.info(f"[{self.channel_id}] 检测到需要登录，开始自动登录...")
                return self._perform_login()

            logger.info(f"[{self.channel_id}] 已登录状态正常")
            self.last_login_check = current_time
            return True
                
        except Exception as e:
            logger.error(f"[{self.channel_id}] 登录状态检查失败: {e}")
            return False

    def _apply_login_cookie(self):
        """将账号管理页提供的 VK Cookie 写入 Vectorizer.ai 浏览器会话。"""
        pairs = []
        for item in self.cookie.split(';'):
            name, separator, value = item.strip().partition('=')
            if not separator or not name or not value:
                raise ValueError('VK Cookie 格式无效，请使用 VK=值')
            pairs.append((name.strip(), value.strip()))

        for name, value in pairs:
            result = self.page.run_cdp(
                'Network.setCookie',
                name=name,
                value=value,
                url='https://vectorizer.ai/',
                path='/',
                secure=True,
            )
            if not result or not result.get('success'):
                raise RuntimeError(f'浏览器拒绝设置 {name} Cookie')
        self.cookie_applied = True
        logger.info(f"[{self.channel_id}] 已注入 VK Cookie，刷新页面检查登录状态")

    def _login_form_visible(self):
        return self._login_form_context() is not None

    def _login_form_context(self):
        contexts = [self.page]
        for index, iframe in enumerate(self.page.eles('tag:iframe')):
            try:
                if not iframe.states.has_rect:
                    continue
                frame = self.page.get_frame(index, timeout=1)
                if frame:
                    contexts.append(frame)
            except Exception as exc:
                logger.debug(f"[{self.channel_id}] 登录弹窗 frame {index} 暂不可用: {exc}")

        for context in contexts:
            email_input = context.ele('#login_email', timeout=1)
            password_input = context.ele('#login_password', timeout=1)
            if (email_input and password_input
                    and email_input.states.has_rect and password_input.states.has_rect):
                return context, email_input, password_input
        return None

    def _login_entry_visible(self):
        for selector in ('css:a[href*="signon"]', 'Log in', 'Log In'):
            element = self.page.ele(selector, timeout=1)
            if element and element.states.has_rect:
                return True
        return False
    
    def _perform_login(self):
        """执行登录操作"""
        try:
            if not self.email or not self.password:
                logger.error(f"[{self.channel_id}] 未配置账号或密码")
                return False

            form = self._login_form_context()
            if not form:
                login_entry = next((
                    element for selector in ('css:a[href*="signon"]', 'Log in', 'Log In')
                    if (element := self.page.ele(selector, timeout=1))
                    and element.states.has_rect
                ), None)
                if not login_entry:
                    logger.error(f"[{self.channel_id}] 找不到 Vectorizer.ai 登录入口")
                    return False
                logger.info(f"[{self.channel_id}] 点击首页顶部登录入口，等待登录弹窗...")
                login_entry.click()

                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    form = self._login_form_context()
                    if form:
                        break
                    time.sleep(0.5)

            if not form:
                logger.error(f"[{self.channel_id}] 登录页面未出现邮箱和密码输入框")
                return False

            form_context, email_input, password_input = form
            
            email_input.clear()
            email_input.input(self.email)
            password_input.clear()
            password_input.input(self.password)

            login_submit = form_context.ele('css:form#login-form button', timeout=5)
            if not login_submit or not login_submit.states.has_rect:
                logger.error(f"[{self.channel_id}] 找不到登录表单提交按钮")
                return False
            login_submit.click()

            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                time.sleep(1)
                if not self._login_form_visible():
                    self.last_login_check = time.time()
                    logger.info(f"[{self.channel_id}] 登录成功！")
                    return True

            logger.error(f"[{self.channel_id}] 登录提交后登录弹窗仍未关闭")
            return False
                
        except Exception as e:
            logger.error(f"[{self.channel_id}] 执行登录失败: {e}")
            return False
    
    def _setup_folders(self):
        """设置文件夹"""
        os.makedirs(self.temp_folder, exist_ok=True)
    
    def _init_browser(self):
        """初始化浏览器"""
        try:
            co = ChromiumOptions()
            co.set_address(f"127.0.0.1:{self.browser_port}")
            
            self.page = ChromiumPage(co)
            # download_path 同样写入 DrissionPage 的全局下载设置单例，
            # 需要和 _download_export_file 共用同一把锁避免竞态。
            with VectorizerWorker._download_lock:
                self.page.set.download_path(self.temp_folder)
            self._set_browser_download_path()
            self.page.set.timeouts(self.timeout)
            
            logger.info(f"[{self.channel_id}] Vectorizer浏览器初始化成功，端口: {self.browser_port}")
            
        except Exception as e:
            logger.error(f"[{self.channel_id}] 浏览器初始化失败: {e}")
            raise
    
    def _set_browser_download_path(self):
        download_dir = str(Path(self.temp_folder).resolve())
        try:
            self.page.run_cdp(
                'Browser.setDownloadBehavior',
                behavior='allow',
                downloadPath=download_dir,
                eventsEnabled=True,
            )
        except Exception:
            try:
                self.page.run_cdp(
                    'Page.setDownloadBehavior',
                    behavior='allow',
                    downloadPath=download_dir,
                )
            except Exception as exc:
                logger.warning(f"[{self.channel_id}] CDP download path setup failed: {exc}")

    def _set_phase(self, task, phase):
        task.phase = phase
        with self.lock:
            self.current_phase = phase
            self.last_progress_at = time.time()
        progress_callback = getattr(self, 'progress_callback', None)
        if progress_callback:
            try:
                progress_callback(task, self, phase)
            except Exception:
                logger.exception(f"[{self.channel_id}] Failed to persist task phase {phase}")

    def _touch_progress(self):
        with self.lock:
            self.last_progress_at = time.time()

    def _page_is_alive(self):
        page = self.page
        if page is None:
            return False
        try:
            _ = page.url
            page.ele('body', timeout=1)
            return True
        except Exception:
            return False

    def _chrome_path(self):
        chrome_candidates = (
            r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
            os.path.join(
                os.environ.get('LOCALAPPDATA', ''),
                'Google', 'Chrome', 'Application', 'chrome.exe',
            ),
        )
        return next((path for path in chrome_candidates if path and os.path.exists(path)), None)

    def _start_chrome_debug(self):
        chrome_path = self._chrome_path()
        if not chrome_path:
            raise RuntimeError('Chrome executable was not found; cannot recover browser channel')

        profile_dir = os.path.abspath(f'chrome-data-vectorizer-{self.browser_port}')
        logger.info(f"[{self.channel_id}] Starting Chrome debug session on port {self.browser_port}")
        subprocess.Popen([
            chrome_path,
            f'--remote-debugging-port={self.browser_port}',
            f'--user-data-dir={profile_dir}',
            '--disable-web-security',
            '--disable-features=VizDisplayCompositor',
            '--new-window',
            'https://vectorizer.ai/',
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _kill_chrome_process(self):
        powershell_script = (
            "$port={port}; "
            "$procs=Get-CimInstance Win32_Process | "
            "Where-Object {{ $_.Name -like 'chrome*' -and $_.CommandLine -like \"*--remote-debugging-port=$port*\" }}; "
            "foreach ($proc in $procs) {{ Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue }}"
        ).format(port=self.browser_port)
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", powershell_script],
                check=False,
                capture_output=True,
                text=True,
            )
        except Exception as exc:
            logger.warning(f"[{self.channel_id}] Failed to kill Chrome on port {self.browser_port}: {exc}")

    def _reconnect_browser(self, reason):
        """Reconnect only this worker; never terminate the Flask process."""
        with self.browser_lock:
            logger.warning(f"[{self.channel_id}] Reconnecting browser: {reason}")
            old_page = self.page
            self.page = None
            self.last_login_check = 0

            try:
                if old_page:
                    old_page.quit()
            except Exception:
                pass

            try:
                self._init_browser()
            except Exception as first_error:
                logger.warning(f"[{self.channel_id}] Existing Chrome session unavailable: {first_error}")
                self._kill_chrome_process()
                self._start_chrome_debug()
                deadline = time.time() + max(15, self.timeout)
                last_error = first_error
                while time.time() < deadline:
                    try:
                        time.sleep(1)
                        self._init_browser()
                        break
                    except Exception as exc:
                        last_error = exc
                else:
                    raise RuntimeError(f'Unable to reconnect Chrome on port {self.browser_port}: {last_error}')

            self.page.get('https://vectorizer.ai/')
            time.sleep(2)
            logger.info(f"[{self.channel_id}] Browser reconnected on port {self.browser_port}")

    def _ensure_browser(self):
        """Check the live DevTools connection, not merely whether page is non-null."""
        if self._page_is_alive():
            return
        self._reconnect_browser('page handle missing or DevTools connection is stale')

    def _check_recovery_requested(self):
        with self.lock:
            if not self.recovery_requested:
                return
            reason = self.recovery_reason or 'worker recovery requested'
            self.recovery_requested = False
        raise RetryableBrowserError(reason)

    def _is_retryable_browser_error(self, exc):
        text = str(exc)
        return (
            isinstance(exc, (RetryableBrowserError, PageDisconnectedError, NoRectError))
            or 'PageDisconnectedError' in text
            or '连接已断开' in text
            or 'connection is closed' in text.lower()
            or 'no position' in text.lower()
            or '没有位置' in text
        )

    def recover_from_stall(self, reason):
        """Ask the worker thread to recover after its current bounded operation."""
        logger.error(f"[{self.channel_id}] Recovery requested: {reason}")
        with self.lock:
            self.recovery_requested = True
            self.recovery_reason = reason

    def get_status(self):
        """获取通道状态"""
        circuit = self.task_queue.account_state(self.account_key)
        with self.lock:
            return {
                "channel_id": self.channel_id,
                "account_id": self.account_id,
                "account_key": self.account_key,
                "circuit_open": circuit['is_open'],
                "circuit_reason": circuit['reason'],
                "browser_port": self.browser_port,
                "email": mask_email(self.email),
                "busy": self.busy,
                "current_task_id": self.current_task_id,
                "task_started_at": self.task_started_at,
                "last_progress_at": self.last_progress_at,
                "phase": self.current_phase,
                "recovery_requested": self.recovery_requested,
                "completed_count": self.completed_count,
                "failed_count": self.failed_count,
                "last_error": self.last_error
            }

    def close_browser(self):
        """Close the page handle and kill the Chrome process bound to this debug port."""
        with self.browser_lock:
            try:
                if self.page:
                    self.page.quit()
            except Exception as e:
                logger.warning(f"[{self.channel_id}] Failed to close page cleanly: {e}")
            finally:
                self.page = None
            self._kill_chrome_process()

    def request_restart(self, reason):
        with self.restart_lock:
            if self.restart_requested:
                return
            self.restart_requested = True
        logger.error(f"[{self.channel_id}] Restart requested: {reason}")
        self.restart_callback(self, reason)

    def _watchdog_loop(self):
        while True:
            time.sleep(5)
            with self.lock:
                if not self.busy or not self.task_started_at:
                    continue
                now = time.time()
                elapsed = now - self.task_started_at
                progress_elapsed = now - (self.last_progress_at or self.task_started_at)
                task_id = self.current_task_id
                phase = self.current_phase

            if elapsed > self.task_hang_timeout or progress_elapsed > self.task_hang_timeout:
                self.request_restart(
                    f"Task {task_id} stalled in phase {phase} for {progress_elapsed:.0f}s "
                    f"on channel {self.channel_id}"
                )
                # The worker thread owns the page and performs recovery after
                # its current bounded DrissionPage call returns. Keep the
                # watchdog alive for subsequent tasks.
                continue
    
    def _work_loop(self):
        """工作循环"""
        logger.info(f"[{self.channel_id}] Vectorizer工作线程开始")
        
        while True:
            try:
                task = self.task_queue.get_for(self.channel_id, timeout=0.5)
            except queue.Empty:
                circuit = self.task_queue.account_state(self.account_key)
                if circuit['is_open']:
                    continue
                # 空闲时进行登录状态检查
                current_time = time.time()
                if current_time - self.last_login_check > self.login_check_interval:
                    logger.info(f"[{self.channel_id}] 空闲时间进行登录状态检查...")
                    try:
                        if not self._check_and_ensure_login():
                            self.task_queue.trip(self.channel_id, '空闲登录检查失败，请检查账号凭据或浏览器',
                                                 generation=circuit['generation'])
                    except Exception as e:
                        self.task_queue.trip(self.channel_id, str(e), generation=circuit['generation'])
                        logger.warning(f"[{self.channel_id}] 空闲时登录检查失败: {e}")
                    finally:
                        # 失败也遵守检查间隔，避免单账号模式持续发起登录。
                        self.last_login_check = time.time()
                continue
            except Exception:
                logger.exception(f"[{self.channel_id}] 读取调度队列失败，暂停领取任务")
                time.sleep(1)
                continue

            with self.lock:
                self.busy = True
                self.current_task_id = task.taskid
                self.task_started_at = time.time()
                self.last_progress_at = self.task_started_at
                self.current_phase = TaskPhase.QUEUED
            
            # 处理任务
            retry_task = False
            task.account_failure = False
            try:
                logger.info(f"[{self.channel_id}] 开始处理任务 {task.taskid}")
                code = self._run_task_with_retries(task)
                if code != 0:
                    raise RuntimeError(f"浏览器处理失败，返回码：{code}")
                message = "处理成功"

                with self.lock:
                    self.completed_count += 1
                    self.last_error = ""

                logger.info(f"[{self.channel_id}] 任务 {task.taskid} 处理成功")
            except Exception as e:
                code = -1
                message = f"处理失败: {str(e)}"
                task.account_failure = not isinstance(e, InvalidTaskInputError)

                with self.lock:
                    self.failed_count += 1
                    self.last_error = str(e)

                logger.error(f"[{self.channel_id}] 任务 {task.taskid} 处理失败: {e}")
                logger.error(f"[{self.channel_id}] 错误详情: {traceback.format_exc()}")
            finally:
                try:
                    retry_task = self.finish_callback(task, code, message, self)
                except Exception:
                    logger.exception(f"[{self.channel_id}] Failed to persist final state for task {task.taskid}")
                finally:
                    with self.lock:
                        self.busy = False
                        self.current_task_id = None
                        self.task_started_at = None
                        self.last_progress_at = None
                        self.current_phase = TaskPhase.QUEUED
                        self.restart_requested = False
                        self.recovery_requested = False
                    self.task_queue.task_done(self.channel_id, retry_task=task if retry_task else None)

    def _run_task_with_retries(self, task):
        validate_input_image(task.inputpath)
        for attempt in range(self.browser_retry_count + 1):
            try:
                if self.task_queue.account_state(self.account_key)['is_open']:
                    raise RuntimeError('账号已熔断，任务将切换到其他账号')
                self._check_recovery_requested()
                self._ensure_browser()
                return self._run_task(task)
            except Exception as exc:
                if (attempt >= self.browser_retry_count or not self._is_retryable_browser_error(exc)
                        or self.task_queue.account_state(self.account_key)['is_open']):
                    raise

                task.retry_count += 1
                logger.warning(
                    f"[{self.channel_id}] Recoverable browser error for task {task.taskid}; "
                    f"retrying once after reconnect: {exc}"
                )
                self._reconnect_browser(str(exc))

        raise RuntimeError(f"Task {task.taskid} exhausted browser retries")

    def _click_element(self, element):
        """点击元素，普通点击失败时回退到 JS 点击。"""
        try:
            element.click()
        except Exception:
            element.click(by_js=True)

    def _upload_image(self, input_path):
        """使用文件控件上传，兼容新版按钮及旧版页面。"""
        path = str(Path(input_path).resolve())
        if not Path(path).is_file():
            raise InvalidTaskInputError('上传图片不存在')
        file_input = self.page.ele('css:input#FileInput-Field[type=file]', timeout=5)
        if file_input:
            # CDP 设置文件会触发 input/change，不重复派发以免重复提交。
            file_input.input(path)
            logger.info(f'[{self.channel_id}] 已通过 FileInput-Field 提交图片')
            return
        for selector in ('css:.vk-dropzone-button', 'css:.FileInput-click_to_upload',
                         'DRAG IMAGE HERE TO BEGIN', 'PICK IMAGE TO VECTORIZE'):
            entry = self.page.ele(selector, timeout=2)
            if entry and entry.states.has_rect:
                entry.click.to_upload(path)
                logger.info(f'[{self.channel_id}] 已通过上传入口 {selector} 提交图片')
                return
        raise RetryableBrowserError('Vectorizer upload entry is missing or not visible')

    def _snapshot_download_files(self):
        """记录下载目录当前文件状态，用于后续识别新下载文件。"""
        folder = Path(self.temp_folder)
        if not folder.exists():
            return {}

        snapshot = {}
        search_roots = [folder]
        for search_root in search_roots:
            if not search_root.exists():
                continue
            for path in search_root.rglob('*'):
                if not path.is_file():
                    continue
                try:
                    snapshot[str(path)] = path.stat().st_mtime
                except OSError:
                    continue
        return snapshot

    def _find_downloaded_file(self, before_files, expected_names, expected_stem, fmt):
        """按实际下载目录兜底查找新下载完成的文件。"""
        folder = Path(self.temp_folder)
        if not folder.exists():
            return None

        candidates = []
        ignored_suffixes = {'.crdownload', '.tmp', '.download'}
        for path in folder.rglob('*'):
            if not path.is_file():
                continue
            if path.suffix.lower() in ignored_suffixes:
                continue

            try:
                stat = path.stat()
            except OSError:
                continue

            if path.name in expected_names:
                return str(path)

            old_mtime = before_files.get(str(path))
            is_new_or_changed = old_mtime is None or stat.st_mtime > old_mtime
            has_expected_name = path.stem.startswith(expected_stem)
            if is_new_or_changed and path.suffix.lower() == f'.{fmt}' and has_expected_name:
                candidates.append((stat.st_mtime, str(path)))
            elif is_new_or_changed and path.suffix.lower() == f'.{fmt}':
                candidates.append((stat.st_mtime, str(path)))

        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def _find_format_button(self, fmt, timeout=15):
        selectors = [
            f'#file_format_{fmt}',
            f'xpath://input[@id="file_format_{fmt}"]',
            f'xpath://label[@for="file_format_{fmt}"]',
            f'text:{fmt.upper()}',
            f'text:{fmt}',
        ]
        deadline = time.time() + timeout
        while time.time() < deadline:
            for selector in selectors:
                try:
                    ele = self.page.ele(selector, timeout=0.5)
                except Exception:
                    ele = None
                if ele:
                    return ele
            time.sleep(0.5)
        return None

    def _trigger_export_download_fast(self, submit_button, save_path, download_stem, fmt):
        """Trigger an export without holding the shared settings lock during file I/O."""
        browser = self.page.browser
        script_timeout = min(DOWNLOAD_SCRIPT_TIMEOUT, max(2, self.timeout))
        event_timeout = min(DOWNLOAD_EVENT_TIMEOUT, max(2, self.export_timeout))
        result_timeout = min(DOWNLOAD_RESULT_TIMEOUT, max(10, self.export_timeout))

        monitored_js = """
            const top = document.querySelector('#Options-SubmitTop');
            if (top) {
                top.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                return 'Options-SubmitTop';
            }
            if (window.jQuery) {
                const target = window.jQuery('#Options-SubmitRecaptcha, #Options-Submit').filter(':visible').first();
                if (target.length) {
                    target.trigger('click');
                    return target.attr('id') || 'jquery-target';
                }
            }
            const target = document.querySelector('#Options-SubmitRecaptcha, #Options-Submit');
            if (target) {
                target.click();
                return target.id || 'clicked-target';
            }
            return '';
        """
        visible_js = """
            const isVisible = el => {
                if (!el) return false;
                const style = window.getComputedStyle(el);
                return style && style.display !== 'none' && style.visibility !== 'hidden' && el.offsetParent !== null;
            };
            const top = document.querySelector('#Options-SubmitTop');
            if (isVisible(top)) {
                top.scrollIntoView({block: 'center', inline: 'center'});
                top.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                return 'Options-SubmitTop';
            }
            if (window.jQuery) {
                const target = window.jQuery('#Options-SubmitRecaptcha, #Options-Submit').filter(':visible').first();
                if (target.length) {
                    target[0].scrollIntoView({block: 'center', inline: 'center'});
                    target.trigger('click');
                    return target.attr('id') || 'jquery-target';
                }
            }
            const target = Array.from(document.querySelectorAll('#Options-SubmitRecaptcha, #Options-Submit'))
                .find(el => isVisible(el));
            if (target) {
                target.scrollIntoView({block: 'center', inline: 'center'});
                target.click();
                return target.id || 'clicked-target';
            }
            return '';
        """

        def attempt(trigger, method_name):
            started_at = time.monotonic()
            mission = None
            try:
                # The download manager uses shared settings inside this
                # Python process. Release the lock as soon as the browser has
                # emitted the download event; the file transfer can be parallel.
                with VectorizerWorker._download_lock:
                    self.page.set.download_path(save_path)
                    self.page.set.download_file_name(download_stem, suffix=fmt)
                    browser._dl_mgr.set_flag('browser', True)
                    clicked = trigger()
                    if not clicked:
                        browser._dl_mgr.set_flag('browser', None)
                        logger.warning(f"[{self.channel_id}] {method_name} found no download button")
                        return None
                    logger.info(f"[{self.channel_id}] Triggered export download via {method_name}: {clicked}")
                    mission = wait_mission(browser, 'browser', event_timeout)

                if not mission:
                    logger.warning(
                        f"[{self.channel_id}] Download event not detected after "
                        f"{time.monotonic() - started_at:.1f}s ({method_name})"
                    )
                    return None

                mission_result = mission.wait(
                    show=False,
                    timeout=result_timeout,
                    cancel_if_timeout=True,
                )
                if mission_result and os.path.exists(str(mission_result)):
                    logger.info(
                        f"[{self.channel_id}] Download mission returned file after "
                        f"{time.monotonic() - started_at:.1f}s: {mission_result}"
                    )
                    return str(mission_result)
                logger.warning(
                    f"[{self.channel_id}] Download mission finished without a file path "
                    f"after {time.monotonic() - started_at:.1f}s"
                )
            except Exception as e:
                try:
                    browser._dl_mgr.set_flag('browser', None)
                except Exception:
                    pass
                logger.warning(
                    f"[{self.channel_id}] {method_name} download trigger failed after "
                    f"{time.monotonic() - started_at:.1f}s: {e}"
                )
            return None

        downloaded_file = attempt(
            lambda: self.page.run_js(monitored_js, timeout=script_timeout),
            'monitored JS',
        )
        if downloaded_file:
            return downloaded_file

        downloaded_file = attempt(
            lambda: self.page.run_js(visible_js, timeout=script_timeout),
            'page JS',
        )
        if downloaded_file:
            return downloaded_file

        try:
            with VectorizerWorker._download_lock:
                self.page.set.download_path(save_path)
                self.page.set.download_file_name(download_stem, suffix=fmt)
                browser._dl_mgr.set_flag('browser', True)
                self._click_element(submit_button)
                mission = wait_mission(browser, 'browser', event_timeout)
            if mission:
                mission_result = mission.wait(
                    show=False,
                    timeout=result_timeout,
                    cancel_if_timeout=True,
                )
                if mission_result and os.path.exists(str(mission_result)):
                    logger.info(f"[{self.channel_id}] Download mission returned file: {mission_result}")
                    return str(mission_result)
        except Exception as e:
            try:
                browser._dl_mgr.set_flag('browser', None)
            except Exception:
                pass
            logger.warning(f"[{self.channel_id}] Element download trigger failed: {e}")
        return None

    def _trigger_export_download(self, submit_button, save_path=None, download_stem=None, fmt=None):
        if save_path and download_stem and fmt:
            try:
                self.page.set.download_path(save_path)
                self.page.set.download_file_name(download_stem, suffix=fmt)
                browser = self.page.browser
                browser._dl_mgr.set_flag('browser', True)
                clicked = self.page.run_js("""
                    const top = document.querySelector('#Options-SubmitTop');
                    if (top) {
                        top.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                        return 'Options-SubmitTop';
                    }
                    if (window.jQuery) {
                        const target = window.jQuery('#Options-SubmitRecaptcha, #Options-Submit').filter(':visible').first();
                        if (target.length) {
                            target.trigger('click');
                            return target.attr('id') || 'jquery-target';
                        }
                    }
                    const target = document.querySelector('#Options-SubmitRecaptcha, #Options-Submit');
                    if (target) {
                        target.click();
                        return target.id || 'clicked-target';
                    }
                    return '';
                """, timeout=min(DOWNLOAD_SCRIPT_TIMEOUT, max(2, self.timeout)))
                if clicked:
                    logger.info(f"[{self.channel_id}] Triggered export download via monitored JS: {clicked}")
                mission = wait_mission(browser, 'browser', min(8, self.export_timeout))
                if mission:
                    mission_result = mission.wait(
                        show=False,
                        timeout=min(12, self.export_timeout),
                        cancel_if_timeout=True,
                    )
                    if mission_result and os.path.exists(str(mission_result)):
                        logger.info(f"[{self.channel_id}] Download mission returned file: {mission_result}")
                        return str(mission_result)
                    logger.warning(f"[{self.channel_id}] Download mission finished without a file path")
            except Exception as e:
                logger.warning(f"[{self.channel_id}] Monitored JS download failed; falling back to page JS: {e}")

        try:
            result = self.page.run_js("""
                const isVisible = el => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    return style && style.display !== 'none' && style.visibility !== 'hidden' && el.offsetParent !== null;
                };

                const top = document.querySelector('#Options-SubmitTop');
                if (isVisible(top)) {
                    top.scrollIntoView({block: 'center', inline: 'center'});
                    top.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                    return 'Options-SubmitTop';
                }

                if (window.jQuery) {
                    const jqTarget = window.jQuery('#Options-SubmitRecaptcha, #Options-Submit').filter(':visible').first();
                    if (jqTarget.length) {
                        jqTarget[0].scrollIntoView({block: 'center', inline: 'center'});
                        jqTarget.trigger('click');
                        return jqTarget.attr('id') || 'jquery-target';
                    }
                }

                const candidates = Array.from(document.querySelectorAll('#Options-SubmitRecaptcha, #Options-Submit'));
                const target = candidates.find(el => {
                    return isVisible(el);
                });
                if (target) {
                    target.scrollIntoView({block: 'center', inline: 'center'});
                    target.click();
                    return target.id || 'clicked-target';
                }
                return '';
            """, timeout=min(DOWNLOAD_SCRIPT_TIMEOUT, max(2, self.timeout)))
            if result:
                logger.info(f"[{self.channel_id}] Triggered export download via page JS: {result}")
                return None
        except Exception as e:
            logger.warning(f"[{self.channel_id}] JS export trigger failed; falling back to element click: {e}")

        try:
            submit_button.scroll.to_center()
        except Exception:
            pass
        self._click_element(submit_button)
        return None

    def _download_export_file(self, task, final_retry=False):
        """在导出选项页选择格式并下载文件。"""
        self._set_phase(task, TaskPhase.EXPORTING)
        self._check_recovery_requested()
        fmt = Path(task.outputpath).suffix.lstrip('.').lower()
        fmt_btn = self._find_format_button(fmt, timeout=15)
        if not fmt_btn:
            download_link = self.page.ele('#App-DownloadLink', timeout=2)
            href = None
            if download_link:
                try:
                    href = download_link.attr('href')
                except Exception:
                    href = None
            if href:
                logger.warning(f"[{self.channel_id}] Export format option not visible; opening download href directly")
                self.page.get(href)
                fmt_btn = self._find_format_button(fmt, timeout=15)
        if not fmt_btn:
            action = "最终自愈失败：" if final_retry else ""
            raise Exception(f"{action}未找到导出格式选项")

        logger.info(f"[{self.channel_id}] 🟢 已打开导出选项页，选择 {fmt.upper()} 并下载")
        self._click_element(fmt_btn)
        time.sleep(1)

        download_stem = f"{task.taskid}_{Path(task.inputpath).stem}"
        filename = f"{download_stem}.{fmt}"

        # 下载前再确认登录（这一步不占用全局下载锁，可以并发）
        create_account_check = self.page.ele('Create Account', timeout=2)
        if create_account_check and create_account_check.states.has_rect:
            if not self._perform_login():
                raise Exception("下载前重新登录失败")
            time.sleep(2)

        submit_button = (
            self.page.ele('#Options-SubmitTop', timeout=5)
            or self.page.ele('#Options-Submit', timeout=5)
            or self.page.ele('#Options-SubmitRecaptcha', timeout=3)
            or self.page.ele(' DOWNLOAD', timeout=3)
        )
        if not submit_button:
            action = "最终自愈失败：" if final_retry else ""
            raise Exception(f"{action}未找到下载提交按钮")

        # The fast trigger owns the short settings lock. Do not serialize the
        # filesystem wait or the download transfer across workers.
        self._set_browser_download_path()
        before_files = self._snapshot_download_files()
        self._set_phase(task, TaskPhase.DOWNLOADING_RESULT)
        downloaded_file = self._trigger_export_download_fast(
            submit_button,
            save_path=self.temp_folder,
            download_stem=download_stem,
            fmt=fmt,
        )

        if not downloaded_file:
            scan_deadline = time.monotonic() + min(4, max(1, self.export_timeout))
            while time.monotonic() < scan_deadline:
                downloaded_file = self._find_downloaded_file(before_files, {filename}, download_stem, fmt)
                if downloaded_file and os.path.exists(downloaded_file):
                    logger.info(f"[{self.channel_id}] Download file detected in worker folder: {downloaded_file}")
                    break
                time.sleep(0.25)

        if downloaded_file is None and False:
            try:
                self.page.set.download_file_name(download_stem, suffix=f".{fmt}")
            except TypeError:
                self.page.set.download_file_name(filename)
            except Exception as e:
                logger.warning(f"[{self.channel_id}] 设置下载文件名失败，改用浏览器实际文件名: {e}")
            time.sleep(1)

            before_files = self._snapshot_download_files()
            self._trigger_export_download(submit_button)
            self._set_phase(task, TaskPhase.DOWNLOADING_RESULT)

            downloaded_file = None
            scan_deadline = time.time() + min(15, self.export_timeout)
            while time.time() < scan_deadline:
                downloaded_file = self._find_downloaded_file(before_files, {filename}, download_stem, fmt)
                if downloaded_file and os.path.exists(downloaded_file):
                    logger.info(f"[{self.channel_id}] Download file detected by filesystem scan: {downloaded_file}")
                    break
                time.sleep(1)

            mission = None if downloaded_file else self.page.wait.download_begin(timeout=min(5, self.export_timeout))
            if mission:
                try:
                    # DownloadMission.wait() blocks forever when Chrome never
                    # starts the download. Keep this worker available for later
                    # tasks instead of pinning it indefinitely.
                    mission_result = mission.wait(timeout=self.export_timeout, cancel_if_timeout=True)
                    if mission_result and os.path.exists(str(mission_result)):
                        downloaded_file = str(mission_result)
                        logger.info(f"[{self.channel_id}] 下载任务返回文件路径: {downloaded_file}")
                except Exception as e:
                    logger.warning(f"[{self.channel_id}] 读取下载任务结果失败，准备扫描下载目录: {e}")

            if not downloaded_file:
                try:
                    self.page.wait.downloads_done(timeout=min(5, self.export_timeout), cancel_if_timeout=True)
                except TypeError:
                    logger.warning(f"[{self.channel_id}] Download completion wait does not support a timeout")

            if not downloaded_file:
                downloaded_file = self._find_downloaded_file(before_files, {filename}, download_stem, fmt)

        if not downloaded_file or not os.path.exists(downloaded_file):
            action = "最终自愈失败：" if final_retry else ""
            raise Exception(f"{action}下载文件不存在，下载目录: {self.temp_folder}，期望文件名: {filename}")

        downloaded_path = Path(downloaded_file).resolve()
        worker_folder = Path(self.temp_folder).resolve()
        if worker_folder not in downloaded_path.parents:
            raise RuntimeError(f"Downloaded file landed outside worker directory: {downloaded_path}")
        if downloaded_path.stat().st_size <= 0:
            raise RuntimeError(f"Downloaded result is empty: {downloaded_path}")

        os.makedirs(os.path.dirname(task.outputpath), exist_ok=True)
        try:
            os.replace(downloaded_file, task.outputpath)
        except OSError:
            shutil.move(downloaded_file, task.outputpath)

        suffix = "（自愈兜底）" if final_retry else ""
        logger.info(f"[{self.channel_id}] ✅ 任务 {task.taskid} 完成{suffix}！图片已保存到: {task.outputpath}")

    def _run_task(self, task):
        """执行单个任务：上传 -> 等待处理 -> 出现即点击下载-> 保存"""
        self._set_phase(task, TaskPhase.CHECKING_BROWSER)
        logger.info(f"🚀 开始处理任务 {task.taskid}: {task.inputpath}")
        self._ensure_browser()

        # 1) 全局登录状态检查和确保（保留你现有逻辑）
        max_login_retries = 3
        logger.info(f"🔐 检查登录状态 (最大重试{max_login_retries}次)...")
        for retry in range(max_login_retries):
            if self._check_and_ensure_login():
                logger.info(f"✅ 登录状态确认成功，开始处理任务 {task.taskid}")
                break
            else:
                logger.warning(f"⚠️  登录确认失败，重试 {retry + 1}/{max_login_retries}")
                if retry < max_login_retries - 1:
                    time.sleep(5)
                else:
                    logger.error(f"❌ 任务 {task.taskid} 多次登录确认失败，任务中止")
                    raise Exception("登录状态确认失败，无法处理任务")

        # 2) Always return to the upload page. Refreshing a previous result or
        # processing page can leave a hidden upload control matched by text.
        try:
            logger.info("任务开始前返回Vectorizer.ai首页...")
            self.page.get('https://vectorizer.ai/')
            time.sleep(2)
        except Exception as e:
            raise RetryableBrowserError(f'Unable to open Vectorizer upload page: {e}') from e

        # 3) Upload only through a visible entry point. NoRectError means the
        # page is stale or an overlay is still present, so reconnect and retry.
        self._set_phase(task, TaskPhase.UPLOADING)
        logger.info("上传图片到Vectorizer.ai")
        try:
            self._upload_image(task.inputpath)

            self._set_phase(task, TaskPhase.VECTORIZING)
            logger.info("图片已上传，等待处理...")
            time.sleep(5)
        except NoRectError as exc:
            raise RetryableBrowserError(
                'Vectorizer upload entry is not clickable'
            ) from exc
        except RetryableBrowserError:
            raise
        except Exception as e:
            raise Exception(f"上传图片失败: {e}")

        # 3.1) 关闭可能的提示弹窗（沿用你代码）
        _ele = self.page.ele('Cancel', timeout=10)
        if _ele:
            _ele = _ele.after('Ok')
            if _ele:
                _ele.click(by_js=True)

        # 4) 智能等待：轮询下载按钮出现，同时处理可能的登录打断（基于你现有结构改良）
        logger.info("等待Vectorizer.ai处理图片...")
        try:
            logger.info("🔍 开始智能等待：同时监控处理进度和登录状态...")
            download_button = None
            max_wait_cycles = max(1, int(self.task_hang_timeout / 2))

            for cycle in range(max_wait_cycles):
                time.sleep(2)
                self._check_recovery_requested()
                self._touch_progress()

                # 4.1 检测登录打断
                login_btn = self.page.ele('Log In', timeout=1)
                if login_btn and login_btn.states.has_rect:
                    logger.warning(f"🔐 第{cycle+1}次检查：检测到'Log In'按钮，需要重新登录")
                    if self._perform_login():
                        logger.info("✅ 检测到登录需求并自动登录成功")
                        time.sleep(3)
                        continue
                    else:
                        logger.error("❌ 自动登录失败")
                        raise Exception("检测到登录需求但自动登录失败")

                # 4.2 检测下载入口是否出现
                download_button = self.page.ele('#App-DownloadLink', timeout=1)
                if download_button:
                    logger.info(f"✅ 第{cycle+1}次检查：找到下载按钮！")
                    break

                # 4.3 周期日志 & 主动校验登录
                if cycle % 10 == 9:
                    logger.info(f"⏳ 处理进度检查：第{cycle+1}/{max_wait_cycles}次 (已等待{(cycle+1)*2}秒)")
                if cycle % 30 == 29:
                    logger.info(f"🔍 第{cycle+1}次检查：主动验证登录状态...")
                    create_account_check = self.page.ele('Create Account', timeout=2)
                    if create_account_check and create_account_check.states.has_rect:
                        logger.warning("🔐 主动检查发现需要登录")
                        if self._perform_login():
                            logger.info("✅ 主动登录成功")
                            time.sleep(3)
                        else:
                            logger.error("❌ 主动登录失败")
                            raise Exception("主动登录失败")
            else:
                # 超时仍未找到下载入口 → 最后一搏
                logger.error(f"❌ 等待超时：经过{max_wait_cycles*2}秒仍未找到下载按钮")
                logger.info("🔄 最后尝试：检查是否需要登录...")
                if self._check_and_ensure_login():
                    logger.info("✅ 最后登录尝试成功，再次查找下载按钮...")
                    download_button = self.page.ele('#App-DownloadLink', timeout=30)
                    if not download_button:
                        raise Exception("最后登录尝试后仍未找到下载按钮，处理可能失败")
                else:
                    raise Exception("处理超时且最后登录尝试失败")

            # 5) 出现即点击 + 自愈下载流程（重点改造部分）
            logger.info("✅ 找到下载按钮，出现即尝试点击下载...")
            # Export failures are usually deterministic for the current page.
            # Do not occupy a worker for six minutes retrying the same state.
            max_click_cycles = 3
            click_ok = False

            for i in range(max_click_cycles):
                time.sleep(2)

                # 5.1 登录打断自愈
                login_btn = self.page.ele('Log In', timeout=0.5)
                if login_btn and login_btn.states.has_rect:
                    logger.warning(f"🔐 等待点击期间第 {i+1} 次检测到登录需求，尝试自动登录")
                    if not self._perform_login():
                        raise Exception("下载等待期间自动登录失败")
                    time.sleep(3)

                    # 登录后确认是否仍在结果上下文；若丢失则回首页重传
                    _dl = self.page.ele('#App-DownloadLink', timeout=5)
                    _result_hint = self.page.ele('text:Vectorized', timeout=3) or self.page.ele('text:Result', timeout=3)
                    if not _dl and not _result_hint:
                        logger.warning("🔁 重登后疑似上下文丢失，自动重新访问并上传")
                        self.page.get('https://vectorizer.ai/')
                        time.sleep(2)
                        self._upload_image(task.inputpath)
                        logger.info("📤 已自动重新上传，等待处理...")
                        time.sleep(5)
                        download_button = self.page.ele('#App-DownloadLink', timeout=60)
                        if not download_button:
                            logger.info("🕑 重新上传后下载按钮暂未出现，继续循环等待")
                        continue

                # 5.2 每轮刷新引用，避免陈旧元素
                download_button = self.page.ele('#App-DownloadLink', timeout=2)
                if not download_button:
                    if i % 10 == 9:
                        logger.info(f"🔄 第 {i+1} 次：按钮暂不可见，刷新定位中")
                    continue

                # 5.3 出现即点击（必要时 JS），然后在新版导出选项页提交下载
                try:
                    try:
                        download_button.scroll.to_center()
                    except Exception:
                        pass

                    self._click_element(download_button)

                    # 点击结果页下载按钮后，新版页面会跳转到导出选项页。
                    self._download_export_file(task)
                    click_ok = True
                    break
                except Exception as e:
                    logger.warning(f"⚠️ 第 {i+1} 次点击尝试失败：{e}")
                    continue

            # 5.4 进入最终兜底：刷新/重访/重传后再尝试
            if not click_ok:
                logger.error("❌ 多次尝试点击下载失败，进入最后自愈流程")
                try:
                    self.page.refresh()
                    time.sleep(2)
                except Exception:
                    pass

                _dl = self.page.ele('#App-DownloadLink', timeout=10)
                if not _dl:
                    self.page.get('https://vectorizer.ai/')
                    time.sleep(2)
                    self._upload_image(task.inputpath)
                    time.sleep(5)
                    _dl = self.page.ele('#App-DownloadLink', timeout=60)

                if not _dl:
                    raise Exception("下载按钮长时间不可用（自愈失败）")
                else:
                    # 小重试：直接复用上面的点击流程一轮
                    try:
                        _dl.scroll.to_center()
                    except Exception:
                        pass
                    self._click_element(_dl)
                    self._download_export_file(task, final_retry=True)

            # 成功：统一返回 0（与你的服务端契约一致）
            return 0

        except Exception as e:
            # 整段 try 的兜底（保持你原有的错误包装）
            raise Exception(f"等待处理完成失败: {e}")

class VectorizerProcessor:
    """Vectorizer多通道任务调度器"""

    def __init__(self, config_file='config.ini'):
        """初始化调度器"""
        self.config_file = self._resolve_config_file(config_file)
        self.config = self._load_config(self.config_file)
        self.lock = Lock()
        self.success_info = {}
        self.completed_tasks = {}
        self.task_info = {}
        self.process_count = 0
        self.last_task_id = int(time.time() * 1000)
        self.restart_lock = Lock()
        self.restart_in_progress = False

        self.temp_folder = self.config.get('settings', 'temp_folder', fallback='temp')
        self.timeout = self.config.getint('settings', 'timeout', fallback=60)
        self.task_hang_timeout = self.config.getint('settings', 'task_hang_timeout', fallback=DEFAULT_TASK_HANG_TIMEOUT)
        self.browser_retry_count = self.config.getint(
            'settings', 'browser_retry_count', fallback=DEFAULT_BROWSER_RETRY_COUNT
        )
        self.export_timeout = self.config.getint(
            'settings', 'export_timeout', fallback=DEFAULT_EXPORT_TIMEOUT
        )
        self.result_storage = OSSResultStorage(self.config)
        os.makedirs(self.temp_folder, exist_ok=True)
        task_db = self.config.get(
            'settings', 'task_db', fallback=os.path.join(self.temp_folder, 'tasks.sqlite3')
        )
        self.task_store = TaskStore(task_db)
        self.last_task_id = max(self.last_task_id, self.task_store.max_task_id())
        self.recovered_tasks = self.task_store.recover_interrupted()

        self.accounts = load_accounts(self.config)
        self.channel_configs = self._load_channel_configs()
        if not self.channel_configs:
            raise RuntimeError("没有可用的Vectorizer处理通道，请添加并启用账号")
        self.account_health = AccountHealth(Path(self.config_file).resolve().parent / 'account_health.sqlite3')
        self.tasks_queue = AccountQueue(self.channel_configs, self.account_health)

        self.workers = []
        self._start_workers()
        for recovered_task in self.recovered_tasks:
            self.tasks_queue.put(recovered_task)
        if self.recovered_tasks:
            logger.warning(f"Recovered {len(self.recovered_tasks)} interrupted tasks from SQLite")

        logger.info(f"Vectorizer调度器初始化完成，通道数: {len(self.workers)}")

    def _resolve_config_file(self, config_file):
        """兼容旧版cwd配置，并优先把新配置放在脚本同目录。"""
        config_file = str(config_file)
        if os.path.isabs(config_file) or config_file != 'config.ini':
            return config_file
        if os.path.exists(config_file):
            return config_file
        return str(Path(__file__).with_name(config_file))

    def _load_config(self, config_file):
        """加载配置文件"""
        if not os.path.exists(config_file):
            self._create_default_config(config_file)

        config = configparser.ConfigParser(interpolation=None)
        config.read(config_file, encoding='utf-8')
        if not config.has_section('settings'):
            config.add_section('settings')
        return config

    def _create_default_config(self, config_file):
        """创建默认配置文件"""
        config = configparser.ConfigParser(interpolation=None)
        config.add_section('settings')
        config.set('settings', 'browser_port', str(DEFAULT_CHANNELS[0]["browser_port"]))
        config.set('settings', 'timeout', '60')
        config.set('settings', 'task_hang_timeout', str(DEFAULT_TASK_HANG_TIMEOUT))
        config.set('settings', 'browser_retry_count', str(DEFAULT_BROWSER_RETRY_COUNT))
        config.set('settings', 'export_timeout', str(DEFAULT_EXPORT_TIMEOUT))
        config.set('settings', 'temp_folder', 'temp')
        config.set('settings', 'task_db', 'temp/tasks.sqlite3')
        config.set('settings', 'login_check_interval', '300')
        config.set('settings', 'email', DEFAULT_CHANNELS[0]["email"])
        config.set('settings', 'password', DEFAULT_CHANNELS[0]["password"])

        for channel in DEFAULT_CHANNELS:
            section = f"channel:{channel['channel_id']}"
            config.add_section(section)
            config.set(section, 'enabled', 'true')
            config.set(section, 'browser_port', str(channel["browser_port"]))
            config.set(section, 'email', channel["email"])
            config.set(section, 'password', channel["password"])

        with open(config_file, 'w', encoding='utf-8') as f:
            config.write(f)
        logger.info(f"已创建默认配置文件: {config_file}")

    def _safe_path_name(self, value):
        """生成适合用作目录名的通道标识。"""
        return ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in value)

    def _load_channel_configs(self):
        """统一账号布局：每个邮箱恰好三个隔离浏览器。"""
        channels = []
        for account in self.accounts:
            if not account.enabled:
                continue
            section = account.settings_section
            for index, port in enumerate(account.ports, 1):
                channel_id = f"{account.id}_browser_{index}"
                channels.append(VectorizerChannelConfig(
                    channel_id=channel_id, account_id=account.id, account_key=account.key,
                    browser_port=port, email=account.email, password=account.password,
                    cookie=account.cookie,
                    temp_folder=os.path.join(self.temp_folder, self._safe_path_name(channel_id)),
                    timeout=self.config.getint(section, 'timeout', fallback=self.timeout),
                    login_check_interval=self.config.getint(section, 'login_check_interval',
                        fallback=self.config.getint('settings', 'login_check_interval', fallback=300)),
                    task_hang_timeout=self.config.getint(section, 'task_hang_timeout', fallback=self.task_hang_timeout),
                    browser_retry_count=self.config.getint(section, 'browser_retry_count', fallback=self.browser_retry_count),
                    export_timeout=self.config.getint(section, 'export_timeout', fallback=self.export_timeout),
                ))
        return channels

    def _start_workers(self):
        """启动所有可用处理通道。"""
        for channel_config in self.channel_configs:
            try:
                worker = VectorizerWorker(
                    channel_config,
                    self.tasks_queue,
                    self._finish_task,
                    self._request_restart,
                    self._update_task_progress,
                )
                self.workers.append(worker)
            except Exception as e:
                logger.error(f"通道 {channel_config.channel_id} 启动失败: {e}")
                self.tasks_queue.trip(channel_config.channel_id, f'浏览器通道启动失败：{e}')

        if not self.workers:
            raise RuntimeError("没有可用的Vectorizer处理通道，请检查浏览器端口和账号配置")

    def _update_task_progress(self, task, worker, phase):
        started_at = worker.task_started_at or task.created_at
        self.task_store.update(
            task.taskid,
            status='processing',
            phase=phase,
            retry_count=task.retry_count,
            channel_id=worker.channel_id,
            started_at=started_at,
            message='',
        )
        with self.lock:
            info = self.task_info.setdefault(task.taskid, {})
            info.update({
                'inputpath': task.inputpath,
                'outputpath': task.outputpath,
                'input_url': task.input_url,
                'channel_id': worker.channel_id,
                'status': 'processing',
                'phase': phase,
                'retry_count': task.retry_count,
                'created_at': task.created_at,
                'started_at': started_at,
            })

    def _is_retryable_failure(self, message):
        text = str(message or '').lower()
        return (
            'pagedisconnectederror' in text
            or '连接已断开' in text
            or 'browser' in text
            or 'chrome' in text
            or '没有位置' in text
            or 'no position' in text
        )

    def _request_restart(self, worker, reason):
        # 先停止整个账号接单，再让当前浏览器在有界调用返回后退出当前尝试。
        tripped = self.tasks_queue.trip(worker.channel_id, reason)
        logger.error(f"账号 {worker.account_id} {'已熔断' if tripped else '浏览器恢复'}: {reason}")
        worker.recover_from_stall(reason)

    def _finish_task(self, task, code, message, worker):
        """Persist a terminal task result and upload successful output to OSS."""
        if code != 0 and task.account_failure and self.tasks_queue.circuit_enabled:
            self.tasks_queue.trip(worker.channel_id, message, task=task)
            task.retry_count += 1
            task.phase = TaskPhase.QUEUED
            queued_message = f'账号 {worker.account_id} 已熔断，等待其他可用账号。原因：{message}'
            self.task_store.update(task.taskid, status='queued', phase=TaskPhase.QUEUED,
                retry_count=task.retry_count, channel_id=None, started_at=None, finished_at=None,
                message=queued_message, result_json=None)
            with self.lock:
                self.success_info.pop(task.taskid, None)
                self.task_info[task.taskid] = {'status': 'queued', 'phase': TaskPhase.QUEUED,
                    'retry_count': task.retry_count, 'channel_id': None, 'message': queued_message}
            logger.warning(f"任务 {task.taskid} 切换账号：{queued_message}")
            return True
        finished_at = time.time()
        storage_result = None
        if code == 0 and self.result_storage.enabled:
            self._update_task_progress(task, worker, TaskPhase.UPLOADING_RESULT)
            try:
                storage_result = self.result_storage.upload(task.taskid, task.outputpath)
                logger.info(f"Task {task.taskid} uploaded to OSS: {storage_result['object_key']}")
            except Exception as exc:
                code = -1
                message = f'OSS upload failed: {exc}'
                logger.exception(f'Task {task.taskid} OSS upload failed')

        status = 'success' if code == 0 else 'failed'
        phase = TaskPhase.SUCCESS if code == 0 else TaskPhase.FAILED
        retryable = code != 0 and self._is_retryable_failure(message)
        with self.lock:
            self.process_count += 1
            result = {
                "code": code,
                "status": status,
                "retryable": retryable,
                "message": message,
                "channel_id": worker.channel_id,
                "account_id": worker.account_id,
                "created_at": task.created_at,
                "finished_at": finished_at,
                "retry_count": task.retry_count,
            }
            if storage_result:
                result.update({
                    'result_url': storage_result['url'],
                    'result_object_key': storage_result['object_key'],
                    'result_size': storage_result['size'],
                    'result_storage': 'oss',
                })
            self.success_info[task.taskid] = result
            self.task_info[task.taskid] = {
                "inputpath": task.inputpath,
                "outputpath": task.outputpath,
                "input_url": task.input_url,
                "channel_id": worker.channel_id,
                "status": status,
                "phase": phase,
                "retry_count": task.retry_count,
                "created_at": task.created_at,
                "finished_at": finished_at,
            }
            if code == 0:
                self.completed_tasks[task.taskid] = task.outputpath

        self.task_store.update(
            task.taskid,
            status=status,
            phase=phase,
            retry_count=task.retry_count,
            channel_id=worker.channel_id,
            finished_at=finished_at,
            message=message,
            result_json=json.dumps(result, ensure_ascii=False),
        )
        logger.info(f"任务编号：{self.process_count}")
        self.tasks_queue.finish(task)
        return False

    def get_success_info(self):
        """获取处理结果信息"""
        with self.lock:
            return self.success_info.copy()

    def add_task(self, inputpath: str, outputpath: str, input_url=None, fmt='eps') -> int:
        """添加处理任务"""
        validate_input_image(inputpath)
        with self.lock:
            self.last_task_id += 1
            taskid = self.last_task_id
            created_at = time.time()
            self.task_info[taskid] = {
                "inputpath": inputpath,
                "outputpath": outputpath,
                "input_url": input_url,
                "status": 'queued',
                "phase": TaskPhase.QUEUED,
                "retry_count": 0,
                "created_at": created_at,
            }

        task = VectorizerTask(
            taskid, inputpath, outputpath,
            created_at=created_at,
            input_url=input_url,
        )
        self.task_store.create(
            task,
            input_url=input_url,
            max_retries=self.browser_retry_count,
        )
        self.tasks_queue.put(task)

        logger.info(f"添加任务 {taskid}: {inputpath}")
        return taskid

    def get_task_result(self, taskid: int):
        """查询单个任务结果。"""
        with self.lock:
            result = self.success_info.get(taskid)
            if result:
                return result.copy()

        row = self.task_store.get(taskid)
        if not row:
            return None
        if row.get('result_json'):
            try:
                return json.loads(row['result_json'])
            except (TypeError, ValueError):
                pass
        return {
            'code': 1,
            'status': row.get('status', 'processing'),
            'phase': row.get('phase', TaskPhase.QUEUED),
            'retry_count': row.get('retry_count', 0),
            'channel_id': row.get('channel_id'),
            'message': row.get('message') or '任务处理中',
            'created_at': row.get('created_at'),
        }

    def get_completed_output(self, taskid: int):
        """获取已完成任务的输出文件路径。"""
        with self.lock:
            output_path = self.completed_tasks.get(taskid)
            if output_path:
                return output_path
        row = self.task_store.get(taskid)
        if row and row.get('status') == 'success':
            return row.get('output_path')
        return None

    def get_status(self):
        """获取系统状态"""
        worker_statuses = [worker.get_status() for worker in self.workers]
        active_workers = sum(1 for worker in worker_statuses if worker["busy"])

        summary = self.task_store.summary()
        circuits = self.account_health.snapshot()
        account_statuses = [{'id': a.id, 'key': a.key, 'email': mask_email(a.email), 'enabled': a.enabled,
            'browser_ports': a.ports, 'browser_count': 3,
            'circuit_open': bool(circuits.get(a.key, {}).get('is_open')),
            'circuit_reason': circuits.get(a.key, {}).get('reason', '')} for a in self.accounts]
        available = sum(a['enabled'] and not a['circuit_open'] for a in account_statuses)
        with self.lock:
            return {
                "queue_size": self.tasks_queue.qsize(),
                "processing": active_workers > 0,
                "active_workers": active_workers,
                "worker_count": len(worker_statuses),
                "completed_tasks": summary.get('success', 0),
                "failed_tasks": summary.get('failed', 0),
                "queued_tasks": summary.get('queued', 0),
                "processing_tasks": summary.get('processing', 0),
                "process_count": self.process_count,
                "workers": worker_statuses,
                "accounts": account_statuses,
                "available_accounts": available,
                "circuit_open_accounts": sum(a['circuit_open'] for a in account_statuses),
                "waiting_for_accounts": available == 0 and self.tasks_queue.qsize() > 0,
                "scheduler": "account_round_robin",
            }

# 导入模块不建立浏览器连接，便于独立测试与打包验证。
processor = None

# 创建Flask应用
app = Flask(__name__)
CORS(app)
max_upload_mb = 1024


def initialize_processor(config_file='config.ini'):
    global processor, max_upload_mb
    processor = VectorizerProcessor(config_file)
    max_upload_mb = processor.config.getint('settings', 'max_upload_mb', fallback=1024)
    app.config['MAX_CONTENT_LENGTH'] = max_upload_mb * 1024 * 1024 if max_upload_mb > 0 else None
    return processor

@app.errorhandler(RequestEntityTooLarge)
def handle_large_upload(error):
    return jsonify({
        'code': -1,
        'message': f'上传文件过大，当前限制为 {max_upload_mb} MB'
    }), 413

@app.errorhandler(BadRequest)
def handle_bad_upload_request(error):
    logger.warning(
        'Malformed upload request: remote=%s content_type=%r content_length=%s error=%s',
        request.remote_addr,
        request.headers.get('Content-Type'),
        request.content_length,
        error.description,
    )
    return jsonify({
        'code': -1,
        'message': 'Malformed multipart upload. Send the file as multipart/form-data with field name "file".'
    }), 400

@app.errorhandler(UnsupportedMediaType)
def handle_unsupported_upload_media_type(error):
    return jsonify({
        'code': -1,
        'message': 'Use multipart/form-data with the image in the "file" field.'
    }), 415

def _create_output_path(fmt):
    fmt = (fmt or 'eps').lower()
    if fmt not in ('eps', 'svg'):
        fmt = 'eps'
    return fmt, os.path.join(processor.temp_folder, f'{uuid.uuid4()}.{fmt}')

def _download_input_url(input_url, filename=None):
    parsed = urlparse(input_url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError('input_url must be an HTTP or HTTPS URL')
    allowed_hosts = processor.result_storage.allowed_input_hosts | {
        urlparse(processor.result_storage.public_base_url).netloc.lower(),
        urlparse(processor.result_storage.endpoint).netloc.lower(),
    }
    if parsed.netloc.lower() not in allowed_hosts:
        raise ValueError('input_url host is not an approved OSS host')
    suffix = Path(filename or parsed.path).suffix.lower()
    if suffix not in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff'}:
        suffix = '.img'
    input_path = os.path.join(processor.temp_folder, f'{uuid.uuid4()}{suffix}')
    started_at = time.time()
    logger.info(
        'Downloading input_url: remote=%s host=%s filename=%r suffix=%s',
        request.remote_addr,
        parsed.netloc,
        filename,
        suffix,
    )
    try:
        for attempt in range(1, INPUT_DOWNLOAD_MAX_RETRIES + 1):
            try:
                with requests.get(input_url, stream=True, timeout=(15, 300), verify=False) as response:
                    response.raise_for_status()
                    content_length = response.headers.get('Content-Length')
                    if content_length and max_upload_mb > 0 and int(content_length) > max_upload_mb * 1024 * 1024:
                        raise ValueError(f'input_url file exceeds the {max_upload_mb} MB limit')
                    total = 0
                    with open(input_path, 'wb') as output:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if max_upload_mb > 0 and total > max_upload_mb * 1024 * 1024:
                                raise ValueError(f'input_url file exceeds the {max_upload_mb} MB limit')
                            output.write(chunk)
                logger.info(
                    'Downloaded input_url: remote=%s path=%s bytes=%s elapsed=%.2fs',
                    request.remote_addr,
                    input_path,
                    total,
                    time.time() - started_at,
                )
                break
            except ValueError:
                # Size-limit and validation errors are deterministic; retrying
                # them only wastes a worker and may leave repeated large reads.
                raise
            except requests.HTTPError as exc:
                status_code = exc.response.status_code if exc.response is not None else None
                if status_code not in INPUT_DOWNLOAD_RETRY_STATUS_CODES or attempt >= INPUT_DOWNLOAD_MAX_RETRIES:
                    raise
                retry_after = exc.response.headers.get('Retry-After') if exc.response is not None else None
                try:
                    delay = float(retry_after)
                except (TypeError, ValueError):
                    delay = 2 ** (attempt - 1)
                delay = max(1.0, min(delay, 15.0))
                logger.warning(
                    'Temporary input_url download HTTP %s (attempt %s/%s); retrying in %.1fs',
                    status_code, attempt, INPUT_DOWNLOAD_MAX_RETRIES, delay,
                )
                time.sleep(delay)
            except requests.RequestException as exc:
                if attempt >= INPUT_DOWNLOAD_MAX_RETRIES:
                    raise
                delay = min(15.0, float(2 ** (attempt - 1)))
                logger.warning(
                    'Temporary input_url download error (attempt %s/%s); retrying in %.1fs: %s',
                    attempt, INPUT_DOWNLOAD_MAX_RETRIES, delay, exc,
                )
                time.sleep(delay)
    except Exception:
        try:
            os.remove(input_path)
        except OSError:
            pass
        raise
    return input_path

@app.route('/healthz', methods=['GET'])
def healthz():
    """Liveness probe: return 200 while the Flask process can answer."""
    return jsonify({'code': 0, 'status': 'healthy'}), 200

@app.route('/readyz', methods=['GET'])
def readyz():
    """Readiness probe without touching any live browser page."""
    try:
        workers = list(processor.workers)
        live_workers = sum(
            1 for worker in workers
            if worker.worker_thread.is_alive() and worker.watchdog_thread.is_alive()
            and not processor.tasks_queue.account_state(worker.account_key)['is_open']
        )
        task_db_ready = os.path.exists(processor.task_store.path)
        ready = bool(workers) and live_workers > 0 and task_db_ready
        payload = {
            'code': 0 if ready else 1,
            'status': 'ready' if ready else 'not_ready',
            'worker_count': len(workers),
            'live_workers': live_workers,
            'task_db_ready': task_db_ready,
        }
        return jsonify(payload), 200 if ready else 503
    except Exception as exc:
        logger.exception('Readiness probe failed')
        return jsonify({'code': 1, 'status': 'not_ready', 'message': str(exc)}), 503

@app.route('/oss/presign', methods=['POST'])
def oss_presign():
    try:
        payload = request.get_json(silent=True) or {}
        result = processor.result_storage.presign_upload(
            payload.get('filename', 'image.bin'),
            payload.get('content_type', 'application/octet-stream'),
        )
        return jsonify({'code': 0, 'data': result})
    except Exception as exc:
        logger.exception('Failed to create OSS presigned upload')
        return jsonify({'code': -1, 'message': str(exc)}), 500

@app.route('/add_task', methods=['POST'])
def add_task():
    """添加处理任务"""
    try:
        payload = request.get_json(silent=True)
        logger.info(
            'Received add_task request: remote=%s content_type=%r content_length=%s json=%s input_url=%s filename=%r format=%r',
            request.remote_addr,
            request.headers.get('Content-Type'),
            request.content_length,
            bool(payload),
            bool(payload and payload.get('input_url')),
            payload.get('filename') if payload else None,
            payload.get('format') if payload else None,
        )
        if payload and payload.get('input_url'):
            input_path = _download_input_url(payload['input_url'], payload.get('filename'))
            fmt, output_path = _create_output_path(payload.get('format'))
            taskid = processor.add_task(
                input_path,
                output_path,
                input_url=payload['input_url'],
                fmt=fmt,
            )
            logger.info(
                'Added OSS URL task %s: %s; queue_size=%s',
                taskid,
                payload['input_url'],
                processor.tasks_queue.qsize(),
            )
            return jsonify({'code': 0, 'id': taskid, 'taskid': taskid, 'input_storage': 'oss'})

        if not request.mimetype or request.mimetype.lower() != 'multipart/form-data':
            raise UnsupportedMediaType()
        logger.info(
            'Receiving upload: remote=%s content_length=%s content_type=%r',
            request.remote_addr,
            request.content_length,
            request.headers.get('Content-Type'),
        )
        if 'file' not in request.files:
            logger.warning(
                'Multipart upload missing file field: remote=%s content_type=%r content_length=%s',
                request.remote_addr,
                request.headers.get('Content-Type'),
                request.content_length,
            )
            return jsonify({
                'code': -1,
                'message': 'Missing multipart field: file. Verify the request was not truncated by the tunnel.'
            }), 400
            return jsonify({"code": -1, "message": "没有上传文件"})
        
        file = request.files['file']
        if file.filename == '':
            return jsonify({"code": -1, "message": "文件名为空"})
        
        # 保存上传的文件
        filename = str(uuid.uuid4()) + os.path.splitext(file.filename)[1]
        input_path = os.path.join(processor.temp_folder, filename)
        file.save(input_path)
        
        # 设置输出路径（根据前端传入的 format 动态决定后缀）
        fmt = (request.form.get('format') or 'eps').lower()
        if fmt not in ('eps', 'svg'):
            fmt = 'eps'
        output_filename = str(uuid.uuid4()) + f'.{fmt}'
        output_path = os.path.join(processor.temp_folder, output_filename)
        
        # 添加任务
        taskid = processor.add_task(input_path, output_path, fmt=fmt)
        
        return jsonify({"code": 0, "id": taskid, "taskid": taskid})  # 兼容美图API格式
        
    except (BadRequest, RequestEntityTooLarge, UnsupportedMediaType):
        raise
    except requests.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else 502
        logger.warning(f"Input URL download failed with HTTP {status_code}: {e}")
        return jsonify({"code": -1, "message": f'Unable to download input_url: {e}'}), status_code
    except ValueError as e:
        logger.warning(f"Invalid add_task request: {e}")
        return jsonify({"code": -1, "message": str(e)}), 400
    except Exception as e:
        logger.exception(f"添加任务失败: {e}")
        return jsonify({"code": -1, "message": str(e)}), 500

@app.route('/try_get', methods=['GET'])
def try_get():
    """查询任务状态"""
    try:
        # 兼容两种参数名
        taskid = request.args.get('taskid') or request.args.get('id')
        if not taskid:
            return jsonify({"code": -1, "message": "缺少任务ID参数"})
        
        taskid = int(taskid)
        
        if not processor.task_store.get(taskid):
            return jsonify({
                "code": 404,
                "status": "not_found",
                "message": "Task ID does not exist or has expired",
            }), 404

        result = processor.get_task_result(taskid)
        if result:
            return jsonify(result)
        else:
            return jsonify({"code": 1, "message": "任务处理中"})
            
    except Exception as e:
        logger.error(f"查询任务状态失败: {e}")
        return jsonify({"code": -1, "message": str(e)})

@app.route('/get_image', methods=['GET'])
def get_image():
    """下载处理后的图片"""
    try:
        # 兼容两种参数名
        taskid = request.args.get('taskid') or request.args.get('id')
        if not taskid:
            abort(400)
        
        taskid = int(taskid)
        
        result = processor.get_task_result(taskid)
        if not result:
            abort(404)

        if result["code"] != 0:
            abort(404)
        
        output_path = processor.get_completed_output(taskid)
        if output_path and os.path.exists(output_path):
            return send_file(output_path, as_attachment=True)
        
        abort(404)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"下载图片失败: {e}")
        abort(500)

@app.route('/status', methods=['GET'])
def get_system_status():
    """获取系统状态"""
    try:
        status = processor.get_status()
        return jsonify({"code": 0, "data": status})
    except Exception as e:
        logger.error(f"获取系统状态失败: {e}")
        return jsonify({"code": -1, "message": str(e)})

if __name__ == '__main__':
    configure_logging()
    initialize_processor()
    logger.info("启动Vectorizer服务器...")
#    app.run(debug=False, host="0.0.0.0", port=7090, ssl_context='adhoc')
    app.run(debug=False, host="0.0.0.0", port=7090)
