"""透過 QProcess 執行 run.bat、即時串流日誌並支援完整中止程序樹"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import psutil
from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThread, Signal

import child_session
from paths import ROOT


def _norm(p: str | None) -> str:
    return os.path.normcase(os.path.abspath(p)) if p else ""


def _kill_proc_tree(procs: list[psutil.Process]) -> None:
    targets: list[psutil.Process] = []
    for p in procs:
        try:
            targets.extend(p.children(recursive=True))
            targets.append(p)
        except psutil.Error:
            pass
    for p in targets:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(targets, timeout=5)


class _ChildRunWorker(QThread):
    log_chunk = Signal(str)
    finished_code = Signal(int)

    def __init__(self, game_ids: list[str] | None):
        super().__init__()
        self.game_ids = list(game_ids or [])

    def run(self) -> None:
        code = child_session.stream_agent_run(self.game_ids, self.log_chunk.emit)
        self.finished_code.emit(code)


class RunnerController(QObject):
    started_run = Signal(list)
    log_received = Signal(str)
    finished_run = Signal(int)
    state_changed = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._proc: QProcess | None = None
        self._child_worker: _ChildRunWorker | None = None
        self._running_ids: list[str] = []

    def is_running(self) -> bool:
        proc_running = self._proc is not None and self._proc.state() != QProcess.ProcessState.NotRunning
        child_running = self._child_worker is not None and self._child_worker.isRunning()
        return proc_running or child_running

    def start_run(self, game_ids: list[str] | None = None, use_child_session: bool = False) -> bool:
        if self.is_running():
            return False

        if use_child_session:
            worker = _ChildRunWorker(game_ids)
            worker.log_chunk.connect(self.log_received.emit)
            worker.finished_code.connect(self._on_child_finished)
            self._child_worker = worker
            self._running_ids = list(game_ids or [])
            self.state_changed.emit(True)
            self.started_run.emit(self._running_ids)
            label = " ".join(game_ids) if game_ids else "全部啟用遊戲"
            self.log_received.emit(f">>> 在子畫面背景執行（目標：{label}）\n")
            worker.start()
            return True

        proc = QProcess(self)
        proc.setWorkingDirectory(str(ROOT))
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert("PYTHONIOENCODING", "utf-8")
        proc.setProcessEnvironment(env)

        proc.readyReadStandardOutput.connect(self._on_output)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)

        self._proc = proc
        self._running_ids = list(game_ids or [])
        self.state_changed.emit(True)
        self.started_run.emit(self._running_ids)

        label = " ".join(game_ids) if game_ids else "全部啟用遊戲"
        if getattr(sys, "frozen", False):
            args = ["--daily-cli"]
            if game_ids:
                args.append("run")
                args.extend(game_ids)
            self.log_received.emit(f">>> 啟動內建排程器（目標：{label}）\n")
            proc.start(sys.executable, args)
        else:
            args = ["/c", "run.bat"]
            if game_ids:
                args.append("run")
                args.extend(game_ids)
            self.log_received.emit(f">>> 啟動 run.bat（目標：{label}）\n")
            proc.start("cmd.exe", args)
        return True

    def stop_run(self, cfg: dict[str, Any]) -> None:
        if not self.is_running():
            return
        self.log_received.emit("\n>>> 正在強制停止執行中的任務與遊戲程序…\n")

        if self._child_worker and self._child_worker.isRunning():
            child_session.stop_agent_run()
            return

        assert self._proc is not None
        pid = self._proc.processId()
        if pid:
            try:
                _kill_proc_tree([psutil.Process(pid)])
            except psutil.Error:
                pass

        # 同步清理正在跑的 ok / 遊戲 / 啟動器程序
        target_ids = set(self._running_ids) if self._running_ids else {
            g["id"] for g in cfg.get("games", []) if g.get("enabled", True)
        }
        for g in cfg.get("games", []):
            if g["id"] not in target_ids:
                continue
            ok_dir = _norm((g.get("ok") or {}).get("dir"))
            maa_dir = _norm((g.get("maa") or {}).get("dir"))
            od_dir = _norm((g.get("od") or {}).get("dir"))
            m7a_dir = _norm((g.get("m7a") or {}).get("dir"))
            launcher_dir = _norm(g.get("launcher_dir"))
            game_names = {n.lower() for n in (g.get("game_processes") or [])}
            launcher_names = {n.lower() for n in (g.get("launcher_processes") or [])}

            to_kill: list[psutil.Process] = []
            for p in psutil.process_iter(["name", "exe"]):
                try:
                    pname = (p.info["name"] or "").lower()
                    pexe = _norm(p.info["exe"])
                    if ok_dir and pexe.startswith(ok_dir):
                        to_kill.append(p)
                    elif maa_dir and pexe.startswith(maa_dir):
                        to_kill.append(p)
                    elif od_dir and pexe.startswith(od_dir):
                        to_kill.append(p)
                    elif m7a_dir and pexe.startswith(m7a_dir):
                        to_kill.append(p)
                    elif pname in game_names:
                        to_kill.append(p)
                    elif pname in launcher_names and (not launcher_dir or pexe.startswith(launcher_dir)):
                        to_kill.append(p)
                except (psutil.Error, OSError):
                    pass
            if to_kill:
                _kill_proc_tree(to_kill)

        if self._proc and self._proc.state() != QProcess.ProcessState.NotRunning:
            self._proc.kill()

    def _on_output(self) -> None:
        if not self._proc:
            return
        raw = bytes(self._proc.readAllStandardOutput())
        text = raw.decode("utf-8", errors="replace")
        if text:
            self.log_received.emit(text)

    def _on_error(self, err) -> None:
        self.log_received.emit(f"\n[QProcess 錯誤] {err}\n")

    def _on_finished(self, exit_code: int, _exit_status) -> None:
        self._on_output()
        self.log_received.emit(f"\n>>> run.bat 已結束（exit={exit_code}）\n")
        self._proc = None
        self._running_ids = []
        self.state_changed.emit(False)
        self.finished_run.emit(exit_code)

    def _on_child_finished(self, exit_code: int) -> None:
        self.log_received.emit(f"\n>>> 子畫面執行已結束（exit={exit_code}）\n")
        self._child_worker = None
        self._running_ids = []
        self.state_changed.emit(False)
        self.finished_run.emit(exit_code)
