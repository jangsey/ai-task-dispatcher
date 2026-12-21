"""Local Windows controller. Closing this window leaves the worker alone."""
import argparse
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from dispatcher import State
from intake import worker_running


def recent(directory):
    logs = list(directory.glob("listener-*.log"))
    if not logs:
        return "", "等待首次连接"
    log = max(logs, key=lambda p: p.stat().st_mtime_ns)
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 24000))
        text = stream.read().decode("utf-8", errors="replace")
    ok, failed = text.rfind('"poll_ok"'), text.rfind('"poll_blocked"')
    connection = "等待首次连接" if max(ok, failed) < 0 else (
        "最近轮询成功" if ok > failed else "连接失败，正在退避重试")
    return text, connection


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    directory = args.state_dir.resolve()
    if any((p / ".git").exists() for p in (directory, *directory.parents)):
        parser.error("state-dir must sit outside Git checkouts")
    state = State(directory / "inbox.sqlite3")
    window = tk.Tk()
    window.title("AI Task Dispatcher")
    window.geometry("760x510")
    window.minsize(540, 380)
    frame = ttk.Frame(window, padding=18)
    frame.pack(fill="both", expand=True)
    title = ttk.Label(frame, font=("Microsoft YaHei UI", 15, "bold"))
    title.pack(anchor="w")
    current = ttk.Label(frame, wraplength=510)
    current.pack(anchor="w", pady=10)
    buttons = ttk.Frame(frame)
    buttons.pack(fill="x")
    result = ttk.Label(frame, wraplength=510)
    result.pack(anchor="w", pady=7)
    log = ScrolledText(frame, height=14, font=("Consolas", 10), state="disabled",
                       background="#122237", foreground="#e0eef9", padx=10, pady=10)
    log.pack(fill="both", expand=True)
    ttk.Label(frame, text="关闭窗口不停止监听。停止后不再领取任务，在途操作可能需要时间结束。").pack(anchor="w", pady=6)
    pending = None
    last = None

    def command(*action):
        nonlocal pending
        if pending is not None:
            return
        python = Path(sys.executable).with_name("python.exe") if sys.platform == "win32" else sys.executable
        pending = subprocess.Popen([python, "-B", str(Path(__file__).with_name("intake.py")),
            "--config", str(args.config.resolve()), "--state-dir", str(directory), *action],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        result.config(text="处理中…")

    start = ttk.Button(buttons, text="开启监听", command=lambda: command(
        "start-background", "--execute", "--post-receipts"))
    stop = ttk.Button(buttons, text="停止监听", command=lambda: command("stop"))
    pause = ttk.Button(buttons, command=lambda: command("resume" if state.paused() else "pause"))
    for button in (start, stop, pause):
        button.pack(side="left", padx=(0, 8))

    def tick():
        nonlocal last, pending
        try:
            if pending is not None and pending.poll() is not None:
                output = pending.communicate()[0]
                result.config(text=output[-220:] if pending.returncode else "已发送操作请求")
                pending = None
            active = worker_running(directory)
            paused = state.paused()
            stopping = active and state.stop_requested()
            text, connection = recent(directory)
            label = "已停止" if not active else "停止中" if stopping else "已暂停派发" if paused else "监听中"
            title.config(text=label + "    ·    GitHub " + (connection if active else "未轮询"))
            rows = state.tasks()
            jobs = [row for row in rows if row["status"] in ("running", "cancel_requested")]
            current.config(text="当前任务  " + (jobs[0]["name"] if active and jobs else "无")
                           + "     待处理  " + str(sum(row["status"] == "pending" for row in rows)))
            start.config(state="disabled" if active or pending else "normal")
            stop.config(state="normal" if active and not stopping and not pending else "disabled")
            pause.config(text="恢复派发" if paused else "暂停派发")
            if text != last:
                log.config(state="normal")
                log.delete("1.0", "end")
                log.insert("end", text)
                log.see("end")
                log.config(state="disabled")
                last = text
        finally:
            window.after(1200, tick)

    tick()
    window.mainloop()
    state.close()


if __name__ == "__main__":
    main()
