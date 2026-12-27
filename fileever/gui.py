"""Cross-platform FileEver desktop client."""
from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import desktop, progress
from .util import atomic_write_json, human_size, read_json

NAVY, INK, TEAL, MUTED = "#102a3b", "#18344a", "#007869", "#526b7d"
PAPER, WHITE, PALE = "#f1f5f8", "#ffffff", "#dff5ee"
FONT = {"win32": "Microsoft YaHei UI", "darwin": "PingFang SC"}.get(sys.platform, "Noto Sans CJK SC")


def label(parent, text, size=10, color=INK, bg=WHITE, weight="normal", **kwargs):
    return tk.Label(parent, text=text, fg=color, bg=bg, font=(FONT, size, weight), **kwargs)


class App:
    def __init__(self, root):
        self.root = root
        root.title("FileEver   ·   文件上传")
        icon = desktop.HOME / "uploader.ico"
        if sys.platform == "win32" and icon.exists():
            try:
                root.iconbitmap(default=str(icon))
            except tk.TclError:
                pass
        root.configure(bg=PAPER)
        root.geometry("900x640")
        root.minsize(760, 550)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.events = queue.Queue()
        self.busy = False
        self.rows, self.records = {}, {}
        self.controls = []
        try:
            saved = read_json(desktop.SETTINGS, {})
        except (OSError, ValueError):
            saved = {}
        self.repo = tk.StringVar(value=saved.get("repo", ""))
        self.destination = self.repo.get()
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10))
        style.configure("Treeview", rowheight=38, background=WHITE, fieldbackground=WHITE,
                        foreground=INK, borderwidth=0)
        style.configure("Treeview.Heading", background=PAPER, foreground=MUTED, relief="flat", padding=7)
        style.map("Treeview", background=[("selected", "#d3efe9")], foreground=[("selected", INK)])
        style.configure("TButton", background=WHITE, foreground=INK, padding=(13, 8), borderwidth=0)
        style.map("TButton", background=[("active", "#e1edf4")])
        style.configure("Go.TButton", background=TEAL, foreground=WHITE, font=(FONT, 10, "bold"))
        style.map("Go.TButton", background=[("disabled", "#c9d7df"), ("active", "#006054")],
                  foreground=[("disabled", "#486274")])
        style.configure("TNotebook", background=PAPER, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(18, 8), background=PAPER, foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", WHITE)], foreground=[("selected", TEAL)])
        style.configure("TProgressbar", background=TEAL, troughcolor="#dce6ec", borderwidth=0)
        top = tk.Frame(root, bg=NAVY, padx=24, pady=13)
        top.pack(fill="x")
        logo = tk.Canvas(top, width=42, height=38, bg=NAVY, highlightthickness=0)
        logo.pack(side="left", padx=(0, 10))
        for x, y, r in ((11, 22, 9), (20, 16, 12), (30, 22, 9)):
            logo.create_oval(x-r, y-r, x+r, y+r, fill="#69e5c1", outline="")
        logo.create_rectangle(11, 20, 30, 31, fill="#69e5c1", outline="")
        logo.create_line(20, 28, 20, 12, width=3, fill=NAVY, arrow="last")
        label(top, "FileEver", 17, WHITE, NAVY, "bold").pack(side="left")
        label(top, "本地上传", 11, "#bad0de", NAVY).pack(side="left", padx=15)
        label(top, "一次上传   /   云端补齐副本", 10, "#98e8d5", NAVY).pack(side="right")

        body = tk.Frame(root, bg=PAPER)
        body.pack(fill="both", expand=True, padx=22, pady=(16, 18))
        dest = tk.Frame(body, bg=WHITE, padx=14, pady=10)
        dest.pack(fill="x", pady=(0, 14))
        label(dest, "GitHub 仓库", weight="bold").pack(side="left", padx=(0, 12))
        entry = ttk.Entry(dest, textvariable=self.repo, font=(FONT, 11))
        entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.controls.append(entry)
        self.button(dest, "打开 Actions ↗", self.actions).pack(side="right", padx=(10, 0))

        lower = tk.Frame(body, bg=PAPER)
        lower.pack(side="bottom", fill="x")
        self.progress = ttk.Progressbar(lower, mode="determinate")
        self.progress.pack(fill="x", pady=(14, 8), ipady=0)
        self.status = label(lower, "选择文件开始。第一次使用请填写 用户名/仓库名。", 10, MUTED, PAPER,
                            anchor="w", justify="left", wraplength=695)
        self.status.pack(fill="x")
        label(lower, "公开账本会显示文件名、校验值和分享链接。请仅上传可公开的内容。", 9,
              "#86511e", PAPER, anchor="w").pack(fill="x", pady=(4, 0))

        self.tabs = ttk.Notebook(body)
        self.tabs.pack(fill="both", expand=True)
        self.tables = []
        for i, title in enumerate(("上传队列", "云端账本")):
            pane = tk.Frame(self.tabs, bg=WHITE, padx=14, pady=12)
            self.tabs.add(pane, text=title)
            bar = tk.Frame(pane, bg=WHITE)
            bar.pack(fill="x", pady=(0, 10))
            if i == 0:
                self.button(bar, "＋ 选择文件", self.choose).pack(side="left")
                self.button(bar, "移除所选", self.remove).pack(side="left", padx=6)
                self.start = self.button(bar, "上传并推送", self.send, True)
                self.start.pack(side="right")
                self.count = label(bar, "", 9, MUTED)
                self.count.pack(side="right", padx=12)
            else:
                self.button(bar, "刷新账本", self.refresh, True).pack(side="left")
                label(bar, "双击文件查看副本和链接", color=MUTED).pack(side="left", padx=14)
            box = tk.Frame(pane, bg=WHITE)
            box.pack(fill="both", expand=True)
            tree = ttk.Treeview(box, columns=("name", "size", "state", "links"), show="headings")
            scroll = ttk.Scrollbar(box, command=tree.yview)
            tree.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            tree.pack(fill="both", expand=True)
            for key, text, width in zip(tree["columns"], ("文件名", "大小", "状态", "可读副本"),
                                        (300, 110, 150, 100)):
                tree.heading(key, text=text, anchor="w")
                tree.column(key, width=width, stretch=key == "name", minwidth=72)
            tree.tag_configure("ok", foreground=TEAL)
            tree.tag_configure("error", foreground="#b4382b")
            tree.bind("<Double-1>", self.details)
            tree.bind("<Return>", self.details)
            self.tables.append(tree)
            blank = tk.Frame(tree, bg=WHITE)
            blank.place(relx=.5, rely=.56, anchor="center")
            label(blank, ("还没有待上传的文件", "查看 GitHub 上的副本状态")[i], 13,
                  INK, WHITE, "bold").pack()
            label(blank, ("点击「选择文件」可多选，或按 Ctrl + O", "点击「刷新账本」读取最新数据")[i],
                  color=MUTED).pack(pady=6)
            tree.blank = blank
        root.bind("<Control-o>", self.choose)
        root.bind("<Command-o>" if sys.platform == "darwin" else "<Control-O>", self.choose)
        self.update_count()
        root.after(100, self.poll)

    def button(self, parent, text, command, primary=False):
        b = ttk.Button(parent, text=text, command=command, style="Go.TButton" if primary else "TButton")
        self.controls.append(b)
        return b

    def update_count(self):
        self.count.configure(text=f"{len(self.rows)} 个文件")
        self.start.configure(state="normal" if self.rows and not self.busy else "disabled")
        for table in self.tables:
            if table.get_children():
                table.blank.place_forget()
            else:
                table.blank.place(relx=.5, rely=.56, anchor="center")

    def choose(self, event=None):
        if self.busy:
            return
        self.tabs.select(0)
        for name in filedialog.askopenfilenames(title="选择要上传的文件"):
            path = Path(name)
            if path not in self.rows:
                try:
                    size = human_size(path.stat().st_size)
                except OSError:
                    size = "未知"
                self.rows[path] = self.tables[0].insert("", "end", values=(path.name, size, "待上传", "—"))
        self.update_count()

    def remove(self):
        tree = self.tables[0]
        for path, item in list(self.rows.items()):
            if item in tree.selection():
                tree.delete(item)
                self.rows.pop(path)
                self.records.pop(item, None)
        self.update_count()

    def target(self):
        try:
            name = desktop.repository(self.repo.get())
            if name != self.destination:
                self.tables[1].delete(*self.tables[1].get_children())
                self.records.clear()
                for item in self.rows.values():
                    self.state(item, "待上传")
                    self.tables[0].set(item, "links", "—")
                self.destination = name
                self.update_count()
            atomic_write_json(desktop.SETTINGS, {"repo": name})
            return name
        except (ValueError, OSError) as exc:
            messagebox.showerror("请检查仓库设置", str(exc))

    def actions(self):
        name = self.target()
        if name:
            webbrowser.open(f"https://github.com/{name}/actions/workflows/fileever.yml")

    def send(self):
        repo = self.target()
        if not repo:
            return
        paths = [p for p, item in self.rows.items() if self.tables[0].set(item, "state") not in ("已推送", "账本已有")]
        if not paths:
            self.status.configure(text="这些文件已在账本中。请刷新云端账本查看副本状态。")
            return
        if messagebox.askokcancel("确认上传", f"向网盘上传 {len(paths)} 个文件，并签名推送到 {repo} 的 data 分支？\n\n公开账本会显示文件名、校验值和分享链接。请保留原文件，直到云端补齐副本。"):
            self.launch(lambda: desktop.upload(repo, paths, self.emit))

    def refresh(self):
        repo = self.target()
        if repo:
            self.launch(lambda: self.emit("history", desktop.history(repo)))

    def emit(self, *event):
        self.events.put(event)

    def launch(self, work):
        self.busy = True
        self.current = None
        self.errors = []
        for control in self.controls:
            control.configure(state="disabled")
        self.stage("正在连接 GitHub")
        def run():
            try:
                work()
            except Exception as exc:
                self.emit("error", str(exc))
            finally:
                self.emit("end")
        threading.Thread(target=run, daemon=True).start()

    def stage(self, text):
        self.status.configure(text=text)
        self.progress.stop()
        self.progress.configure(mode="indeterminate")
        self.progress.start(14)

    def state(self, item, text, tag=""):
        self.tables[0].set(item, "state", text)
        self.tables[0].item(item, tags=(tag,))

    def poll(self):
        try:
            while True:
                event, *args = self.events.get_nowait()
                self.handle(event, *args)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def handle(self, event, *args):
        if event == "file":
            self.current = self.rows[args[0]]
            self.tables[0].see(self.current)
            self.state(self.current, "计算校验值")
            self.stage("正在计算 SHA-256 并检查已有副本")
        elif event == "stage":
            self.stage(args[0])
        elif event == "upload":
            done, total = args
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(total, 1), value=done)
            self.state(self.current, "上传中")
            self.status.configure(text=f"正在上传首份副本   ·   已完成 {done} / {total} 个分片")
        elif event == "verify":
            self.state(self.current, "验证中")
            self.stage("正在验证可读性，请保留浏览器窗口")
        elif event == "result":
            path, text, record = args
            item = self.rows[path]
            self.records[item] = record
            self.state(item, text, "ok")
            self.tables[0].set(item, "links", f"{record.ok_count}/{record.quorum}")
        elif event == "failed":
            self.state(self.rows[args[0]], "失败，可重试", "error")
            self.errors.append(f"{args[0].name}：{args[1]}")
        elif event == "error":
            for item in self.rows.values():
                if self.tables[0].set(item, "state") == "待推送":
                    self.state(item, "未推送，可重试", "error")
            self.errors.append(args[0])
        elif event == "history":
            tree = self.tables[1]
            for item in tree.get_children():
                self.records.pop(("cloud", item), None)
                tree.delete(item)
            for r in args[0]:
                text = "已补齐" if not r.needs_repair else ("待补齐" if r.ok_count else "无可读副本")
                if r.waiting_thirds and not r.needs_repair:
                    text = "等待第三份"
                if r.needs_manual_recovery:
                    text = "需人工转存"
                item = tree.insert("", "end", values=(r.name, human_size(r.size), text,
                                   f"{r.ok_count}/{r.quorum}"), tags=("ok" if not r.needs_repair else "",))
                self.records["cloud", item] = r
            self.status.configure(text=f"已读取 {len(args[0])} 条云端记录，双击查看详情。")
        elif event == "end":
            self.busy = False
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            for control in self.controls:
                control.configure(state="normal")
            self.update_count()
            if self.errors:
                self.status.configure(text="部分操作未完成。检查提示后可再次点击上传。")
                messagebox.showerror("FileEver", "\n".join(self.errors[:6]))
            elif self.current:
                self.status.configure(text="账本已同步。Actions 每 6 小时补齐副本，也可打开 Actions 手动运行。")

    def details(self, event):
        tree = event.widget
        item = tree.focus()
        record = self.records.get(item if tree == self.tables[0] else ("cloud", item))
        if not record:
            return
        win = tk.Toplevel(self.root)
        win.title("副本详情")
        win.configure(bg=WHITE, padx=20, pady=20)
        label(win, record.name, 13, weight="bold", wraplength=520).pack(anchor="w")
        label(win, f"{human_size(record.size)}   ·   {record.key}", color=MUTED).pack(anchor="w", pady=8)
        for host, date in record.waiting_thirds.items():
            label(win, f"{host} 第三份计划时间  {date}", color=TEAL).pack(anchor="w")
        if record.needs_manual_recovery:
            label(win, "可读副本已丢失，请从仍存在的平台手动下载后重新上传。", color="#b4382b").pack(anchor="w")
        for copy in record.copies:
            row = tk.Frame(win, bg=WHITE)
            row.pack(fill="x", pady=5)
            label(row, f"{copy.label}   ·   {copy.status}", anchor="w", width=28).pack(side="left")
            if copy.url:
                link = ttk.Entry(row, width=39)
                link.insert(0, copy.url)
                link.configure(state="readonly")
                link.pack(side="left", padx=6)
                ttk.Button(row, text="复制", command=lambda url=copy.url: self.copy(url)).pack(side="right")
        label(win, "ok 表示读取校验通过，present 仅确认文件存在。", color=MUTED).pack(anchor="w", pady=10)

    def copy(self, url):
        self.root.clipboard_clear()
        self.root.clipboard_append(url)

    def close(self):
        if self.busy:
            messagebox.showinfo("FileEver", "请等待当前任务结束，避免中断签名或推送。")
            return
        self.root.destroy()


def main():
    progress.set_quiet(True)
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
