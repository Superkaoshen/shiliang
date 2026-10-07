"""管理器回归测试：所有配置使用临时目录，进程与网络操作均隔离。"""

import configparser
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import psutil
import requests
import yaml

from manager_core import ConfigStore, Manager, atomic_write, protect


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.manager = Manager(self.root)
        self.store = self.manager.config

    def test_account_roundtrip_and_password_not_exposed(self):
        account_id = self.store.save_account("a@example.com", "pa%ss中文")
        account = self.store.accounts()[0]
        self.assertEqual(account["port"], 9222)
        self.assertNotIn("password", account)
        self.store.save_account("new@example.com", account_id=account_id, enabled=False)
        self.assertEqual(self.store.read().get("channel:" + account_id, "password"), "pa%ss中文")
        self.assertFalse(self.store.accounts()[0]["enabled"])
        self.assertTrue((self.root / "config.ini.bak").exists())

    def test_invalid_account_does_not_create_config(self):
        for email, password in (("invalid", "x"), ("x@example.com", ""), ("x@example.com", "a\nb")):
            with self.assertRaises(ValueError):
                self.store.save_account(email, password)
        self.assertFalse(self.store.path.exists())

    def test_ports_unique_and_reserved_ports_rejected(self):
        self.store.save_account("a@example.com", "x")
        self.store.save_account("b@example.com", "x")
        self.assertEqual([a["ports"] for a in self.store.accounts()], [[9222, 9223, 9224], [9225, 9226, 9227]])
        for port in (9222, 9223, 9224, 7090, 7070, 5000, 80, 65536):
            with self.assertRaises(ValueError):
                self.store.save_account("c@example.com", "x", port=port)

    def test_duplicate_email_is_not_an_extra_account(self):
        self.store.save_account("a@example.com", "x")
        with self.assertRaisesRegex(ValueError, "已经存在"):
            self.store.save_account("A@EXAMPLE.COM", "x")

    def test_existing_ports_stay_stable_when_new_account_added(self):
        self.store.path.write_text("[channel:old]\nemail=old@example.com\npassword=x\nbrowser_port=9500\n", encoding="utf-8")
        ports = self.store.accounts()[0]['ports']
        self.store.save_account("new@example.com", "x")
        self.assertEqual(self.store.accounts()[0]['ports'], ports)

    def test_legacy_three_channels_edit_as_one_account(self):
        self.store.path.write_text("\n".join(f"[channel:old_{n}]\nemail=a@example.com\npassword=x\nbrowser_port={9221+n}\n" for n in range(1, 4)), encoding="utf-8")
        self.assertEqual(len(self.store.accounts()), 1)
        self.store.save_account("edited@example.com", "new", "old_1", enabled=False)
        accounts = self.store.accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['ports'], [9225, 9226, 9227])
        self.assertFalse(accounts[0]['enabled'])
        self.store.delete_account("old_1")
        self.assertEqual(self.store.accounts(), [])

    def test_delete_keeps_remaining_legacy_browser_profiles(self):
        self.store.path.write_text("[channel:a]\nemail=a@example.com\npassword=x\nbrowser_port=9222\n[channel:b]\nemail=b@example.com\npassword=x\nbrowser_port=9223\n", encoding="utf-8")
        previous = self.store.accounts()[1]['ports']
        self.store.delete_account('a')
        self.assertEqual(self.store.accounts()[0]['ports'], previous)

    def test_changing_email_never_reuses_previous_login_profiles(self):
        account_id = self.store.save_account('a@example.com', 'x')
        previous = self.store.accounts()[0]['ports']
        self.store.save_account('b@example.com', 'y', account_id)
        self.assertTrue(set(previous).isdisjoint(self.store.accounts()[0]['ports']))

    def test_deletion_preserves_other_sections(self):
        self.store.path.write_text("[settings]\ntimeout=88\n[oss]\nenabled=false\n", encoding="utf-8")
        account_id = self.store.save_account("a@example.com", "x")
        self.store.delete_account(account_id)
        self.assertEqual(self.store.accounts(), [])
        self.assertEqual(self.store.read().getint("settings", "timeout"), 88)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_secrets_encrypted_and_roundtrip(self):
        secret = "example-密钥-123"
        encrypted = protect(secret)
        self.assertNotIn(secret, encrypted)
        self.assertEqual(protect(encrypted, decrypt=True), secret)
        self.store.save_storage(True, "https://oss.example.com", "bucket", "https://files.example.com", "example-access", secret)
        self.assertNotIn(secret, self.store.settings_path.read_text(encoding="utf-8"))
        self.assertNotIn(secret, self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(self.store.storage_environment()["STORAGE_SECRET_KEY"], secret)

    def test_failed_atomic_replace_preserves_original(self):
        path = self.root / "sample.txt"
        path.write_text("original", encoding="utf-8")
        with patch("manager_core.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                atomic_write(path, "replacement", backup=True)
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_start_no_accounts_launches_nothing(self):
        with patch("manager_core.port_open", return_value=False), patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "账号"):
                self.manager.start_service()
            popen.assert_not_called()

    def test_invalid_restart_does_not_stop_running_service(self):
        with patch.object(self.manager, "stop") as stop:
            with self.assertRaises(ValueError):
                self.manager.restart_service()
            stop.assert_not_called()

    def test_oss_disabled_requires_no_storage_secrets(self):
        self.store.save_account("a@example.com", "x")
        with patch.object(self.manager, "chrome_path", return_value=Path("chrome.exe")), patch.object(self.store, "storage_environment", return_value={}):
            accounts, env = self.manager.preflight()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(env, {})

    def test_pid_reuse_never_adopts_process(self):
        atomic_write(self.manager.runtime_path, json.dumps({"service": {"pid": 123, "created": 1}}))
        process = Mock()
        process.create_time.return_value = 2
        with patch("manager_core.psutil.Process", return_value=process):
            self.assertIsNone(self.manager.owned_process("service"))

    def test_same_pid_wrong_project_never_adopted(self):
        atomic_write(self.manager.runtime_path, json.dumps({"service": {"pid": 123, "created": 1}}))
        process = Mock()
        process.create_time.return_value = 1
        process.cmdline.return_value = ["manager.exe", "--service", "--data-dir", "other-project"]
        with patch("manager_core.psutil.Process", return_value=process):
            self.assertIsNone(self.manager.owned_process("service"))

    def test_owned_pid_recognized_after_manager_reopens(self):
        process = Mock(pid=123)
        process.create_time.return_value = 10
        process.cmdline.return_value = ["manager.exe", "--service", "--data-dir", str(self.root)]
        with patch("manager_core.psutil.Process", return_value=process):
            self.manager.record("service", process)
            reopened = Manager(self.root)
            self.assertIs(reopened.owned_process("service"), process)

    def test_stop_refuses_external_service(self):
        with patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.port_open", return_value=True), patch("manager_core.psutil.Process") as process:
            with self.assertRaisesRegex(RuntimeError, "管理器以外"):
                self.manager.stop("service")
            process.assert_not_called()

    def test_offline_service_and_tunnel_not_reported_healthy(self):
        with patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.local_json", side_effect=requests.ConnectionError), patch("manager_core.port_open", return_value=False):
            state = self.manager.status()
        self.assertFalse(state["service"]["ok"])
        self.assertEqual(state["service"]["state"], "未运行")
        self.assertFalse(state["cloudflare"]["online"])

    def test_liveness_does_not_imply_readiness(self):
        responses = [(200, {"status": "healthy"}), (503, {"status": "not_ready"}), (200, {"code": 0, "data": {"worker_count": 0}})]
        with patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.local_json", side_effect=responses):
            state = self.manager.status()
        self.assertTrue(state["service"]["ok"])
        self.assertFalse(state["service"]["ready"])

    def test_live_tunnel_process_does_not_imply_connected(self):
        atomic_write(self.manager.runtime_path, json.dumps({"cloudflare": {"metrics": "127.0.0.1:32100", "mode": "quick"}}))
        session = Mock()
        session.get.return_value.status_code = 503
        with patch.object(self.manager, "owned_process", side_effect=lambda kind: Mock() if kind == "cloudflare" else None), patch("manager_core.local_json", side_effect=requests.ConnectionError), patch("manager_core.port_open", return_value=False), patch("manager_core.requests.Session") as session_factory:
            session_factory.return_value.__enter__.return_value = session
            state = self.manager.status()
        self.assertEqual(state["cloudflare"]["state"], "连接中")
        self.assertFalse(state["cloudflare"]["online"])

    def test_import_yaml_preserves_source_and_resolves_credentials(self):
        path = self.root / "source.yml"
        content = 'tunnel: abc-123\ncredentials-file: "my credentials.json"\ningress:\n  - hostname: api.example.com\n    service: http://localhost:7090\n'
        path.write_text(content, encoding="utf-8")
        result = self.manager.import_cloudflare(path)
        self.assertEqual(result["credentials"], str(self.root / "my credentials.json"))
        self.assertEqual(path.read_text(encoding="utf-8"), content)
        self.assertFalse(self.store.settings_path.exists())

    def test_invalid_hostname_rejected(self):
        with self.assertRaises(ValueError):
            self.manager.save_cloudflare("named", "example.com\nmalicious: true", "tunnel", "file")

    def test_log_reads_only_bounded_tail(self):
        path = self.root / "log.txt"
        path.write_bytes(b"first" + b"x" * 1_000_000 + b"last")
        tail = self.manager.tail_file(path, 1024)
        self.assertEqual(len(tail), 1024)
        self.assertNotIn("first", tail)
        self.assertTrue(tail.endswith("last"))

    def test_existing_service_is_not_started_again(self):
        with patch("manager_core.port_open", return_value=True), patch("manager_core.local_json", return_value=(200, {"status": "healthy"})), patch("manager_core.subprocess.Popen") as popen:
            self.manager.start_service()
            popen.assert_not_called()

    def test_quick_tunnel_uses_own_config_and_no_shell(self):
        binary = self.root / "cloudflared.exe"
        binary.write_bytes(b"MZ")
        process = Mock(pid=123)
        process.poll.return_value = None
        with patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.subprocess.Popen", return_value=process) as popen, patch.object(self.manager, "record"), patch("manager_core.time.sleep"):
            self.manager.start_cloudflare()
        args = popen.call_args.args[0]
        self.assertIn("--config", args)
        self.assertIn("http://127.0.0.1:7090", args)
        self.assertFalse(popen.call_args.kwargs.get("shell", False))
        self.assertEqual(yaml.safe_load((self.root / "manager_quick.yml").read_text()), {})

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_token_not_in_command_line(self):
        binary = self.root / "cloudflared.exe"
        binary.write_bytes(b"MZ")
        self.manager.save_cloudflare("token", token="example-test-token")
        process = Mock(pid=123)
        process.poll.return_value = None
        with patch.object(self.manager, "owned_process", return_value=None), patch("manager_core.subprocess.Popen", return_value=process) as popen, patch.object(self.manager, "record"), patch("manager_core.time.sleep"):
            self.manager.start_cloudflare()
        self.assertNotIn("example-test-token", " ".join(popen.call_args.args[0]))
        self.assertEqual(popen.call_args.kwargs["env"]["TUNNEL_TOKEN"], "example-test-token")


if __name__ == "__main__":
    unittest.main()
