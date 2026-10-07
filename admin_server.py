#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Local administration panel for the Vectorizer service."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.ini"
CF_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".cloudflared"
CF_CONFIG_PATH = CF_DIR / "config.yml"
SERVICE_PORT = 7090
ADMIN_PORT = int(os.environ.get("VECTORIZER_ADMIN_PORT", "7070"))

app = Flask(__name__, template_folder=str(BASE_DIR / "admin_templates"))
operations: dict[str, dict] = {}
operations_lock = threading.Lock()


def _load_config():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(CONFIG_PATH, encoding="utf-8")
    return parser


def _save_config(parser):
    backup = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".bak")
    if CONFIG_PATH.exists():
        shutil.copy2(CONFIG_PATH, backup)
    fd, temp_name = tempfile.mkstemp(prefix="config-", suffix=".ini", dir=BASE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            parser.write(handle)
        os.replace(temp_name, CONFIG_PATH)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _channel_sections(parser=None):
    parser = parser or _load_config()
    return [s for s in parser.sections() if s.lower().startswith("channel:")]


def _account_payload(parser, section):
    return {
        "id": section.split(":", 1)[1],
        "enabled": parser.getboolean(section, "enabled", fallback=True),
        "browser_port": parser.getint(section, "browser_port", fallback=0),
        "email": parser.get(section, "email", fallback=""),
        "password_set": bool(parser.get(section, "password", fallback="").strip()),
    }


def _safe_id(value):
    value = (value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", value):
        raise ValueError("账号编号只能使用字母、数字、下划线和短横线")
    return value


def _find_processes(pattern):
    script = "Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
    )
    raw = result.stdout.strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    items = [parsed] if isinstance(parsed, dict) else parsed
    needle = pattern.lower()
    return [item for item in items if needle in str(item.get("CommandLine") or "").lower()]


def _stop_processes(pattern):
    stopped = []
    for item in _find_processes(pattern):
        pid = int(item.get("ProcessId", 0) or 0)
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
            stopped.append(pid)
    return stopped


def _port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=0.8):
            return True
    except OSError:
        return False


def _chrome_path():
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    return next((p for p in candidates if p.exists()), None)


def _cloudflared_path():
    candidates = [
        Path("C:/Program Files (x86)/cloudflared/cloudflared.exe"),
        Path("C:/Program Files/cloudflared/cloudflared.exe"),
        BASE_DIR / "cloudflared.exe",
    ]
    return next((p for p in candidates if p.exists()), "cloudflared")


def _read_user_env(name):
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"[Environment]::GetEnvironmentVariable('{name}', 'User')"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    return result.stdout.strip()


def _start_enabled_browsers(parser):
    chrome = _chrome_path()
    if not chrome:
        raise RuntimeError("找不到 Chrome，请先安装 Google Chrome")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    for section in _channel_sections(parser):
        account = _account_payload(parser, section)
        port = account["browser_port"]
        if not port:
            continue
        if account["enabled"] and not _port_open(port):
            profile = BASE_DIR / f"chrome-data-vectorizer-{port}"
            subprocess.Popen(
                [str(chrome), f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                 "--disable-web-security", "--disable-features=VizDisplayCompositor",
                 "--new-window", "https://vectorizer.ai/"],
                cwd=BASE_DIR, creationflags=flags,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        elif not account["enabled"]:
            _stop_processes(f"--remote-debugging-port={port}")


def _restart_service():
    _stop_processes("vectorizer_server.py")
    time.sleep(2)
    parser = _load_config()
    _start_enabled_browsers(parser)
    access = os.environ.get("STORAGE_ACCESS_KEY") or _read_user_env("STORAGE_ACCESS_KEY")
    secret = os.environ.get("STORAGE_SECRET_KEY") or _read_user_env("STORAGE_SECRET_KEY")
    if not access or not secret:
        raise RuntimeError("缺少 STORAGE_ACCESS_KEY 或 STORAGE_SECRET_KEY 用户环境变量")
    env = os.environ.copy()
    env.update(STORAGE_ACCESS_KEY=access, STORAGE_SECRET_KEY=secret)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([r"D:\anaconda3\python.exe", "vectorizer_server.py"], cwd=BASE_DIR, env=env,
                     creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 90
    while time.time() < deadline:
        if _port_open(SERVICE_PORT):
            return {"port": SERVICE_PORT, "ready": True}
        time.sleep(1)
    raise RuntimeError("服务启动超过 90 秒仍未监听 7090，请查看应用日志")


def _read_cf_config():
    values = {"tunnel": "", "credentials_file": "", "hostname": "", "service": ""}
    if not CF_CONFIG_PATH.exists():
        return values
    for line in CF_CONFIG_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("tunnel:"):
            values["tunnel"] = line.split(":", 1)[1].strip()
        elif line.startswith("credentials-file:"):
            values["credentials_file"] = line.split(":", 1)[1].strip()
        elif line.startswith("- hostname:"):
            values["hostname"] = line.split(":", 1)[1].strip()
        elif line.startswith("service:") and not values["service"]:
            values["service"] = line.split(":", 1)[1].strip()
    return values


def _write_cf_config(tunnel, credentials_file, hostname, service_host, service_port):
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", hostname):
        raise ValueError("域名格式不正确")
    if not 1 <= int(service_port) <= 65535:
        raise ValueError("服务端口必须在 1 到 65535 之间")
    if not re.fullmatch(r"[a-zA-Z0-9_.:/\\-]+", service_host):
        raise ValueError("内网地址格式不正确")
    CF_DIR.mkdir(parents=True, exist_ok=True)
    if CF_CONFIG_PATH.exists():
        shutil.copy2(CF_CONFIG_PATH, CF_CONFIG_PATH.with_suffix(".yml.bak"))
    CF_CONFIG_PATH.write_text(
        f"tunnel: {tunnel}\ncredentials-file: {credentials_file}\n\ningress:\n"
        f"  - hostname: {hostname}\n    service: http://{service_host}:{int(service_port)}\n"
        "  - service: http_status:404\n", encoding="utf-8",
    )


def _restart_cloudflare():
    config = _read_cf_config()
    tunnel = config["tunnel"]
    if not tunnel:
        raise RuntimeError("Cloudflare 配置缺少 tunnel ID")
    _stop_processes("tunnel run")
    time.sleep(1)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen([str(_cloudflared_path()), "tunnel", "--config", str(CF_CONFIG_PATH), "run", tunnel],
                               cwd=BASE_DIR, creationflags=flags,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)
    if process.poll() is not None:
        raise RuntimeError("cloudflared 启动后立即退出，请检查配置或登录状态")
    return {"pid": process.pid, "tunnel": tunnel}


def _run_operation(kind, callback):
    operation_id = uuid.uuid4().hex
    with operations_lock:
        operations[operation_id] = {"id": operation_id, "kind": kind, "status": "running", "message": "正在执行"}
    def worker():
        try:
            state = {"status": "success", "message": "操作完成", "result": callback()}
        except Exception as exc:
            state = {"status": "error", "message": str(exc)}
        with operations_lock:
            operations[operation_id].update(state)
    threading.Thread(target=worker, name=f"admin-{kind}", daemon=True).start()
    return operation_id


def _service_status():
    payload = {"port": SERVICE_PORT, "listening": _port_open(SERVICE_PORT), "processes": _find_processes("vectorizer_server.py")}
    if payload["listening"]:
        try:
            payload["api"] = requests.get(f"http://127.0.0.1:{SERVICE_PORT}/status", timeout=3).json()
        except Exception as exc:
            payload["api_error"] = str(exc)
    return payload


def _cloudflare_status():
    config = _read_cf_config()
    processes = _find_processes("tunnel run") if config["tunnel"] else []
    return {"config": config, "online": bool(processes), "processes": processes}


@app.get("/")
def index():
    return render_template("admin.html")


@app.get("/api/overview")
def overview():
    parser = _load_config()
    return jsonify({"service": _service_status(), "cloudflare": _cloudflare_status(),
                    "accounts": [_account_payload(parser, s) for s in _channel_sections(parser)]})


@app.get("/api/accounts")
def accounts():
    parser = _load_config()
    return jsonify({"accounts": [_account_payload(parser, s) for s in _channel_sections(parser)]})


@app.post("/api/accounts")
def add_account():
    body = request.get_json(silent=True) or {}
    try:
        account_id = _safe_id(body.get("id"))
        email, password = (body.get("email") or "").strip(), body.get("password") or ""
        if not email or "@" not in email:
            raise ValueError("请输入有效邮箱")
        if not password:
            raise ValueError("请输入密码")
        parser, section = _load_config(), f"channel:{account_id}"
        if parser.has_section(section):
            raise ValueError("账号编号已存在")
        ports = [parser.getint(s, "browser_port", fallback=0) for s in _channel_sections(parser)]
        browser_port = int(body.get("browser_port") or (max(ports + [9224]) + 1))
        if not 1024 <= browser_port <= 65535 or browser_port in ports:
            raise ValueError("浏览器端口无效或已被其他账号使用")
        parser.add_section(section)
        parser.set(section, "enabled", "true" if body.get("enabled", True) else "false")
        parser.set(section, "browser_port", str(browser_port)); parser.set(section, "email", email); parser.set(section, "password", password)
        _save_config(parser)
        return jsonify({"code": 0, "account": _account_payload(parser, section)}), 201
    except (ValueError, TypeError) as exc:
        return jsonify({"code": -1, "message": str(exc)}), 400


@app.patch("/api/accounts/<account_id>")
def update_account(account_id):
    body = request.get_json(silent=True) or {}
    try:
        account_id, parser, section = _safe_id(account_id), _load_config(), f"channel:{_safe_id(account_id)}"
        if not parser.has_section(section):
            return jsonify({"code": -1, "message": "账号不存在"}), 404
        if "email" in body:
            email = (body.get("email") or "").strip()
            if not email or "@" not in email:
                raise ValueError("请输入有效邮箱")
            parser.set(section, "email", email)
        if body.get("password"):
            parser.set(section, "password", body["password"])
        if "enabled" in body:
            parser.set(section, "enabled", "true" if body["enabled"] else "false")
        if "browser_port" in body:
            port = int(body["browser_port"])
            others = [s for s in _channel_sections(parser) if s != section]
            if not 1024 <= port <= 65535 or any(parser.getint(s, "browser_port", fallback=0) == port for s in others):
                raise ValueError("浏览器端口无效或已被其他账号使用")
            parser.set(section, "browser_port", str(port))
        _save_config(parser)
        return jsonify({"code": 0, "account": _account_payload(parser, section)})
    except (ValueError, TypeError) as exc:
        return jsonify({"code": -1, "message": str(exc)}), 400


@app.delete("/api/accounts/<account_id>")
def delete_account(account_id):
    try:
        account_id, parser = _safe_id(account_id), _load_config()
        section = f"channel:{account_id}"
        if not parser.has_section(section):
            return jsonify({"code": -1, "message": "账号不存在"}), 404
        port = parser.getint(section, "browser_port", fallback=0)
        parser.remove_section(section); _save_config(parser)
        if port:
            _stop_processes(f"--remote-debugging-port={port}")
        return jsonify({"code": 0, "deleted": account_id})
    except ValueError as exc:
        return jsonify({"code": -1, "message": str(exc)}), 400


@app.post("/api/service/restart")
def restart_service():
    return jsonify({"code": 0, "operation_id": _run_operation("service_restart", _restart_service)}), 202


@app.post("/api/cloudflare/restart")
def restart_cloudflare():
    return jsonify({"code": 0, "operation_id": _run_operation("cloudflare_restart", _restart_cloudflare)}), 202


@app.post("/api/cloudflare/config")
def save_cloudflare_config():
    body = request.get_json(silent=True) or {}
    try:
        current = _read_cf_config()
        _write_cf_config((body.get("tunnel") or current["tunnel"]).strip(), (body.get("credentials_file") or current["credentials_file"]).strip(),
                         (body.get("hostname") or current["hostname"]).strip(), (body.get("service_host") or "127.0.0.1").strip(),
                         int(body.get("service_port") or SERVICE_PORT))
        return jsonify({"code": 0, "config": _read_cf_config()})
    except (ValueError, TypeError) as exc:
        return jsonify({"code": -1, "message": str(exc)}), 400


@app.post("/api/cloudflare/route")
def route_cloudflare_dns():
    config = _read_cf_config()
    if not config["tunnel"] or not config["hostname"]:
        return jsonify({"code": -1, "message": "请先填写 Tunnel ID 和域名"}), 400
    result = subprocess.run([str(_cloudflared_path()), "tunnel", "route", "dns", config["tunnel"], config["hostname"]],
                            cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    output = (result.stdout + "\n" + result.stderr).strip()
    return jsonify({"code": 0 if result.returncode == 0 else -1, "message": output}), 200 if result.returncode == 0 else 500


@app.get("/api/operations/<operation_id>")
def operation(operation_id):
    with operations_lock:
        state = operations.get(operation_id)
    return (jsonify(state), 200) if state else (jsonify({"code": -1, "message": "操作不存在"}), 404)


@app.get("/api/logs")
def logs():
    try:
        count = max(20, min(int(request.args.get("tail", 100)), 500))
    except ValueError:
        count = 100
    path = BASE_DIR / "vectorizer_app.log"
    if not path.exists():
        return jsonify({"lines": []})
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END); handle.seek(max(0, handle.tell() - 120_000)); content = handle.read().decode("utf-8", errors="replace")
    return jsonify({"lines": content.splitlines()[-count:]})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=ADMIN_PORT, debug=False)
