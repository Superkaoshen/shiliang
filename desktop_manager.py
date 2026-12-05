"""Vectorizer Windows 桌面管理入口，同时承载打包后的 API 子进程。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import queue
import sys
import threading
import traceback


def run_service(root):
    # 只有明确启动 API 时才导入业务模块，打开管理器不会触发登录或网络任务。
    os.chdir(root)
    (root / "manager_logs").mkdir(exist_ok=True)
    output = (root / "manager_logs/service-console.log").open("a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = output
    try:
        if not (root / "config.ini").exists():
            raise RuntimeError("缺少 config.ini，请先通过管理器添加账号。")
        import vectorizer_server
        vectorizer_server.configure_logging()
        vectorizer_server.initialize_processor()
        vectorizer_server.app.run(host="0.0.0.0", port=7090, debug=False, use_reloader=False)
    except Exception:
        traceback.print_exc()
        return 1
    return 0


def run_gui(root, smoke=False):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from manager_core import LOCAL_API, Manager

    class Desktop:
        def __init__(self, window):
            self.window = window
            self.manager = Manager(root)
            self.events = queue.Queue()
            self.manager.note = lambda text: self.events.put(("note", text))
            self.busy = False
            self.refreshing = False
            self.closed = False
            self.last_state = None
            self.buttons = []
            self.status_text = tk.StringVar(value="正在检查本机状态…")
            self.public_url = tk.StringVar(value="启动 Cloudflare 后显示公网地址")
            window.title("Vectorizer 管理中心")
            window.geometry("1120x780")
            window.minsize(960, 700)
            window.configure(bg="#f3f6fa")
            window.protocol("WM_DELETE_WINDOW", self.close)
            font = ("Microsoft YaHei UI", 10)
            style = ttk.Style()
            style.theme_use("clam")
            style.configure(".", font=font)
            style.configure("TFrame", background="#f3f6fa")
            style.configure("TLabel", background="#f3f6fa", foreground="#192c3d", font=font)
            style.configure("Muted.TLabel", foreground="#64748b", font=("Microsoft YaHei UI", 9))
            style.configure("Title.TLabel", font=("Microsoft YaHei UI", 22, "bold"))
            style.configure("Card.TFrame", background="white")
            style.configure("Card.TLabel", background="white", foreground="#64748b")
            style.configure("Value.TLabel", background="white", foreground="#0d8a83", font=("Microsoft YaHei UI", 20, "bold"))
            style.configure("TButton", padding=(14, 9), font=font)
            style.configure("Primary.TButton", background="#0d8a83", foreground="white", borderwidth=0)
            style.map("Primary.TButton", background=[("disabled", "#a9c8c6"), ("active", "#08746e")])
            style.configure("TNotebook", background="#f3f6fa", borderwidth=0)
            style.configure("TNotebook.Tab", padding=(22, 12), font=font)
            style.map("TNotebook.Tab", background=[("selected", "white")], foreground=[("selected", "#08746e")])
            style.configure("Treeview", font=font, rowheight=38, background="white", fieldbackground="white", borderwidth=0)
            style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"), padding=10, background="#e8eef4")
            style.configure("TEntry", padding=7)
            style.configure("TCheckbutton", background="#f3f6fa", font=font)
            style.configure("TRadiobutton", background="#f3f6fa", font=font)

            header = ttk.Frame(window, padding=(26, 20, 26, 16))
            header.pack(fill="x")
            ttk.Label(header, text="Vectorizer 管理中心", style="Title.TLabel").pack(side="left")
            self.button(header, "一键启动", lambda: self.action(self.manager.start_all), primary=True).pack(side="right", padx=(10, 0))
            self.button(header, "全部停止", self.stop_all).pack(side="right")
            ttk.Label(window, text="添加账号 → 一键启动 → 复制 API 地址。状态每 5 秒自动更新。", style="Muted.TLabel").pack(anchor="w", padx=28, pady=(0, 16))

            footer = ttk.Frame(window, padding=(26, 14))
            footer.pack(side="bottom", fill="x")
            self.progress = ttk.Progressbar(footer, mode="indeterminate", length=90)
            self.progress.pack(side="right")
            ttk.Label(footer, textvariable=self.status_text, style="Muted.TLabel", wraplength=860).pack(side="left")
            self.tabs = ttk.Notebook(window)
            self.tabs.pack(fill="both", expand=True, padx=24)
            self.pages = {}
            for name in ("运行概览", "账号管理", "Cloudflare", "运行日志", "设置"):
                page = ttk.Frame(self.tabs, padding=20)
                self.tabs.add(page, text=name)
                self.pages[name] = page
            self.build_overview()
            self.build_accounts()
            self.build_cloudflare()
            self.build_logs()
            self.build_settings()
            self.refresh_accounts()
            self.window.after(100, self.drain)
            self.window.after(200, self.refresh)

        def button(self, parent, text, callback, primary=False):
            button = ttk.Button(parent, text=text, command=callback, style="Primary.TButton" if primary else "TButton")
            self.buttons.append(button)
            return button

        def heading(self, page, title, subtitle):
            ttk.Label(page, text=title, font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
            ttk.Label(page, text=subtitle, style="Muted.TLabel", wraplength=930).pack(anchor="w", pady=(5, 16))

        def table(self, parent, columns, widths, height=5):
            frame = ttk.Frame(parent)
            frame.pack(fill="both", expand=True)
            tree = ttk.Treeview(frame, columns=columns, show="headings", height=height, selectmode="browse")
            for column, width in zip(columns, widths):
                tree.heading(column, text=column)
                tree.column(column, width=width, minwidth=65)
            scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=scroll.set)
            tree.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            return tree

        def build_overview(self):
            page = self.pages["运行概览"]
            cards = ttk.Frame(page)
            cards.pack(fill="x", pady=(0, 16))
            self.values = {}
            self.value_labels = {}
            for index, title in enumerate(("API 服务", "Cloudflare", "启用账号", "排队 / 处理中")):
                cards.columnconfigure(index, weight=1, uniform="cards")
                card = ttk.Frame(cards, style="Card.TFrame", padding=18)
                card.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 10, 0))
                ttk.Label(card, text=title, style="Card.TLabel").pack(anchor="w")
                self.values[title] = tk.StringVar(value="检查中")
                label = ttk.Label(card, textvariable=self.values[title], style="Value.TLabel")
                label.pack(anchor="w", pady=(9, 0))
                self.value_labels[title] = label
            actions = ttk.Frame(page)
            actions.pack(fill="x", pady=(0, 14))
            for label, command in (("启动 API", lambda: self.action(self.manager.start_service)),
                                   ("重启 API", self.restart_api), ("停止 API", self.stop_api),
                                   ("立即刷新", lambda: self.refresh(schedule=False))):
                self.button(actions, label, command).pack(side="left", padx=(0, 8))
            address = ttk.Frame(page)
            address.pack(fill="x", pady=(0, 10))
            ttk.Label(address, text="公网地址  ").pack(side="left")
            ttk.Entry(address, textvariable=self.public_url, state="readonly").pack(side="left", fill="x", expand=True)
            ttk.Button(address, text="复制", command=self.copy_public).pack(side="left", padx=(8, 0))
            self.readiness = tk.StringVar(value=f"本机 API：{LOCAL_API}")
            ttk.Label(page, textvariable=self.readiness, style="Muted.TLabel", wraplength=940).pack(anchor="w", pady=(0, 14))
            self.summary = tk.StringVar(value="启动后可在这里查看各账号的处理情况。")
            ttk.Label(page, textvariable=self.summary, style="Muted.TLabel").pack(side="bottom", anchor="w", pady=(12, 0))
            self.workers = self.table(page, ("账号 / 通道", "状态", "当前阶段", "成功", "失败", "当前任务"), (160, 115, 170, 75, 75, 220))

        def build_accounts(self):
            page = self.pages["账号管理"]
            self.heading(page, "账号管理", "每账号 3 个浏览器；仅一个启用账号时不熔断，失败任务结束后继续接单。多账号失败时熔断并切换。修改后重启 API。")
            actions = ttk.Frame(page)
            actions.pack(fill="x", pady=(0, 15))
            self.button(actions, "添加账号", lambda: self.account_dialog(), True).pack(side="left", padx=(0, 8))
            self.button(actions, "编辑所选", self.edit_account).pack(side="left", padx=(0, 8))
            self.button(actions, "删除所选", self.delete_account).pack(side="left", padx=(0, 8))
            self.button(actions, "打开账号浏览器", self.open_account_browser).pack(side="left")
            self.button(actions, "应用并重启 API", self.restart_api).pack(side="right")
            circuit_bar = ttk.Frame(page)
            circuit_bar.pack(fill="x", pady=(0, 12))
            self.button(circuit_bar, "解除所选账号熔断", self.reset_account).pack(side="left")
            ttk.Label(circuit_bar, text="修复账号后手动解除，三个浏览器会一起恢复接单，无需重启。", style="Muted.TLabel").pack(side="left", padx=12)
            self.account_reason = tk.StringVar(value="熔断状态会跨服务重启保留。选中账号可查看原因。")
            ttk.Label(page, textvariable=self.account_reason, style="Muted.TLabel", wraplength=900).pack(side="bottom", anchor="w", pady=(12, 0))
            self.account_tree = self.table(page, ("账号编号", "邮箱", "3 个浏览器端口", "启用状态", "熔断状态"), (125, 275, 200, 110, 145))
            self.account_tree.bind("<Double-1>", lambda _: self.edit_account())
            self.account_tree.bind("<<TreeviewSelect>>", self.show_account_reason)

        def show_account_reason(self, _event=None):
            selected = self.account_tree.selection()
            if selected:
                account = next((a for a in self.manager.config.accounts() if a['id'] == selected[0]), None)
                if account:
                    self.account_reason.set(("熔断原因：" + account['circuit_reason'][:180]) if account['circuit_open'] else "账号未熔断，启用后可用三个浏览器接收任务。")

        def reset_account(self):
            account = self.selected_account()
            if account and messagebox.askyesno("解除账号熔断", f"确认已修复账号 {account['email']} 的问题？\n解除后，三个浏览器可重新接单；再次失败仍会熔断。", parent=self.window):
                self.action(self.manager.config.reset_account, account['id'], on_done=self.refresh_accounts)

        def selected_account(self):
            selection = self.account_tree.selection()
            if not selection:
                messagebox.showinfo("选择账号", "请先在列表中选择一个账号。", parent=self.window)
                return None
            return next((a for a in self.manager.config.accounts() if a["id"] == selection[0]), None)

        def edit_account(self):
            if self.busy:
                return
            account = self.selected_account()
            if account:
                self.account_dialog(account)

        def account_dialog(self, account=None):
            dialog = tk.Toplevel(self.window)
            dialog.title("编辑账号" if account else "添加账号")
            dialog.geometry("520x350")
            dialog.resizable(False, False)
            dialog.transient(self.window)
            dialog.grab_set()
            body = ttk.Frame(dialog, padding=24)
            body.pack(fill="both", expand=True)
            ttk.Label(body, text="邮箱").pack(anchor="w")
            email = tk.StringVar(value=(account or {}).get("email", ""))
            email_entry = ttk.Entry(body, textvariable=email)
            email_entry.pack(fill="x", pady=(6, 14))
            ttk.Label(body, text="密码（留空保持原密码）" if account else "密码").pack(anchor="w")
            password = tk.StringVar()
            ttk.Entry(body, textvariable=password, show="●").pack(fill="x", pady=(6, 12))
            enabled = tk.BooleanVar(value=(account or {}).get("enabled", True))
            ttk.Checkbutton(body, text="启用此账号", variable=enabled).pack(anchor="w")
            ttk.Label(body, text="自动分配 3 个浏览器，保存后需重启 API 生效。", style="Muted.TLabel").pack(anchor="w", pady=12)

            def save():
                try:
                    self.manager.config.save_account(email.get(), password.get(), (account or {}).get("id"), enabled.get())
                    self.refresh_accounts()
                    self.status_text.set("账号已保存，点击“应用并重启 API”生效。")
                    dialog.destroy()
                except Exception as exc:
                    messagebox.showerror("保存失败", str(exc), parent=dialog)

            ttk.Button(body, text="保存账号", command=save, style="Primary.TButton").pack(side="right")
            ttk.Button(body, text="取消", command=dialog.destroy).pack(side="right", padx=8)
            email_entry.focus_set()
            dialog.bind("<Return>", lambda _: save())
            dialog.bind("<Escape>", lambda _: dialog.destroy())

        def delete_account(self):
            account = self.selected_account()
            if account and messagebox.askyesno("删除账号", f"确认删除 {account['email']}？\n配置会备份，重启 API 后生效。", parent=self.window):
                try:
                    self.manager.config.delete_account(account["id"])
                    self.refresh_accounts()
                    self.status_text.set("账号已删除，重启 API 后生效。")
                except Exception as exc:
                    messagebox.showerror("删除失败", str(exc), parent=self.window)

        def open_account_browser(self):
            account = self.selected_account()
            if account:
                self.action(lambda: self.manager.open_account_browsers(account))

        def refresh_accounts(self, accounts=None):
            selected = self.account_tree.selection()
            self.account_tree.delete(*self.account_tree.get_children())
            for account in accounts if accounts is not None else self.manager.config.accounts():
                self.account_tree.insert("", "end", iid=account["id"], values=(account["id"], account["email"], ", ".join(map(str, account["ports"])),
                    "已启用" if account["enabled"] else "已停用", "已熔断 · 停止接单" if account["circuit_open"] else "正常"))
            if selected and self.account_tree.exists(selected[0]):
                self.account_tree.selection_set(selected[0])

        def form_row(self, parent, row, label, variable, show=None, browse=None):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=6, padx=(0, 14))
            entry = ttk.Entry(parent, textvariable=variable, show=show or "")
            entry.grid(row=row, column=1, sticky="ew", pady=6)
            if browse:
                ttk.Button(parent, text="选择…", command=browse).grid(row=row, column=2, padx=(8, 0))
            parent.columnconfigure(1, weight=1)
            return entry

        def choose_file(self, variable, extensions):
            path = filedialog.askopenfilename(parent=self.window, filetypes=extensions)
            if path:
                variable.set(path)

        def build_cloudflare(self):
            page = self.pages["Cloudflare"]
            self.heading(page, "Cloudflare 公网访问", "临时地址适合快速试用；长期使用请选择固定域名。所有隧道均转发到本机 API 7090。")
            config = self.manager.cloudflare_config()
            self.cf_mode = tk.StringVar(value=config["mode"])
            modes = ttk.Frame(page)
            modes.pack(fill="x", pady=(0, 12))
            for label, value in (("临时地址（无需账号）", "quick"), ("固定域名 · Token", "token"), ("固定域名 · 凭据文件", "named")):
                ttk.Radiobutton(modes, text=label, variable=self.cf_mode, value=value, command=self.change_cf_mode).pack(side="left", padx=(0, 24))
            self.cf_frames = {}
            quick = ttk.Frame(page)
            ttk.Label(quick, text="点击“保存并启动”，稍等片刻即可在概览复制公网地址。\n临时地址每次重启可能改变，Cloudflare 对临时隧道有使用限制。", style="Muted.TLabel").pack(anchor="w", pady=15)
            self.cf_frames["quick"] = quick
            token = ttk.Frame(page)
            self.cf_token = tk.StringVar()
            self.cf_hostname_token = tk.StringVar(value=config["hostname"])
            self.form_row(token, 0, "Tunnel Token", self.cf_token, show="●")
            self.form_row(token, 1, "公网域名（可选）", self.cf_hostname_token)
            ttk.Label(token, text="在 Cloudflare 控制台创建隧道，粘贴 Token 本身。已保存时留空即可。\n在控制台将公网域名的服务地址设置为 http://127.0.0.1:7090。", style="Muted.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=12)
            self.cf_frames["token"] = token
            named = ttk.Frame(page)
            self.cf_tunnel = tk.StringVar(value=config["tunnel"])
            self.cf_credentials = tk.StringVar(value=config["credentials"])
            self.cf_hostname = tk.StringVar(value=config["hostname"])
            self.form_row(named, 0, "Tunnel ID", self.cf_tunnel)
            self.form_row(named, 1, "凭据 JSON 文件", self.cf_credentials, browse=lambda: self.choose_file(self.cf_credentials, [("JSON 凭据", "*.json")]))
            self.form_row(named, 2, "公网域名", self.cf_hostname)
            import_row = ttk.Frame(named)
            import_row.grid(row=3, column=0, columnspan=3, sticky="w", pady=10)
            self.button(import_row, "导入已有 YAML", self.import_cf).pack(side="left", padx=(0, 8))
            self.button(import_row, "同步 DNS 路由", self.sync_dns).pack(side="left")
            self.cf_frames["named"] = named
            self.cf_form_holder = ttk.Frame(page)
            self.cf_form_holder.pack(fill="both", expand=True)
            actions = ttk.Frame(page)
            actions.pack(fill="x", pady=(16, 8))
            self.button(actions, "保存并启动", self.save_start_cf, True).pack(side="left", padx=(0, 8))
            self.button(actions, "仅保存", self.save_cf).pack(side="left", padx=(0, 8))
            self.button(actions, "停止隧道", lambda: self.action(self.manager.stop, "cloudflare")).pack(side="left")
            ttk.Label(page, text="Token 以 Windows 用户加密方式保存；导入配置不会覆盖原来的 Cloudflare YAML。", style="Muted.TLabel").pack(anchor="w", pady=(10, 0))
            self.change_cf_mode()

        def change_cf_mode(self):
            for frame in self.cf_frames.values():
                frame.pack_forget()
            self.cf_frames[self.cf_mode.get()].pack(fill="x", before=self.cf_form_holder)

        def import_cf(self):
            initial = Path.home() / ".cloudflared"
            path = filedialog.askopenfilename(parent=self.window, initialdir=str(initial if initial.exists() else root), filetypes=[("Cloudflare YAML", "*.yml *.yaml")])
            if path:
                try:
                    config = self.manager.import_cloudflare(path)
                    self.cf_tunnel.set(config["tunnel"])
                    self.cf_credentials.set(config["credentials"])
                    self.cf_hostname.set(config["hostname"])
                    self.cf_mode.set("named")
                    self.change_cf_mode()
                    self.status_text.set("已载入配置，点击“保存并启动”应用。")
                except Exception as exc:
                    messagebox.showerror("导入失败", str(exc), parent=self.window)

        def save_cf(self):
            try:
                self.manager.save_cloudflare(self.cf_mode.get(), self.cf_hostname_token.get() if self.cf_mode.get() == "token" else self.cf_hostname.get(),
                    self.cf_tunnel.get(), self.cf_credentials.get(), self.cf_token.get())
                self.cf_token.set("")
                self.status_text.set("Cloudflare 配置已保存；重启隧道后生效。")
                return True
            except Exception as exc:
                messagebox.showerror("保存失败", str(exc), parent=self.window)
                return False

        def save_start_cf(self):
            if self.save_cf():
                self.action(self.manager.restart_cloudflare)

        def sync_dns(self):
            if self.save_cf() and messagebox.askyesno("同步 DNS", f"将为 {self.cf_hostname.get()} 创建 Cloudflare DNS 隧道路由，确认继续？", parent=self.window):
                self.action(self.manager.sync_dns)

        def build_logs(self):
            page = self.pages["运行日志"]
            bar = ttk.Frame(page)
            bar.pack(fill="x", pady=(0, 12))
            self.log_kind = tk.StringVar(value="API 业务日志")
            combo = ttk.Combobox(bar, textvariable=self.log_kind, values=("API 业务日志", "API 启动日志", "Cloudflare 日志"), state="readonly", width=24)
            combo.pack(side="left")
            combo.bind("<<ComboboxSelected>>", lambda _: self.refresh(schedule=False))
            ttk.Button(bar, text="刷新日志", command=lambda: self.refresh(schedule=False)).pack(side="left", padx=8)
            ttk.Label(bar, text="显示末尾 60 KB，不会加载整个日志文件。", style="Muted.TLabel").pack(side="right")
            frame = ttk.Frame(page)
            frame.pack(fill="both", expand=True)
            self.log_text = tk.Text(frame, wrap="word", bg="#142333", fg="#d6e5ed", font=("Consolas", 10), relief="flat", padx=14, pady=14, state="disabled")
            scroll = ttk.Scrollbar(frame, command=self.log_text.yview)
            self.log_text.configure(yscrollcommand=scroll.set)
            self.log_text.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")

        def build_settings(self):
            container = self.pages["设置"]
            canvas = tk.Canvas(container, background="#f3f6fa", highlightthickness=0)
            scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            page = ttk.Frame(canvas)
            content = canvas.create_window((0, 0), window=page, anchor="nw")
            page.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>", lambda event: canvas.itemconfigure(content, width=event.width))
            self.heading(page, "运行设置", "程序已包含 Python 依赖。运行图像处理还需要 Google Chrome；配置和日志保存在程序所在目录。")
            form = ttk.Frame(page)
            form.pack(fill="x")
            settings = self.manager.config.settings()
            self.chrome_path = tk.StringVar(value=settings.get("chrome_path", ""))
            self.cf_path = tk.StringVar(value=settings.get("cloudflared_path", ""))
            self.form_row(form, 0, "Chrome 路径（可留空）", self.chrome_path, browse=lambda: self.choose_file(self.chrome_path, [("Chrome 程序", "*.exe")]))
            self.form_row(form, 1, "cloudflared（可留空）", self.cf_path, browse=lambda: self.choose_file(self.cf_path, [("Cloudflared 程序", "*.exe")]))
            parser = self.manager.config.read()
            self.oss_enabled = tk.BooleanVar(value=parser.getboolean("oss", "enabled", fallback=False))
            ttk.Checkbutton(form, text="将结果上传至阿里云 OSS（关闭时通过 API 下载结果）", variable=self.oss_enabled).grid(row=2, column=0, columnspan=3, sticky="w", pady=12)
            self.oss_vars = {}
            for row, (label, key, secret) in enumerate((("OSS Endpoint", "endpoint", False), ("Bucket", "bucket_name", False),
                ("公网文件域名", "public_base_url", False), ("Access Key（留空保留）", "access", True), ("Secret Key（留空保留）", "secret", True)), 3):
                variable = tk.StringVar(value="" if secret else parser.get("oss", key, fallback=""))
                self.oss_vars[key] = variable
                self.form_row(form, row, label, variable, show="●" if secret else None)
            row = ttk.Frame(page)
            row.pack(fill="x", pady=14)
            self.button(row, "保存设置", self.save_settings, True).pack(side="left", padx=(0, 8))
            ttk.Button(row, text="打开数据目录", command=lambda: os.startfile(root)).pack(side="left")
            ttk.Label(page, text="新填写的 OSS 密钥会加密保存，无需设置系统环境变量。切换电脑或 Windows 用户后需重新填写。", style="Muted.TLabel", wraplength=940).pack(anchor="w")

        def save_settings(self):
            try:
                for variable in (self.chrome_path, self.cf_path):
                    if variable.get().strip() and not Path(variable.get().strip()).is_file():
                        raise ValueError("选择的程序路径不存在。")
                values = {key: variable.get() for key, variable in self.oss_vars.items()}
                self.manager.config.save_storage(self.oss_enabled.get(), values["endpoint"], values["bucket_name"], values["public_base_url"], values["access"], values["secret"])
                self.manager.config.save_settings({"chrome_path": self.chrome_path.get().strip(), "cloudflared_path": self.cf_path.get().strip()})
                self.oss_vars["access"].set("")
                self.oss_vars["secret"].set("")
                self.status_text.set("设置已保存，重新启动 API 后生效。")
            except Exception as exc:
                messagebox.showerror("保存失败", str(exc), parent=self.window)

        def action(self, callback, *args, on_done=None):
            if self.busy:
                return
            self.busy = True
            for button in self.buttons:
                button.configure(state="disabled")
            self.progress.start(12)
            self.status_text.set("正在执行，请稍候…")

            def work():
                try:
                    callback(*args)
                    self.events.put(("done", on_done))
                except Exception as exc:
                    self.events.put(("error", str(exc)))
            threading.Thread(target=work, daemon=True).start()

        def finish_action(self):
            self.busy = False
            for button in self.buttons:
                button.configure(state="normal")
            self.progress.stop()
            self.refresh(schedule=False)

        def drain(self):
            if self.closed:
                return
            try:
                while True:
                    kind, value = self.events.get_nowait()
                    if kind == "note":
                        self.status_text.set(value)
                    elif kind == "done":
                        self.finish_action()
                        self.status_text.set("操作完成，状态已刷新。")
                        if value:
                            value()
                    elif kind == "error":
                        self.finish_action()
                        self.status_text.set("操作失败：" + value[:130])
                        messagebox.showerror("操作未完成", value, parent=self.window)
                    elif kind == "snapshot":
                        self.refreshing = False
                        state, log = value
                        self.render_state(state)
                        if log is not None:
                            at_end = self.log_text.yview()[1] >= 0.98
                            self.log_text.configure(state="normal")
                            self.log_text.delete("1.0", "end")
                            self.log_text.insert("1.0", log)
                            self.log_text.configure(state="disabled")
                            if at_end:
                                self.log_text.see("end")
                    elif kind == "refresh_error":
                        self.refreshing = False
                        if not self.busy:
                            self.status_text.set("刷新失败：" + value[:130])
            except queue.Empty:
                pass
            if not self.closed:
                self.window.after(100, self.drain)

        def refresh(self, schedule=True):
            if self.closed:
                return
            if schedule:
                self.window.after(5000, self.refresh)
            if self.refreshing:
                return
            self.refreshing = True
            log_kind = self.log_kind.get() if self.tabs.index("current") == 3 else None

            def work():
                try:
                    state = self.manager.status()
                    log = self.manager.logs(log_kind) if log_kind else None
                    self.events.put(("snapshot", (state, log)))
                except Exception as exc:
                    self.events.put(("refresh_error", str(exc)))
            threading.Thread(target=work, daemon=True).start()

        def render_state(self, state):
            self.last_state = state
            service, cf = state["service"], state["cloudflare"]
            data = service["data"]
            self.values["API 服务"].set(service["state"])
            self.values["Cloudflare"].set(cf["state"])
            self.value_labels["API 服务"].configure(foreground="#0d8a83" if service["ok"] else "#64748b")
            self.value_labels["Cloudflare"].configure(foreground="#0d8a83" if cf["online"] else "#d08026" if cf["running"] else "#64748b")
            self.values["启用账号"].set(f"{sum(a['enabled'] for a in state['accounts'])} / {len(state['accounts'])}")
            self.values["排队 / 处理中"].set(f"{data.get('queue_size', 0)} / {data.get('processing_tasks', 0)}")
            self.public_url.set(cf["url"] or "启动 Cloudflare 后显示公网地址")
            readiness = "处理线程已就绪；登录结果请看通道日志" if service["ready"] else "处理通道尚未就绪"
            if data.get('waiting_for_accounts'):
                readiness = "所有账号已不可用，新任务排队等待解除熔断"
            elif service['ok'] and data.get('scheduler') != 'account_round_robin':
                readiness = "旧版 API 正在运行，重启 API 后启用账号轮询与熔断"
            ownership = " · 外部启动的 API，只读监测" if service["ok"] and not service["owned"] else ""
            self.readiness.set(f"本机 API：{LOCAL_API}  ·  {readiness}{ownership}")
            self.workers.delete(*self.workers.get_children())
            workers = data.get("workers", [])
            for worker in workers:
                status = "处理中" if worker.get("busy") else "空闲"
                if worker.get("circuit_open"):
                    status = "熔断 · 收尾中" if worker.get("busy") else "已熔断"
                elif worker.get("recovery_requested"):
                    status = "恢复中"
                elif worker.get("last_error"):
                    status = "有错误 · 查看日志"
                phases = {"queued": "等待任务", "checking_browser": "检查浏览器", "uploading": "上传图片",
                          "vectorizing": "矢量化处理中", "exporting": "导出", "downloading_result": "下载结果", "uploading_result": "上传 OSS"}
                self.workers.insert("", "end", values=(worker.get("channel_id"), status, phases.get(worker.get("phase"), worker.get("phase") or "—"),
                    worker.get("completed_count", 0), worker.get("failed_count", 0), worker.get("current_task_id") or "—"))
            if not workers:
                self.workers.insert("", "end", values=("暂无处理通道", "等待启动", "—", "—", "—", "—"))
            self.summary.set(f"可用账号 {data.get('available_accounts', '—')}  ·  已熔断 {data.get('circuit_open_accounts', 0)}  ·  浏览器 {data.get('worker_count', 0)}  ·  成功 {data.get('completed_tasks', 0)}  ·  失败 {data.get('failed_tasks', 0)}")
            self.refresh_accounts(state['accounts'])
            if not self.busy and self.status_text.get() == "正在检查本机状态…":
                self.status_text.set("准备就绪。请先检查账号和设置，然后点击“一键启动”。")

        def copy_public(self):
            value = self.public_url.get()
            if not value.startswith("https://"):
                messagebox.showinfo("暂无公网地址", "请先启动 Cloudflare，等待隧道建立。", parent=self.window)
                return
            self.window.clipboard_clear()
            self.window.clipboard_append(value)
            self.status_text.set("公网 API 地址已复制。")

        def restart_api(self):
            if messagebox.askyesno("重启 API", "重启会中断正在处理的任务，服务会在重启后恢复未完成任务。\n确认应用配置并重启？", parent=self.window):
                self.action(self.manager.restart_service)

        def stop_api(self):
            if messagebox.askyesno("停止 API", "停止后将暂停处理任务，确认继续？", parent=self.window):
                self.action(self.manager.stop, "service")

        def stop_all(self):
            if messagebox.askyesno("全部停止", "确认停止此管理器启动的 API 和 Cloudflare？\n正在处理的任务会被中断。", parent=self.window):
                self.action(self.manager.stop_all)

        def close(self):
            if self.busy:
                messagebox.showinfo("操作进行中", "请等待当前操作完成后再关闭窗口。", parent=self.window)
                return
            if self.manager.owned_process("service") or self.manager.owned_process("cloudflare"):
                answer = messagebox.askyesnocancel("退出管理中心", "是否同时停止 API 和 Cloudflare？\n\n是：停止后退出\n否：保留后台运行，仅关闭窗口\n取消：返回管理中心", parent=self.window)
                if answer is None:
                    return
                if answer:
                    self.action(self.manager.stop_all, on_done=self.destroy)
                    return
            self.destroy()

        def destroy(self):
            self.closed = True
            self.window.destroy()

    window = tk.Tk()
    if smoke:
        window.withdraw()
    desktop = Desktop(window)
    if smoke:
        window.after(1500, desktop.destroy)
    window.mainloop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--service", action="store_true")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = (args.data_dir or (Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent)).resolve()
    if args.service:
        return run_service(root)
    lock_file = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import msvcrt
            lock_file = (root / ".manager.lock").open("a+b")
            lock_file.seek(0)
            if not lock_file.read(1):
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, "管理中心已在运行，请切换到已打开的窗口。", "Vectorizer 管理中心", 64)
                return 0
        run_gui(root, args.smoke_test)
    except Exception:
        error = traceback.format_exc()
        try:
            (root / "manager-error.log").write_text(error, encoding="utf-8")
        except OSError:
            pass
        if args.smoke_test:
            raise
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "管理器启动失败，请确认目录可写，并查看 manager-error.log。\n\n" + str(sys.exc_info()[1]), "启动失败", 16)
        return 1
    finally:
        if lock_file:
            lock_file.close()
    return 0


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    raise SystemExit(main())
