"""手遊日活管家 — PySide6 + Fluent Design 桌面應用程式"""
from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

if len(sys.argv) >= 4 and sys.argv[1] == "--watch-startup-guard":
    import startup_guard

    sys.exit(startup_guard.watch_main(sys.argv[2], sys.argv[3]))

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    FluentIcon as FIF,
    FluentWindow,
    InfoBar,
    InfoBarPosition,
    MessageBox,
    MessageBoxBase,
    NavigationItemPosition,
    RadioButton,
    SubtitleLabel,
    Theme,
    setTheme,
)

import child_session
import hoyolab_client
import notifier
import real_desktop
from paths import ROOT
import skport_client
import tracker
import updater
from version import __version__
from ui.child_session_view import ChildSessionInterface
from ui.dashboard import DashboardInterface
from ui.history_view import HistoryInterface
from ui.news_view import GameNewsInterface
from ui.runner_controller import RunnerController
from ui.scripts_view import ScriptSettingsInterface
from ui.settings_view import SettingsInterface, _UpdateCheckWorker
from ui.tasks_view import TaskProgressInterface

LOG_DIR = ROOT / "logs"
IPC_NAME = "DailyGameRunnerUI"


def _setup_excepthook() -> None:
    def _hook(exc_type, exc_value, exc_tb) -> None:
        LOG_DIR.mkdir(exist_ok=True)
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        with open(LOG_DIR / "ui.log", "a", encoding="utf-8") as f:
            f.write(text + "\n")
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook


def _pythonw_or_self() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pw = exe.with_name("pythonw.exe")
        if pw.exists():
            return str(pw)
    return shutil.which("pythonw") or sys.executable


def leave_app_container(no_elevate: bool) -> None:
    """被封裝 App 關在隔離環境裡時，請檔案總管重新啟動自己，不然子畫面的自啟動保護會無效"""
    if not real_desktop.registry_is_private():
        return
    own = [] if getattr(sys, "frozen", False) else [str(Path(__file__).resolve())]
    exe = sys.executable if getattr(sys, "frozen", False) else _pythonw_or_self()
    if real_desktop.launch(exe, [*own, *sys.argv[1:], "--relaunched"], str(ROOT), "open" if no_elevate else "runas"):
        sys.exit(0)


def ensure_admin(no_elevate: bool) -> None:
    if no_elevate:
        return
    try:
        if ctypes.windll.shell32.IsUserAnAdmin():
            return
    except Exception:
        return
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        exe = _pythonw_or_self()
        params = subprocess.list2cmdline([str(Path(__file__).resolve()), *sys.argv[1:]])
    ret = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", exe, params, str(ROOT), 1
    )
    if ret <= 32:
        sys.exit(1)
    sys.exit(0)


def _try_notify_existing_instance(message: bytes = b"SHOW") -> bool:
    sock = QLocalSocket()
    sock.connectToServer(IPC_NAME)
    if sock.waitForConnected(400):
        sock.write(message)
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True
    return False


class CloseConfirmDialog(MessageBoxBase):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.titleLabel = SubtitleLabel("關閉手遊日活管家", self)
        self.descLabel = BodyLabel(
            "請問要縮小至系統匣背景待命（維持 23:00 提醒），還是直接關閉程式？", self
        )
        self.trayRadio = RadioButton("縮小至系統匣背景待命", self)
        self.exitRadio = RadioButton("直接關閉程式", self)
        self.trayRadio.setChecked(True)
        self.rememberCheck = CheckBox("記住我的選擇，下次不再詢問", self)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.descLabel)
        self.viewLayout.addWidget(self.trayRadio)
        self.viewLayout.addWidget(self.exitRadio)
        self.viewLayout.addWidget(self.rememberCheck)

        self.yesButton.setText("確定")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(400)

    def selected_action(self) -> str:
        return "exit" if self.exitRadio.isChecked() else "tray"

    def remember(self) -> bool:
        return self.rememberCheck.isChecked()


class _HoYoLabFetchWorker(QThread):
    finished_fetch = Signal(bool, str, dict)

    def __init__(self, hoyolab_cfg: dict):
        super().__init__()
        self.hoyolab_cfg = hoyolab_cfg

    def run(self) -> None:
        ok, msg, cache = hoyolab_client.fetch_all(self.hoyolab_cfg)
        self.finished_fetch.emit(ok, msg, cache)


class _SkportFetchWorker(QThread):
    finished_fetch = Signal(bool, str, dict)

    def __init__(self, skport_cfg: dict):
        super().__init__()
        self.skport_cfg = skport_cfg

    def run(self) -> None:
        ok, msg, cache = skport_client.fetch_all(self.skport_cfg)
        self.finished_fetch.emit(ok, msg, cache)


class MainWindow(FluentWindow):
    def __init__(self, ipc_server: QLocalServer | None = None):
        super().__init__()
        self._ipc_server = ipc_server
        self._force_quit = False
        self._tray_tip_shown = False
        self._hoyolab_worker: _HoYoLabFetchWorker | None = None
        self._hoyolab_silent = True
        self._skport_worker: _SkportFetchWorker | None = None
        self._skport_silent = True

        self.cfg = tracker.load_yaml_config()
        self.notify_cfg = notifier.load_notify_config()
        self.hoyolab_cfg = hoyolab_client.load_hoyolab_config()
        self.hoyolab_cache = hoyolab_client.load_hoyolab_cache()
        self.skport_cfg = skport_client.load_skport_config()
        self.skport_cache = skport_client.load_skport_cache()
        self.progress = tracker.sync_from_ok_logs(self.cfg)
        self._last_cycle_date = tracker.get_cycle_date(
            reset_hour=int(self.cfg.get("settings", {}).get("reset_hour", 4))
        )

        self._apply_saved_theme()
        self.setWindowTitle(f"手遊日活管家 v{__version__}")
        self.resize(1060, 760)
        self.setMinimumSize(880, 620)
        self._app_icon = self._load_app_icon()
        self.setWindowIcon(self._app_icon)

        # 子頁面（每個都已在各自 __init__ 設好 objectName）
        self.dashboard = DashboardInterface(self)
        self.tasks_view = TaskProgressInterface(self)
        self.news_view = GameNewsInterface(self)
        self.child_session_view = ChildSessionInterface(self)
        self.history_view = HistoryInterface(self)
        self.scripts_view = ScriptSettingsInterface(self)
        self.settings_view = SettingsInterface(self)

        self.addSubInterface(self.dashboard, FIF.HOME, "總覽與執行")
        self.addSubInterface(self.tasks_view, FIF.CHECKBOX, "每日 / 每週任務")
        self.addSubInterface(self.news_view, FIF.MEGAPHONE, "遊戲情報")
        self.addSubInterface(self.child_session_view, FIF.VIDEO, "子畫面")
        self.addSubInterface(self.history_view, FIF.HISTORY, "執行歷史")
        self.addSubInterface(self.scripts_view, FIF.APPLICATION, "腳本設定")
        self.addSubInterface(
            self.settings_view, FIF.SETTING, "通知與設定", NavigationItemPosition.BOTTOM
        )

        self.dashboard.set_child_mode(bool(child_session.load_config().get("enabled", False)))

        # 執行控制器
        self.runner = RunnerController(self)
        self._connect_signals()
        self._setup_tray()
        self._setup_ipc()

        # 定期檢查 23:00 通知與換日重置（每 30 秒）
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

        # 桌寵的請求：連接子畫面，代理就緒後開始執行
        self._pet_run: list[str] | None = None
        self._pet_run_until = 0.0
        self._pet_timer = QTimer(self)
        self._pet_timer.setInterval(1000)
        self._pet_timer.timeout.connect(self._on_pet_tick)
        self._pet_timer.start()

        # 定期自動更新 HoYoLAB / SKPORT 即時資訊（預設 30 分鐘）
        self._hoyolab_timer = QTimer(self)
        self._hoyolab_timer.timeout.connect(lambda: self._refresh_hoyolab(silent=True))
        self._sync_hoyolab_timer()

        self._skport_timer = QTimer(self)
        self._skport_timer.timeout.connect(lambda: self._refresh_skport(silent=True))
        self._sync_skport_timer()

        self.refresh_all(sync_logs=False)
        self.scripts_view.load_values(self.cfg)
        self.settings_view.load_values(
            self.cfg,
            self.notify_cfg,
            self.hoyolab_cfg,
            self.hoyolab_cache,
            self.skport_cfg,
            self.skport_cache,
        )

        if self.hoyolab_cfg.get("enabled", True) and str(self.hoyolab_cfg.get("cookie", "")).strip():
            QTimer.singleShot(1500, lambda: self._refresh_hoyolab(silent=True))
        if self.skport_cfg.get("enabled", True) and str(
            self.skport_cfg.get("account_token", "") or self.skport_cfg.get("cred", "")
        ).strip():
            QTimer.singleShot(2000, lambda: self._refresh_skport(silent=True))

        self._startup_update_worker: _UpdateCheckWorker | None = None
        QTimer.singleShot(5000, self._startup_update_check)
        QTimer.singleShot(2500, lambda: self.news_view.fetch(False))

        try:
            ok, msg = child_session.recover_startup_guard()
        except Exception as exc:
            ok, msg = False, str(exc)
        if not ok:
            QTimer.singleShot(
                300,
                lambda m=msg: InfoBar.warning(
                    "啟動項還原提醒",
                    m,
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=8000,
                    parent=self,
                ),
            )

    def _load_app_icon(self) -> QIcon:
        for candidate in (
            ROOT / "icon.jpg",
            ROOT / "icon.png",
            ROOT / "icon.ico",
            Path(r"E:\ok-nte\data\apps\ok-nte\working\icons\icon.ico"),
            Path(r"E:\ok-ww\data\apps\ok-ww\working\icons\icon.ico"),
        ):
            if candidate.exists():
                icon = QIcon(str(candidate))
                if not icon.isNull():
                    return icon
        return self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)

    def _apply_saved_theme(self) -> None:
        th = self.notify_cfg.get("theme", "auto")
        mapping = {"auto": Theme.AUTO, "light": Theme.LIGHT, "dark": Theme.DARK}
        setTheme(mapping.get(th, Theme.AUTO))

    def _connect_signals(self) -> None:
        self.dashboard.run_all_requested.connect(self._run_all)
        self.dashboard.run_single_requested.connect(self._run_single)
        self.dashboard.stop_requested.connect(self._stop_run)
        self.dashboard.sync_requested.connect(self._manual_sync)
        self.dashboard.open_tasks_requested.connect(self._open_game_tasks)
        self.dashboard.game_enabled_changed.connect(self._on_game_enabled_changed)
        self.dashboard.game_option_changed.connect(self._on_game_option_changed)
        self.dashboard.hoyolab_refresh_requested.connect(self._refresh_all_live_stats)
        self.dashboard.child_mode_changed.connect(self._on_dashboard_child_mode)

        self.child_session_view.mode_changed.connect(self._on_child_view_mode)

        self.tasks_view.sync_requested.connect(self._manual_sync)
        self.tasks_view.progress_updated.connect(lambda: self.refresh_all(sync_logs=False))

        self.scripts_view.scripts_saved.connect(self._on_scripts_saved)
        self.settings_view.settings_saved.connect(self._on_settings_saved)
        self.settings_view.hoyolab_updated.connect(self._on_hoyolab_updated)
        self.settings_view.skport_updated.connect(self._on_skport_updated)
        self.settings_view.update_restart_requested.connect(self._quit_app)

        self.runner.log_received.connect(self.dashboard.append_log)
        self.runner.state_changed.connect(self.dashboard.set_running_state)
        self.runner.finished_run.connect(self._on_run_finished)

    def _setup_tray(self) -> None:
        self.tray_icon = QSystemTrayIcon(self._app_icon, self)
        self.tray_icon.setToolTip(f"手遊日活管家 v{__version__}")
        menu = QMenu(self)

        act_show = QAction("開啟主視窗", self)
        act_show.triggered.connect(self.show_and_focus)
        act_run = QAction("立即執行 run.bat", self)
        act_run.triggered.connect(self._run_all)
        act_check = QAction("立即檢查未完成日程", self)
        act_check.triggered.connect(self._check_now_toast)
        act_quit = QAction("完全退出", self)
        act_quit.triggered.connect(self._quit_app)

        menu.addAction(act_show)
        menu.addAction(act_run)
        menu.addAction(act_check)
        menu.addSeparator()
        menu.addAction(act_quit)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.show()

    def _setup_ipc(self) -> None:
        if not self._ipc_server:
            return
        self._ipc_server.newConnection.connect(self._on_ipc_connection)

    def _on_ipc_connection(self) -> None:
        if not self._ipc_server:
            return
        while self._ipc_server.hasPendingConnections():
            sock = self._ipc_server.nextPendingConnection()
            if sock:
                sock.waitForReadyRead(200)
                data = bytes(sock.readAll()).decode("utf-8", errors="ignore")
                sock.disconnectFromServer()
                if "SHOW" in data or "NEWS" in data:
                    self.show_and_focus()
                if "NEWS" in data:
                    self.switchTo(self.news_view)

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_and_focus()

    def show_and_focus(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_app(self) -> None:
        self._force_quit = True
        if self.runner.is_running():
            self.runner.stop_run(self.cfg)
        if self._hoyolab_worker and self._hoyolab_worker.isRunning():
            self._hoyolab_worker.quit()
            self._hoyolab_worker.wait(1500)
        if self._skport_worker and self._skport_worker.isRunning():
            self._skport_worker.quit()
            self._skport_worker.wait(1500)
        self.news_view.shutdown()
        self.child_session_view.cleanup_on_exit()
        self.tray_icon.hide()
        app = QApplication.instance()
        if app:
            app.quit()

    def closeEvent(self, event) -> None:
        if self._force_quit:
            super().closeEvent(event)
            return

        action = str(self.notify_cfg.get("close_action", "ask"))
        if action == "ask":
            dlg = CloseConfirmDialog(self)
            if not dlg.exec():
                event.ignore()
                return
            action = dlg.selected_action()
            if dlg.remember():
                self.notify_cfg["close_action"] = action
                self.notify_cfg["close_to_tray"] = action == "tray"
                notifier.save_notify_config(self.notify_cfg)
                self.settings_view.load_values(self.cfg, self.notify_cfg)

        if action == "tray" and QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()
            self.hide()
            if not self._tray_tip_shown:
                self._tray_tip_shown = True
                self.tray_icon.showMessage(
                    "手遊日活管家",
                    "已縮小至系統匣背景待命（將於設定時間檢查未完成日程）。右鍵圖示可完全退出。",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return

        event.accept()
        self._quit_app()

    # ----------------------------------------------------------------- 事件處理
    def refresh_all(self, sync_logs: bool = False) -> None:
        self.cfg = tracker.load_yaml_config()
        self.notify_cfg = notifier.load_notify_config()
        self.hoyolab_cfg = hoyolab_client.load_hoyolab_config()
        self.hoyolab_cache = hoyolab_client.load_hoyolab_cache()
        self.skport_cfg = skport_client.load_skport_config()
        self.skport_cache = skport_client.load_skport_cache()
        if sync_logs:
            self.progress = tracker.sync_from_ok_logs(self.cfg)
        else:
            self.progress = tracker.load_progress()
        self.dashboard.refresh(
            self.cfg,
            self.progress,
            self.notify_cfg,
            hoyolab_cache=self.hoyolab_cache,
            skport_cache=self.skport_cache,
        )
        self.tasks_view.refresh(self.cfg, self.progress)
        self.history_view.refresh(self.cfg, self.progress)
        self.news_view.refresh(self.cfg)

    def _on_dashboard_child_mode(self, enabled: bool) -> None:
        self.child_session_view.set_mode_enabled(enabled)

    def _on_child_view_mode(self, enabled: bool) -> None:
        self.dashboard.set_child_mode(enabled)

    def _start_with_mode(self, game_ids: list[str] | None) -> None:
        cs_cfg = child_session.load_config()
        use_child = bool(cs_cfg.get("enabled", False))
        if use_child and child_session.ping_agent(timeout=0.6) is None:
            InfoBar.warning(
                "尚未連接子畫面",
                "已開啟子畫面模式，請先點「連接子畫面」並等待 Agent 就緒後再執行。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=4500,
                parent=self,
            )
            self.switchTo(self.child_session_view)
            return
        if use_child and child_session.find_host_epic_procs():
            if cs_cfg.get("auto_close_host_epic", True):
                child_session.close_host_epic()
                InfoBar.info(
                    "已自動關閉主桌面 Epic",
                    "已關閉主系統的 Epic Games Launcher，避免子畫面登入衝突。",
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=3500,
                    parent=self,
                )
            else:
                self.show_and_focus()
                box = MessageBox(
                    "偵測到主桌面正在執行 Epic Games Launcher",
                    "主系統的 Epic 與子畫面同時開啟可能導致登入失敗或卡住。\n是否先關閉主桌面的 Epic 再繼續執行？",
                    self,
                )
                box.yesButton.setText("關閉主桌面 Epic 並執行")
                box.cancelButton.setText("取消")
                if box.exec():
                    child_session.close_host_epic()
                else:
                    return
        if not self.runner.start_run(game_ids, use_child_session=use_child):
            InfoBar.warning(
                "任務執行中",
                "目前已有任務正在執行，請等待完成或先停止。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=2500,
                parent=self,
            )

    def _on_pet_tick(self) -> None:
        ids = child_session.take_run_request()
        if ids is not None and not self.runner.is_running():
            known = {g["id"] for g in tracker.load_yaml_config().get("games", [])}
            if all(i in known for i in ids):
                if not child_session.load_password()[1] or not child_session.renders_when_minimized():
                    self.show_and_focus()  # 要輸入密碼，或縮小會讓子畫面停止更新
                elif not self.isVisible():
                    self.showMinimized()
                self.switchTo(self.child_session_view)
                if child_session.ping_agent(timeout=0.5) is None and self.child_session_view.connect_btn.isEnabled():
                    self.child_session_view.connect_child_session()  # 可能停在密碼對話框，所以連完才記下請求
                self._pet_run, self._pet_run_until = ids, time.monotonic() + 180
        if self._pet_run is None:
            return
        if child_session.ping_agent(timeout=0.5) is not None:
            ids, self._pet_run = self._pet_run, None
            self._start_with_mode(ids or None)
        elif time.monotonic() > self._pet_run_until or self.child_session_view.connect_btn.isEnabled():
            self._pet_run = None  # 沒連上、取消輸入密碼或中途斷線：不留到下次連接才突然開始
            self.show_and_focus()  # 原因寫在子畫面頁

    def _run_all(self) -> None:
        self._start_with_mode(None)

    def _run_single(self, game_id: str) -> None:
        self._start_with_mode([game_id])

    def _stop_run(self) -> None:
        self.runner.stop_run(self.cfg)

    def _on_run_finished(self, exit_code: int) -> None:
        self.refresh_all(sync_logs=True)
        self._refresh_hoyolab(silent=True)
        self._refresh_skport(silent=True)
        if exit_code == 0:
            InfoBar.success(
                "執行完畢",
                "run.bat 已結束並已更新任務進度",
                position=InfoBarPosition.TOP_RIGHT,
                duration=3500,
                parent=self,
            )
        else:
            InfoBar.warning(
                "執行結束",
                f"run.bat 已結束（exit={exit_code}），請查看即時輸出或日誌",
                position=InfoBarPosition.TOP_RIGHT,
                duration=4000,
                parent=self,
            )

    def _manual_sync(self) -> None:
        self.refresh_all(sync_logs=True)
        InfoBar.success(
            "同步完成",
            "已重新掃描 ok-script 日誌並更新進度",
            position=InfoBarPosition.TOP_RIGHT,
            duration=2500,
            parent=self,
        )

    def _open_game_tasks(self, game_id: str) -> None:
        self.tasks_view.select_game(game_id)
        self.switchTo(self.tasks_view)

    def _on_game_enabled_changed(self, game_id: str, enabled: bool) -> None:
        cfg = tracker.load_yaml_config()
        for g in cfg.get("games", []):
            if g["id"] == game_id:
                g["enabled"] = bool(enabled)
                break
        tracker.save_yaml_config(cfg)
        self.refresh_all(sync_logs=False)

    def _on_game_option_changed(self, game_id: str, key: str, value: bool) -> None:
        cfg = tracker.load_yaml_config()
        for g in cfg.get("games", []):
            if g["id"] == game_id:
                g[key] = bool(value)
                break
        tracker.save_yaml_config(cfg)
        self.refresh_all(sync_logs=False)

    def _on_scripts_saved(self) -> None:
        self.refresh_all(sync_logs=True)

    def _on_settings_saved(self) -> None:
        self._sync_hoyolab_timer()
        self._sync_skport_timer()
        self.refresh_all(sync_logs=False)

    def _sync_hoyolab_timer(self) -> None:
        h_cfg = hoyolab_client.load_hoyolab_config()
        self.hoyolab_cfg = h_cfg
        mins = max(5, min(180, int(h_cfg.get("refresh_interval_minutes", 30))))
        self._hoyolab_timer.setInterval(mins * 60_000)
        if h_cfg.get("enabled", True) and h_cfg.get("auto_refresh", True):
            if not self._hoyolab_timer.isActive():
                self._hoyolab_timer.start()
        else:
            self._hoyolab_timer.stop()

    def _sync_skport_timer(self) -> None:
        s_cfg = skport_client.load_skport_config()
        self.skport_cfg = s_cfg
        mins = max(5, min(180, int(s_cfg.get("refresh_interval_minutes", 30))))
        self._skport_timer.setInterval(mins * 60_000)
        if s_cfg.get("enabled", True) and s_cfg.get("auto_refresh", True):
            if not self._skport_timer.isActive():
                self._skport_timer.start()
        else:
            self._skport_timer.stop()

    def _refresh_all_live_stats(self) -> None:
        h_cfg = hoyolab_client.load_hoyolab_config()
        s_cfg = skport_client.load_skport_config()
        has_h = bool(h_cfg.get("enabled", True) and str(h_cfg.get("cookie", "")).strip())
        has_s = bool(
            s_cfg.get("enabled", True)
            and str(s_cfg.get("account_token", "") or s_cfg.get("cred", "")).strip()
        )
        if not has_h and not has_s:
            InfoBar.warning(
                "尚未連線帳號",
                "請先至「通知與設定」登入 HoYoLAB 或 SKPORT 帳號。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=3500,
                parent=self,
            )
            self.switchTo(self.settings_view)
            return
        if has_h:
            self._refresh_hoyolab(silent=False)
        if has_s:
            self._refresh_skport(silent=False)

    def _refresh_hoyolab(self, silent: bool = False) -> None:
        h_cfg = hoyolab_client.load_hoyolab_config()
        if not h_cfg.get("enabled", True):
            if not silent:
                InfoBar.info("HoYoLAB 已停用", "請先在「通知與設定」開啟 HoYoLAB 即時資訊。", position=InfoBarPosition.TOP_RIGHT, duration=3000, parent=self)
            return
        if not str(h_cfg.get("cookie", "")).strip():
            if not silent:
                InfoBar.warning("尚未連線 HoYoLAB", "請先至「通知與設定」登入或填入 HoYoLAB Cookie。", position=InfoBarPosition.TOP_RIGHT, duration=3500, parent=self)
                self.switchTo(self.settings_view)
            return
        if self._hoyolab_worker and self._hoyolab_worker.isRunning():
            return
        self._hoyolab_silent = silent
        if not silent:
            self.dashboard.hoyolab_btn.setEnabled(False)
            self.dashboard.hoyolab_btn.setText("更新中…")
        self._hoyolab_worker = _HoYoLabFetchWorker(h_cfg)
        self._hoyolab_worker.finished_fetch.connect(self._on_hoyolab_fetched)
        self._hoyolab_worker.start()

    def _on_hoyolab_fetched(self, ok: bool, msg: str, cache: dict) -> None:
        self.dashboard.hoyolab_btn.setEnabled(True)
        self.dashboard.hoyolab_btn.setText("更新即時資訊")
        self.hoyolab_cache = cache
        self.hoyolab_cfg = hoyolab_client.load_hoyolab_config()
        if ok:
            self.progress = tracker.sync_from_ok_logs(self.cfg)
        self.dashboard.refresh(
            self.cfg,
            self.progress,
            self.notify_cfg,
            hoyolab_cache=self.hoyolab_cache,
            skport_cache=self.skport_cache,
        )
        self.tasks_view.refresh(self.cfg, self.progress)
        self.history_view.refresh(self.cfg, self.progress)
        self.settings_view.load_values(
            self.cfg,
            self.notify_cfg,
            self.hoyolab_cfg,
            self.hoyolab_cache,
            self.skport_cfg,
            self.skport_cache,
        )
        if not self._hoyolab_silent:
            bar = InfoBar.success if ok else InfoBar.error
            bar("HoYoLAB 即時資訊", msg, position=InfoBarPosition.TOP_RIGHT, duration=3500, parent=self)

    def _on_hoyolab_updated(self) -> None:
        self._sync_hoyolab_timer()
        self.refresh_all(sync_logs=False)

    def _refresh_skport(self, silent: bool = False) -> None:
        s_cfg = skport_client.load_skport_config()
        if not s_cfg.get("enabled", True):
            return
        if not str(s_cfg.get("account_token", "") or s_cfg.get("cred", "")).strip():
            return
        if self._skport_worker and self._skport_worker.isRunning():
            return
        self._skport_silent = silent
        if not silent:
            self.dashboard.hoyolab_btn.setEnabled(False)
            self.dashboard.hoyolab_btn.setText("更新中…")
        self._skport_worker = _SkportFetchWorker(s_cfg)
        self._skport_worker.finished_fetch.connect(self._on_skport_fetched)
        self._skport_worker.start()

    def _on_skport_fetched(self, ok: bool, msg: str, cache: dict) -> None:
        self.dashboard.hoyolab_btn.setEnabled(True)
        self.dashboard.hoyolab_btn.setText("更新即時資訊")
        self.skport_cache = cache
        self.skport_cfg = skport_client.load_skport_config()
        self.dashboard.refresh(
            self.cfg,
            self.progress,
            self.notify_cfg,
            hoyolab_cache=self.hoyolab_cache,
            skport_cache=self.skport_cache,
        )
        self.settings_view.load_values(
            self.cfg,
            self.notify_cfg,
            self.hoyolab_cfg,
            self.hoyolab_cache,
            self.skport_cfg,
            self.skport_cache,
        )
        if not self._skport_silent:
            bar = InfoBar.success if ok else InfoBar.error
            bar("SKPORT 即時資訊", msg, position=InfoBarPosition.TOP_RIGHT, duration=3500, parent=self)

    def _on_skport_updated(self) -> None:
        self._sync_skport_timer()
        self.refresh_all(sync_logs=False)

    def _startup_update_check(self) -> None:
        u_cfg = updater.load_update_config()
        repo = updater.normalize_repo(str(u_cfg.get("repo", "")))
        if not repo:
            return
        if not (u_cfg.get("check_on_startup", True) or u_cfg.get("auto_update", False)):
            return
        if self._startup_update_worker and self._startup_update_worker.isRunning():
            return
        self._startup_update_worker = _UpdateCheckWorker(repo)
        self._startup_update_worker.finished_check.connect(self._on_startup_update_checked)
        self._startup_update_worker.start()

    def _on_startup_update_checked(self, res: dict) -> None:
        self.settings_view.apply_check_result(res, silent=True)
        if not (res.get("ok") and res.get("has_update")):
            return
        u_cfg = updater.load_update_config()
        latest = str(res.get("latest_version") or "")
        if u_cfg.get("auto_update", False) and not self.runner.is_running():
            InfoBar.info(
                "自動更新",
                f"發現新版本 v{latest}，正在自動下載並更新…",
                position=InfoBarPosition.TOP_RIGHT,
                duration=4000,
                parent=self,
            )
            self.settings_view.start_update(auto=True)
        else:
            InfoBar.info(
                "發現新版本",
                f"已有新版本 v{latest}（目前 v{__version__}），請至「通知與設定」更新。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=5000,
                parent=self,
            )

    def _check_now_toast(self) -> None:
        report = notifier.evaluate_unfinished(self.cfg, self.notify_cfg)
        notifier.send_windows_toast(report["title"], report["toast_body"], tray_icon=self.tray_icon)

    def _on_tick(self) -> None:
        cfg = tracker.load_yaml_config()
        reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
        cur_cycle = tracker.get_cycle_date(reset_hour=reset_hour)
        if cur_cycle != self._last_cycle_date:
            self._last_cycle_date = cur_cycle
            self.refresh_all(sync_logs=True)

        res = notifier.check_and_notify_if_due(tray_icon=self.tray_icon)
        if res is not None:
            self.refresh_all(sync_logs=False)


def main() -> None:
    if "--child-agent" in sys.argv[1:]:
        import child_session

        elevated = "--elevated" in sys.argv[1:]
        any_sess = "--any-session" in sys.argv[1:]
        sys.exit(child_session.run_agent(any_session=any_sess, elevated_relaunch=elevated))

    if "--daily-cli" in sys.argv[1:]:
        sys.argv = [sys.argv[0], *[a for a in sys.argv[1:] if a != "--daily-cli"]]
        import daily

        daily.main()
        return

    if "--notify-check" in sys.argv[1:]:
        notifier.check_and_notify_if_due()
        return

    parser = argparse.ArgumentParser(description="手遊日活管家桌面介面")
    parser.add_argument("--no-elevate", action="store_true", help="跳過系統管理員權限提權")
    parser.add_argument("--minimized", action="store_true", help="啟動時縮小至系統匣")
    parser.add_argument("--page", choices=("news",), help="啟動後打開的頁面")
    parser.add_argument("--relaunched", action="store_true", help=argparse.SUPPRESS)  # 只重新啟動一次，免得繞圈
    args = parser.parse_args()

    _setup_excepthook()
    if not args.relaunched:
        leave_app_container(args.no_elevate)
    ensure_admin(args.no_elevate)

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DailyGameRunner.Desktop")
    except Exception:
        pass

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    if _try_notify_existing_instance(b"NEWS" if args.page == "news" else b"SHOW"):
        sys.exit(0)

    QLocalServer.removeServer(IPC_NAME)
    server = QLocalServer()
    if not server.listen(IPC_NAME):
        server = None

    win = MainWindow(ipc_server=server)
    app.setWindowIcon(win._app_icon)
    if args.page == "news":
        win.switchTo(win.news_view)
    if not args.minimized:
        win.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
