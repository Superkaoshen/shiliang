"""账号布局、持久化熔断与按账号轮询的任务队列。"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path
import queue
import sqlite3
import threading
import time


BROWSERS_PER_ACCOUNT = 3
RESERVED_PORTS = {5000, 7070, 7090}


@dataclass
class Account:
    id: str
    key: str
    email: str
    password: str
    enabled: bool
    sections: list[str]
    ports: list[int]
    settings_section: str
    cookie: str = ""


def load_accounts(parser):
    """按邮箱归组，兼容旧版一个邮箱配置多个 channel 的格式。"""
    sections = [s for s in parser.sections() if s.lower().startswith("channel:")]
    if not sections and parser.get("settings", "email", fallback="").strip():
        sections = ["settings"]
    groups = {}
    for section in sections:
        email = parser.get(section, "email", fallback="").strip()
        account_id = section.split(":", 1)[1] if ":" in section else "default"
        identity = email.casefold() or "unconfigured:" + account_id
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        enabled = parser.getboolean(section, "enabled", fallback=True)
        password = parser.get(section, "password", fallback="")
        cookie = parser.get(section, "cookie", fallback="").strip()
        if key not in groups:
            groups[key] = Account(account_id, key, email, password, enabled, [], [], section, cookie)
        account = groups[key]
        # 优先使用启用通道的配置，保留第一个通道编号作为账号编号。
        if enabled and not account.enabled:
            account.password = password
            account.cookie = cookie
            account.settings_section = section
        if enabled and account.enabled and password and account.password and password != account.password:
            raise ValueError(f"账号 {account.id} 的多个通道密码不一致，请先编辑统一密码。")
        if enabled and account.enabled and cookie and account.cookie and cookie != account.cookie:
            raise ValueError(f"账号 {account.id} 的多个通道 Cookie 不一致，请先编辑统一 Cookie。")
        if enabled and not account.cookie and cookie:
            account.cookie = cookie
        account.enabled = account.enabled or enabled
        account.sections.append(section)
        raw_ports = parser.get(section, "browser_ports", fallback="")
        ports = ([int(p.strip()) for p in raw_ports.split(",") if p.strip()] if raw_ports else
                 [parser.getint(section, "browser_port", fallback=9222 + len(groups) - 1)])
        for port in ports:
            if port not in account.ports:
                account.ports.append(port)
    owners = {}
    for account in groups.values():
        if len(account.ports) > BROWSERS_PER_ACCOUNT:
            raise ValueError(f"账号 {account.id} 已配置超过 3 个浏览器端口，请先整理配置。")
        for port in account.ports:
            if not 1024 <= port <= 65535 or port in RESERVED_PORTS:
                raise ValueError(f"账号 {account.id} 的浏览器端口 {port} 无效。")
            if port in owners and owners[port] != account.key:
                raise ValueError(f"浏览器端口 {port} 被不同账号重复使用。")
            owners[port] = account.key
    # 先预留所有旧端口，再补齐到三个，防止扩容抢占另一账号已有浏览器。
    for account in groups.values():
        port = 9222
        while len(account.ports) < BROWSERS_PER_ACCOUNT:
            while port in owners or port in RESERVED_PORTS:
                port += 1
            if port > 65535:
                raise ValueError("没有可用的浏览器端口。")
            account.ports.append(port)
            owners[port] = account.key
    return list(groups.values())


class AccountHealth:
    """独立状态库，不修改原业务 tasks 表；事务协调 GUI 与服务进程。"""
    def __init__(self, path):
        self.path = str(Path(path).resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS circuits (
                account_key TEXT PRIMARY KEY, is_open INTEGER NOT NULL DEFAULT 0,
                generation INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
                opened_at REAL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS attempts (
                taskid INTEGER NOT NULL, account_key TEXT NOT NULL,
                generation INTEGER NOT NULL,
                PRIMARY KEY (taskid, account_key, generation))""")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def snapshot(self):
        with self.connect() as connection:
            return {row["account_key"]: dict(row) for row in connection.execute("SELECT * FROM circuits")}

    def trip(self, key, reason, generation=None, taskid=None):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR IGNORE INTO circuits(account_key) VALUES (?)", (key,))
            current = connection.execute("SELECT generation FROM circuits WHERE account_key=?", (key,)).fetchone()[0]
            attempt_generation = current if generation is None else generation
            if taskid is not None:
                connection.execute("INSERT OR IGNORE INTO attempts VALUES (?,?,?)", (taskid, key, attempt_generation))
            # 解除熔断后，旧任务的迟到失败不得再次关闭新一代账号。
            if attempt_generation != current:
                return False
            connection.execute("UPDATE circuits SET is_open=1, reason=?, opened_at=? WHERE account_key=?",
                               (str(reason)[:1500], time.time(), key))
            return True

    def reset(self, key):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR IGNORE INTO circuits(account_key) VALUES (?)", (key,))
            connection.execute("UPDATE circuits SET is_open=0, generation=generation+1, reason='', opened_at=NULL WHERE account_key=?", (key,))

    def recover_single_account(self, keys):
        """单账号启动时解除历史熔断，更新代次以允许旧排队任务恢复。"""
        keys = set(keys)
        if len(keys) == 1:
            key = next(iter(keys))
            with self.connect() as connection:
                connection.execute("UPDATE circuits SET is_open=0, generation=generation+1, reason='', opened_at=NULL WHERE account_key=? AND is_open=1", (key,))

    def failed_attempts(self, taskid):
        with self.connect() as connection:
            return {(r["account_key"], r["generation"]) for r in connection.execute(
                "SELECT account_key,generation FROM attempts WHERE taskid=?", (taskid,))}

    def forget_task(self, taskid):
        with self.connect() as connection:
            connection.execute("DELETE FROM attempts WHERE taskid=?", (taskid,))


class AccountQueue:
    """只向空闲且未熔断的账号分配任务，账号与账号内浏览器各自轮询。"""
    def __init__(self, channels, health):
        self.health = health
        self.condition = threading.Condition(threading.RLock())
        self.accounts = {}
        self.channel_accounts = {}
        for channel in channels:
            self.accounts.setdefault(channel.account_key, []).append(channel.channel_id)
            self.channel_accounts[channel.channel_id] = channel.account_key
        self.order = list(self.accounts)
        self.circuit_enabled = len(self.order) > 1
        self.health.recover_single_account(self.order)
        self.cursor = 0
        self.browser_cursor = {key: 0 for key in self.order}
        self.pending = deque()
        self.pending_ids = set()
        self.active = {}
        self.waiting = set()
        self.failures = {}
        self.circuits = {}
        self.checked_at = 0
        self._refresh(force=True)

    def _refresh(self, force=False):
        now = time.monotonic()
        if force or now - self.checked_at >= 0.25:
            self.circuits = self.health.snapshot()
            self.checked_at = now

    def account_state(self, key):
        with self.condition:
            self._refresh()
            state = self.circuits.get(key, {})
            return {"is_open": bool(state.get("is_open", False)), "generation": state.get("generation", 0),
                    "reason": state.get("reason", ""), "opened_at": state.get("opened_at")}

    def put(self, task):
        with self.condition:
            if task.taskid in self.pending_ids or any(lease[0] == task.taskid for lease in self.active.values()):
                raise ValueError(f"任务 {task.taskid} 已经在等待队列中")
            self.failures[task.taskid] = self.health.failed_attempts(task.taskid)
            self.pending.append(task)
            self.pending_ids.add(task.taskid)
            self.condition.notify_all()

    def qsize(self):
        with self.condition:
            return len(self.pending)

    def _next_assignment(self):
        for task in self.pending:
            failures = self.failures.get(task.taskid, set())
            for step in range(len(self.order)):
                index = (self.cursor + step) % len(self.order)
                key = self.order[index]
                state = self.circuits.get(key, {})
                generation = state.get("generation", 0)
                if self.circuit_enabled and (state.get("is_open") or (key, generation) in failures):
                    continue
                channels = self.accounts[key]
                for offset in range(len(channels)):
                    browser_index = (self.browser_cursor[key] + offset) % len(channels)
                    channel = channels[browser_index]
                    if channel in self.waiting and channel not in self.active:
                        return task, channel, key, generation, index, browser_index
        return None

    def get_for(self, channel, timeout=0.5):
        deadline = time.monotonic() + timeout
        with self.condition:
            if channel in self.active:
                raise RuntimeError("同一浏览器不能并发领取两个任务")
            self.waiting.add(channel)
            self.condition.notify_all()
            try:
                while True:
                    self._refresh()
                    choice = self._next_assignment()
                    if choice and choice[1] == channel:
                        task, _, key, generation, account_index, browser_index = choice
                        self.pending.remove(task)
                        self.pending_ids.remove(task.taskid)
                        self.active[channel] = (task.taskid, generation)
                        task.account_generation = generation
                        task.account_key = key
                        self.cursor = (account_index + 1) % len(self.order)
                        self.browser_cursor[key] = (browser_index + 1) % len(self.accounts[key])
                        self.condition.notify_all()
                        return task
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise queue.Empty()
                    self.condition.wait(min(remaining, 0.25))
            finally:
                self.waiting.discard(channel)
                self.condition.notify_all()

    def task_done(self, channel, retry_task=None):
        with self.condition:
            self.active.pop(channel)
            if retry_task is not None:
                self.put(retry_task)
            self.condition.notify_all()

    def trip(self, channel, reason, task=None, generation=None):
        with self.condition:
            if not self.circuit_enabled:
                return False
            key = self.channel_accounts[channel]
            if task is not None:
                generation = task.account_generation
            elif generation is None and channel in self.active:
                generation = self.active[channel][1]
            result = self.health.trip(key, reason, generation, task.taskid if task is not None else None)
            if task is not None:
                self.failures.setdefault(task.taskid, set()).add((key, generation))
            self._refresh(force=True)
            self.condition.notify_all()
            return result

    def finish(self, task):
        with self.condition:
            self.failures.pop(task.taskid, None)
            self.health.forget_task(task.taskid)
