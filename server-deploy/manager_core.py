"""桌面管理器的配置、进程和状态逻辑，不依赖界面。"""

from __future__ import annotations

import base64
import configparser
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil
import requests
import yaml
from account_pool import AccountHealth, BROWSERS_PER_ACCOUNT, RESERVED_PORTS, load_accounts


SERVICE_PORT = 7090
LOCAL_API = f"http://127.0.0.1:{SERVICE_PORT}"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def atomic_write(path: Path, content: str, backup=False):
    """同目录原子替换，避免写入中断导致配置损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if backup and path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ValueError(f"无法读取 {path.name}，请检查文件或从备份恢复。") from exc


def protect(value: str, decrypt=False) -> str:
    """使用 Windows 当前用户的 DPAPI 保护本机保存的密钥。"""
    if not value:
        return ""
    if os.name != "nt":
        raise RuntimeError("本机密钥保存功能需要 Windows。")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    raw = base64.b64decode(value) if decrypt else value.encode("utf-8")
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise RuntimeError("密钥解密失败，请在此 Windows 用户下重新填写密钥。" if decrypt else "无法加密保存密钥。")
    try:
        result = ctypes.string_at(target.data, target.size)
        return result.decode("utf-8") if decrypt else base64.b64encode(result).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


def user_env(name):
    if os.environ.get(name):
        return os.environ[name]
    if os.name == "nt":
        import winreg
        for root, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(root, key) as handle:
                    return str(winreg.QueryValueEx(handle, name)[0])
            except OSError:
                pass
    return ""


class ConfigStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / "config.ini"
        self.settings_path = self.root / "manager_settings.json"
        self.lock = threading.RLock()

    def read(self):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.path, encoding="utf-8-sig")
        return parser

    def settings(self):
        return read_json(self.settings_path, {})

    def save_settings(self, changes):
        with self.lock:
            settings = self.settings()
            settings.update(changes)
            atomic_write(self.settings_path, json.dumps(settings, ensure_ascii=False, indent=2), backup=True)

    def write(self, parser):
        from io import StringIO
        stream = StringIO()
        parser.write(stream)
        atomic_write(self.path, stream.getvalue(), backup=True)

    def accounts(self):
        parser = self.read()
        accounts = load_accounts(parser)
        circuit_enabled = sum(a.enabled for a in accounts) > 1
        health_path = self.root / "account_health.sqlite3"
        health = AccountHealth(health_path).snapshot() if health_path.exists() else {}
        return [{"id": a.id, "key": a.key, "email": a.email, "enabled": a.enabled,
                 "port": a.ports[0], "ports": a.ports, "browser_count": BROWSERS_PER_ACCOUNT,
                 "password_set": bool(a.password), "cookie_set": bool(a.cookie),
                 "circuit_open": circuit_enabled and bool(health.get(a.key, {}).get("is_open")),
                 "circuit_reason": health.get(a.key, {}).get("reason", "") if circuit_enabled else ""}
                for a in accounts]

    def reset_account(self, account_id):
        account = next((a for a in load_accounts(self.read()) if a.id == account_id), None)
        if not account:
            raise ValueError("账号不存在。")
        AccountHealth(self.root / "account_health.sqlite3").reset(account.key)

    def save_account(self, email, password="", account_id=None, enabled=True, port=None, cookie=""):
        email = email.strip()
        cookie = cookie.strip()
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise ValueError("请输入有效邮箱地址。")
        if any(c in password or c in cookie for c in "\r\n\x00"):
            raise ValueError("密码和 Cookie 不能包含换行或空字符。")
        if cookie and not re.fullmatch(r"VK=[^;\s]+(?:;\s*[^=;\s]+=[^;\s]+)*", cookie):
            raise ValueError("Cookie 格式应为 VK=值，可选用分号追加其他 Cookie。")
        if not email and not cookie:
            raise ValueError("请填写邮箱或 VK Cookie。")
        with self.lock:
            parser = self.read()
            accounts = load_accounts(parser)
            ids = {section.split(":", 1)[1] for section in parser.sections() if section.lower().startswith("channel:")}
            existing = next((a for a in accounts if a.id == account_id), None)
            if account_id is None:
                number = 1
                while f"account_{number}" in ids:
                    number += 1
                account_id = f"account_{number}"
            elif existing is None:
                raise ValueError("账号已不存在，请刷新列表。")
            if email and any(a.email.casefold() == email.casefold() and a.id != account_id for a in accounts):
                raise ValueError("该邮箱已经存在；每个账号会自动提供 3 个浏览器，无需重复添加。")
            section = existing.sections[0] if existing else "channel:" + account_id
            if existing is None and not (password or cookie):
                raise ValueError("新账号需要填写密码或 VK Cookie。")
            used = {p for a in accounts if a.id != account_id for p in a.ports} | RESERVED_PORTS
            identity_changed = existing is not None and email and existing.email.casefold() != email.casefold()
            if identity_changed:
                # 换邮箱时使用全新浏览器资料，避免误用上一个邮箱的登录会话。
                used.update(existing.ports)
            if port is not None and (not 1024 <= int(port) <= 65535 or int(port) in used):
                raise ValueError("浏览器端口无效或已被其他账号使用。")
            ports = list(existing.ports) if existing and not identity_changed else []
            if port is not None:
                ports = [int(port)] + [p for p in ports if p != int(port)][:2]
            candidate = 9222
            while len(ports) < BROWSERS_PER_ACCOUNT:
                while candidate in used or candidate in ports:
                    candidate += 1
                if candidate > 65535:
                    raise ValueError("没有可用的浏览器端口。")
                ports.append(candidate)
            for account in accounts:
                parser.set(account.sections[0], "browser_ports", ",".join(map(str, account.ports)))
            if not parser.has_section("settings"):
                parser["settings"] = {"temp_folder": "temp", "task_db": "temp/tasks.sqlite3"}
            if not parser.has_section(section):
                parser.add_section(section)
            for member in existing.sections if existing else [section]:
                if email:
                    parser.set(member, "email", email)
                parser.set(member, "enabled", str(bool(enabled)).lower())
                # 多个旧通道只在首节记录完整端口列表。
                parser.remove_option(member, "browser_ports")
                parser.set(member, "browser_port", str(ports[0]))
                if password:
                    parser.set(member, "password", password)
                if cookie:
                    parser.set(member, "cookie", cookie)
            parser.set(section, "browser_ports", ",".join(map(str, ports)))
            load_accounts(parser)  # 写盘前完整校验，防止破坏另一个账号的布局。
            self.write(parser)
            return account_id

    def delete_account(self, account_id):
        with self.lock:
            parser = self.read()
            accounts = load_accounts(parser)
            account = next((a for a in accounts if a.id == account_id), None)
            if account is None:
                raise ValueError("账号已不存在。")
            for other in accounts:
                if other.id != account_id:
                    parser.set(other.sections[0], "browser_ports", ",".join(map(str, other.ports)))
            for section in account.sections:
                if section == "settings":
                    for key in ("email", "password", "cookie", "browser_port", "browser_ports"):
                        parser.remove_option(section, key)
                else:
                    parser.remove_section(section)
            self.write(parser)

    def storage_environment(self):
        settings = self.settings()
        return {key: (protect(settings.get(key, ""), decrypt=True) or user_env(key))
                for key in ("STORAGE_ACCESS_KEY", "STORAGE_SECRET_KEY")}

    def save_storage(self, enabled, endpoint, bucket, domain, access="", secret=""):
        endpoint, bucket, domain = endpoint.strip(), bucket.strip(), domain.strip()
        if enabled and (not endpoint.startswith("https://") or not bucket):
            raise ValueError("启用 OSS 时请填写 HTTPS Endpoint 和 Bucket。")
        if domain and not domain.startswith("https://"):
            raise ValueError("公网文件域名需以 https:// 开头。")
        with self.lock:
            secrets = {}
            if access.strip():
                secrets["STORAGE_ACCESS_KEY"] = protect(access.strip())
            if secret.strip():
                secrets["STORAGE_SECRET_KEY"] = protect(secret.strip())
            if secrets:
                self.save_settings(secrets)
            parser = self.read()
            if not parser.has_section("oss"):
                parser.add_section("oss")
            for key, value in {"enabled": str(bool(enabled)).lower(), "endpoint": endpoint,
                               "bucket_name": bucket, "public_base_url": domain}.items():
                parser.set("oss", key, value)
            # 新填写的密钥只进入 DPAPI，不写入业务配置明文。
            if access.strip():
                parser.set("oss", "access_key_id", "")
            if secret.strip():
                parser.set("oss", "access_key_secret", "")
            self.write(parser)


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def local_json(url, timeout=2):
    # 本机健康检查不经过用户配置的网络代理。
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(url, timeout=timeout)
        return response.status_code, response.json()


class Manager:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.config = ConfigStore(self.root)
        self.runtime_path = self.root / "manager_runtime.json"
        self.lock = threading.RLock()
        self.note = lambda message: None

    def runtime(self):
        return read_json(self.runtime_path, {})

    def record(self, kind, process, **extra):
        with self.lock:
            state = self.runtime()
            state[kind] = {"pid": process.pid, "created": psutil.Process(process.pid).create_time(), **extra}
            atomic_write(self.runtime_path, json.dumps(state, ensure_ascii=False, indent=2))

    def owned_process(self, kind):
        item = self.runtime().get(kind, {})
        try:
            process = psutil.Process(item["pid"])
            if abs(process.create_time() - item["created"]) < 0.01 and process.is_running():
                args = process.cmdline()
                if kind == "service" and "--service" in args and str(self.root) in args:
                    return process
                if kind == "cloudflare" and item.get("metrics") in args and "tunnel" in args:
                    return process
        except (KeyError, psutil.Error):
            pass
        return None

    def stop(self, kind):
        with self.lock:
            process = self.owned_process(kind)
            if process:
                children = process.children(recursive=True)
                for target in children + [process]:
                    try:
                        target.terminate()
                    except psutil.NoSuchProcess:
                        pass
                _, alive = psutil.wait_procs(children + [process], timeout=8)
                if alive:
                    raise RuntimeError("进程尚未退出，请稍后刷新状态。")
            elif kind == "service" and port_open(SERVICE_PORT):
                raise RuntimeError("7090 端口由管理器以外的程序占用，请先关闭原来的服务窗口。")
            self.note("API 已停止" if kind == "service" else "Cloudflare 已停止")

    def chrome_path(self):
        custom = self.config.settings().get("chrome_path", "")
        candidates = [Path(custom)] if custom else []
        for env, default in (("PROGRAMFILES", "C:/Program Files"),
                             ("PROGRAMFILES(X86)", "C:/Program Files (x86)"), ("LOCALAPPDATA", "")):
            candidates.append(Path(os.environ.get(env, default)) / "Google/Chrome/Application/chrome.exe")
        return next((p for p in candidates if p.is_file()), None)

    def cloudflared_path(self):
        custom = self.config.settings().get("cloudflared_path", "")
        candidates = [Path(custom)] if custom else []
        if getattr(sys, "frozen", False):
            candidates.append(Path(sys._MEIPASS) / "cloudflared.exe")
        candidates += [self.root / "manager_bin/cloudflared.exe", self.root / "cloudflared.exe"]
        found = shutil.which("cloudflared")
        if found:
            candidates.append(Path(found))
        return next((p for p in candidates if p.is_file()), None)

    def preflight(self):
        accounts = [a for a in self.config.accounts() if a["enabled"]]
        if not accounts:
            raise ValueError("请先在“账号管理”中添加并启用至少一个账号。")
        if not self.chrome_path():
            raise ValueError("未找到 Google Chrome，请安装 Chrome 或在设置中选择程序路径。")
        if any(not a["password_set"] or not a["email"] for a in accounts):
            raise ValueError("启用账号的邮箱或密码不完整，请编辑补全。")
        ports = [port for a in accounts for port in a["ports"]]
        if len(ports) != len(set(ports)) or any(p < 1024 or p > 65535 or p in (5000, 7070, 7090) for p in ports):
            raise ValueError("账号浏览器端口重复或无效，请检查配置。")
        parser = self.config.read()
        secrets = self.config.storage_environment()
        if parser.getboolean("oss", "enabled", fallback=False):
            for env, key in (("STORAGE_ACCESS_KEY", "access_key_id"), ("STORAGE_SECRET_KEY", "access_key_secret")):
                if not secrets.get(env) and not parser.get("oss", key, fallback=""):
                    raise ValueError("OSS 密钥未配置，请在“设置”中填写；不需要上传 OSS 时可关闭该选项。")
            if not parser.get("oss", "endpoint", fallback="") or not parser.get("oss", "bucket_name", fallback=""):
                raise ValueError("OSS Endpoint 或 Bucket 未配置，请先完善设置。")
            if not parser.get("oss", "public_base_url", fallback="") and parser.getint("oss", "signed_url_expiration", fallback=0) <= 0:
                raise ValueError("OSS 需要公网文件域名或有效的签名时长，请先完善设置。")
        return accounts, secrets

    def open_browser(self, account):
        chrome = self.chrome_path()
        if not chrome:
            raise ValueError("未找到 Google Chrome。")
        port = account["port"]
        if port_open(port):
            try:
                code, data = local_json(f"http://127.0.0.1:{port}/json/version")
                if code == 200 and data.get("webSocketDebuggerUrl"):
                    return
            except (requests.RequestException, ValueError):
                pass
            raise ValueError(f"账号端口 {port} 已被其他程序占用。")
        profile = self.root / f"chrome-data-vectorizer-{port}"
        subprocess.Popen([str(chrome), f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                          "--no-first-run", "--no-default-browser-check", "--new-window", "https://vectorizer.ai/"],
                         cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def open_account_browsers(self, account):
        if account.get("circuit_open"):
            raise ValueError("该账号已熔断，请修复账号后点击“解除熔断”。")
        for port in account["ports"]:
            self.open_browser({**account, "port": port})

    def start_service(self):
        with self.lock:
            if port_open(SERVICE_PORT):
                code, health = local_json(LOCAL_API + "/healthz")
                if code == 200 and health.get("status") == "healthy":
                    self.note("API 已经运行，无需重复启动")
                    return
                raise ValueError("7090 端口已被其他程序占用。")
            if self.owned_process("service"):
                raise ValueError("API 进程仍在启动，请查看日志或先停止后重试。")
            accounts, secrets = self.preflight()
            for account in accounts:
                if account["circuit_open"]:
                    continue
                self.note(f"准备浏览器通道：{account['id']}")
                self.open_account_browsers(account)
            env = os.environ.copy()
            env.update({k: v for k, v in secrets.items() if v})
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            command = [sys.executable]
            if not getattr(sys, "frozen", False):
                command.append(str(Path(__file__).with_name("desktop_manager.py")))
            command += ["--service", "--data-dir", str(self.root)]
            logs = self.root / "manager_logs"
            logs.mkdir(exist_ok=True)
            with (logs / "service-console.log").open("ab") as output:
                process = subprocess.Popen(command, cwd=self.root, env=env, stdout=output,
                                           stderr=output, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            self.record("service", process)
            self.note("正在启动 API，首次登录可能需要几分钟…")
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("API 启动失败，请查看“运行日志 → API 启动日志”。")
                try:
                    code, body = local_json(LOCAL_API + "/healthz", timeout=1)
                    if code == 200 and body.get("status") == "healthy":
                        self.note("API 已启动，通道状态会自动刷新")
                        return
                except (requests.RequestException, ValueError):
                    pass
                time.sleep(1)
            raise RuntimeError("API 尚未响应，进程仍保留。请检查日志，稍后刷新或停止后重试。")

    def restart_service(self):
        self.preflight()  # 先校验，避免配置错误时关掉仍在运行的服务。
        self.stop("service")
        self.start_service()

    def cloudflare_config(self):
        result = {"mode": "quick", "hostname": "", "tunnel": "", "credentials": ""}
        result.update(self.config.settings().get("cloudflare", {}))
        return result

    def import_cloudflare(self, path):
        path = Path(path)
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        routes = [r for r in data.get("ingress", []) if r.get("hostname")]
        if not data.get("tunnel") or not data.get("credentials-file") or not routes:
            raise ValueError("该 YAML 缺少 tunnel、credentials-file 或 hostname。")
        credentials = Path(os.path.expandvars(str(data["credentials-file"]))).expanduser()
        if not credentials.is_absolute():
            credentials = path.parent / credentials
        return {"mode": "named", "tunnel": str(data["tunnel"]), "credentials": str(credentials.resolve()),
                "hostname": routes[0]["hostname"]}

    def save_cloudflare(self, mode, hostname="", tunnel="", credentials="", token=""):
        if mode not in ("quick", "named", "token"):
            raise ValueError("请选择有效的隧道类型。")
        hostname = hostname.strip().removeprefix("https://").rstrip("/")
        if hostname and not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", hostname):
            raise ValueError("域名格式不正确，请只填写域名，不含路径。")
        if mode == "named":
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", tunnel.strip()) or not hostname:
                raise ValueError("固定隧道需要填写 Tunnel ID 和公网域名。")
            if not Path(credentials.strip()).is_file():
                raise ValueError("找不到隧道凭据 JSON 文件，请重新选择。")
        current = self.cloudflare_config()
        encrypted = protect(token.strip()) if token.strip() else current.get("token", "")
        if mode == "token" and not encrypted:
            raise ValueError("请填写 Cloudflare 控制台提供的 Tunnel Token。")
        self.config.save_settings({"cloudflare": {"mode": mode, "hostname": hostname,
            "tunnel": tunnel.strip(), "credentials": credentials.strip(), "token": encrypted}})

    def start_cloudflare(self):
        with self.lock:
            if self.owned_process("cloudflare"):
                self.note("Cloudflare 进程已启动，连接状态请看概览")
                return
            binary = self.cloudflared_path()
            if not binary:
                raise ValueError("找不到 cloudflared.exe，请在“设置”中选择文件。")
            config = self.cloudflare_config()
            metrics = f"127.0.0.1:{free_port()}"
            env = os.environ.copy()
            command = [str(binary), "tunnel", "--no-autoupdate", "--metrics", metrics]
            logs = self.root / "manager_logs"
            logs.mkdir(exist_ok=True)
            if config["mode"] == "named":
                if not Path(config["credentials"]).is_file() or not config["tunnel"] or not config["hostname"]:
                    raise ValueError("固定隧道配置不完整，请先保存配置。")
                cf_file = self.root / "manager_cloudflare.yml"
                atomic_write(cf_file, yaml.safe_dump({"tunnel": config["tunnel"],
                    "credentials-file": config["credentials"], "ingress": [
                        {"hostname": config["hostname"], "service": LOCAL_API}, {"service": "http_status:404"}]}, sort_keys=False))
                command += ["--config", str(cf_file), "run", config["tunnel"]]
            elif config["mode"] == "token":
                env["TUNNEL_TOKEN"] = protect(config.get("token", ""), decrypt=True)
                if not env["TUNNEL_TOKEN"]:
                    raise ValueError("请先保存 Tunnel Token。")
                cf_file = self.root / "manager_token.yml"
                atomic_write(cf_file, "{}\n")
                command += ["--config", str(cf_file), "run"]
            else:
                # 临时隧道必须使用空配置，避免读取用户目录中的固定隧道配置。
                cf_file = self.root / "manager_quick.yml"
                atomic_write(cf_file, "{}\n")
                command += ["--config", str(cf_file), "--url", LOCAL_API]
            # 每次启动独立日志，避免误读上一次的临时公网地址。
            log_path = logs / f"cloudflare-{time.time_ns()}.log"
            with log_path.open("ab") as output:
                process = subprocess.Popen(command, cwd=self.root, env=env, stdout=output,
                    stderr=output, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            self.record("cloudflare", process, metrics=metrics, log=str(log_path),
                        mode=config["mode"], hostname=config["hostname"])
            time.sleep(2)
            if process.poll() is not None:
                raise RuntimeError("Cloudflare 启动后退出，请查看隧道日志；旧版本可在设置中更换。")
            self.note("Cloudflare 已启动，正在建立连接…")

    def restart_cloudflare(self):
        self.stop("cloudflare")
        self.start_cloudflare()

    def start_all(self):
        self.start_service()
        self.start_cloudflare()

    def stop_all(self):
        self.stop("cloudflare")
        self.stop("service")

    def sync_dns(self):
        config = self.cloudflare_config()
        if config["mode"] != "named" or not config["tunnel"] or not config["hostname"]:
            raise ValueError("DNS 同步仅用于凭据文件方式的固定隧道。")
        binary = self.cloudflared_path()
        if not binary:
            raise ValueError("找不到 cloudflared.exe。")
        result = subprocess.run([str(binary), "tunnel", "route", "dns", config["tunnel"], config["hostname"]],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45, creationflags=NO_WINDOW)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout)[-2000:] or "DNS 同步失败，请先完成 cloudflared 登录。")
        self.note("DNS 路由已同步")

    def status(self):
        service = {"state": "未运行", "ok": False, "ready": False, "data": {}, "owned": bool(self.owned_process("service"))}
        if service["owned"]:
            service["state"] = "正在启动"
        try:
            code, health = local_json(LOCAL_API + "/healthz")
            if code == 200 and health.get("status") == "healthy":
                service.update(ok=True, state="运行中")
                code, readiness = local_json(LOCAL_API + "/readyz")
                service["ready"] = code == 200 and readiness.get("status") == "ready"
                code, status = local_json(LOCAL_API + "/status")
                if code == 200 and status.get("code") == 0:
                    service["data"] = status.get("data", {})
                else:
                    service["state"] = "状态接口异常"
            else:
                service["state"] = "端口被占用"
        except (requests.RequestException, ValueError):
            if service["ok"]:
                service["state"] = "状态读取异常"
            elif port_open(SERVICE_PORT):
                service["state"] = "端口无有效响应"
        cf_process = self.owned_process("cloudflare")
        cf = {"state": "未运行", "online": False, "url": "", "running": bool(cf_process)}
        runtime = self.runtime().get("cloudflare", {})
        if cf_process:
            cf["state"] = "连接中"
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    cf["online"] = session.get(f"http://{runtime['metrics']}/ready", timeout=1).status_code == 200
            except requests.RequestException:
                pass
            if cf["online"]:
                cf["state"] = "已连接"
            if runtime.get("mode") == "quick":
                urls = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", self.tail_file(Path(runtime.get("log", ""))))
                cf["url"] = urls[-1] if urls else ""
            elif runtime.get("hostname"):
                cf["url"] = "https://" + runtime["hostname"]
        return {"service": service, "cloudflare": cf, "accounts": self.config.accounts()}

    @staticmethod
    def tail_file(path, limit=60_000):
        if not path.is_file():
            return "暂无日志。"
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - limit))
            return stream.read(limit).decode("utf-8", errors="replace")

    def logs(self, kind):
        paths = {"API 业务日志": self.root / "vectorizer_app.log",
                 "API 启动日志": self.root / "manager_logs/service-console.log",
                 "Cloudflare 日志": Path(self.runtime().get("cloudflare", {}).get("log", str(self.root / "manager_logs/cloudflare.log")))}
        return self.tail_file(paths[kind])
