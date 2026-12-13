"""提醒時間、Windows 通知、Email (SMTP) 與外觀設定頁面"""
from __future__ import annotations

import sys
import webbrowser
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, QUrl, Qt, Signal
from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ComboBox,
    FluentIcon as FIF,
    HeaderCardWidget,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    MessageBoxBase,
    PasswordLineEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    SpinBox,
    SubtitleLabel,
    SwitchButton,
    Theme,
    TitleLabel,
    setTheme,
)

import hoyolab_client
import notifier
import skport_client
import tracker
import updater
from version import __version__


class _NoWheelSpinBox(SpinBox):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        event.ignore()


class _EmailTestWorker(QThread):
    finished_test = Signal(bool, str)

    def __init__(self, cfg: dict[str, Any], notify_cfg: dict[str, Any]):
        super().__init__()
        self.cfg = cfg
        self.notify_cfg = notify_cfg

    def run(self) -> None:
        report = notifier.evaluate_unfinished(self.cfg, self.notify_cfg)
        ok, msg = notifier.send_email_notification(
            self.notify_cfg,
            f"[測試] {report['title']}",
            report["plain_body"],
            report["html_body"],
        )
        self.finished_test.emit(ok, msg)


class _HoYoLabTestWorker(QThread):
    finished_fetch = Signal(bool, str, dict)

    def __init__(self, hoyolab_cfg: dict[str, Any]):
        super().__init__()
        self.hoyolab_cfg = hoyolab_cfg

    def run(self) -> None:
        ok, msg, cache = hoyolab_client.fetch_all(self.hoyolab_cfg)
        self.finished_fetch.emit(ok, msg, cache)


class _HoYoLabLoginDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self.setWindowTitle("登入 HoYoLAB（登入成功後將自動取得 Cookie）")
        self.resize(980, 720)
        self._cookies: dict[str, str] = {}
        self._captured = False

        layout = QVBoxLayout(self)
        tip = BodyLabel("請在下方登入您的 HoYoLAB 帳號；偵測到登入憑證後會自動關閉視窗並帶入 Cookie。", self)
        layout.addWidget(tip)

        self._profile = QWebEngineProfile(self)
        self._page = QWebEnginePage(self._profile, self)
        self._view = QWebEngineView(self)
        self._view.setPage(self._page)
        layout.addWidget(self._view, 1)

        store = self._profile.cookieStore()
        store.cookieAdded.connect(self._on_cookie_added)
        store.loadAllCookies()
        self._view.load(QUrl("https://www.hoyolab.com/home"))

    def _on_cookie_added(self, cookie) -> None:
        domain = bytes(cookie.domain().encode("utf-8")).decode("utf-8", errors="ignore").lower()
        if "hoyolab.com" not in domain:
            return
        name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
        val = bytes(cookie.value()).decode("utf-8", errors="ignore").strip()
        if not name or not val:
            return
        self._cookies[name] = val
        has_v2 = bool(self._cookies.get("ltoken_v2") and self._cookies.get("ltuid_v2"))
        has_v1 = bool(self._cookies.get("ltoken") and self._cookies.get("ltuid"))
        if (has_v2 or has_v1) and not self._captured:
            self._captured = True
            self.accept()

    def cookie_string(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())


class _SkportTestWorker(QThread):
    finished_fetch = Signal(bool, str, dict)

    def __init__(self, skport_cfg: dict[str, Any]):
        super().__init__()
        self.skport_cfg = skport_cfg

    def run(self) -> None:
        ok, msg, cache = skport_client.fetch_all(self.skport_cfg)
        self.finished_fetch.emit(ok, msg, cache)


class _SkportLoginDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self.setWindowTitle("登入 SKPORT（登入成功後將自動取得憑證）")
        self.resize(980, 720)
        self._cookies: dict[str, str] = {}
        self._captured = False

        layout = QVBoxLayout(self)
        tip = BodyLabel("請在下方登入您的 SKPORT / Gryphline 帳號；偵測到憑證後會自動關閉視窗並帶入設定。", self)
        layout.addWidget(tip)

        self._profile = QWebEngineProfile(self)
        self._page = QWebEnginePage(self._profile, self)
        self._view = QWebEngineView(self)
        self._view.setPage(self._page)
        layout.addWidget(self._view, 1)

        store = self._profile.cookieStore()
        store.cookieAdded.connect(self._on_cookie_added)
        store.loadAllCookies()
        self._view.load(QUrl("https://www.skport.com/"))

    def _on_cookie_added(self, cookie) -> None:
        domain = bytes(cookie.domain().encode("utf-8")).decode("utf-8", errors="ignore").lower()
        if "skport.com" not in domain and "gryphline.com" not in domain:
            return
        name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
        val = bytes(cookie.value()).decode("utf-8", errors="ignore").strip()
        if not name or not val:
            return
        self._cookies[name] = val
        has_token = bool(self._cookies.get("ACCOUNT_TOKEN") or self._cookies.get("SK_OAUTH_CRED_KEY") or self._cookies.get("cred"))
        if has_token and not self._captured:
            self._captured = True
            self.accept()

    def credential_string(self) -> str:
        if self._cookies.get("ACCOUNT_TOKEN"):
            return self._cookies["ACCOUNT_TOKEN"]
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())


class _UpdateProgressDialog(MessageBoxBase):
    def __init__(self, target_ver: str, is_patch: bool, parent: QWidget | None = None):
        super().__init__(parent)
        kind = "增量更新包" if is_patch else "完整更新包"
        self.titleLabel = SubtitleLabel(f"正在更新至 v{target_ver}（{kind}）", self)
        self.stageLabel = BodyLabel("正在準備下載更新…", self)
        self.progressBar = ProgressBar(self)
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)
        self.detailLabel = CaptionLabel("請勿關閉程式，更新完成後將自動重啟。", self)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.stageLabel)
        self.viewLayout.addWidget(self.progressBar)
        self.viewLayout.addWidget(self.detailLabel)

        self.buttonGroup.hide()
        self.widget.setMinimumWidth(420)

    def set_progress(self, pct: int, stage_text: str, detail_text: str = "") -> None:
        self.progressBar.setValue(max(0, min(100, int(pct))))
        self.stageLabel.setText(stage_text)
        if detail_text:
            self.detailLabel.setText(detail_text)


class _UpdateCheckWorker(QThread):
    finished_check = Signal(dict)

    def __init__(self, repo: str | None = None):
        super().__init__()
        self.repo = repo

    def run(self) -> None:
        self.finished_check.emit(updater.check_for_updates(self.repo))


class _UpdateApplyWorker(QThread):
    progress_changed = Signal(int, int)
    stage_changed = Signal(str, int, int)
    finished_apply = Signal(bool, str, str)

    def __init__(self, download_url: str):
        super().__init__()
        self.download_url = download_url

    def run(self) -> None:
        if getattr(sys, "frozen", False):
            if not self.download_url:
                self.finished_apply.emit(False, "此 Release 沒有可下載的 ZIP 壓縮檔。", "")
                return
            try:
                bat = updater.download_and_prepare_zip_update(
                    self.download_url,
                    on_progress=lambda d, t: self.progress_changed.emit(d, t),
                    on_stage=lambda s, c, t: self.stage_changed.emit(s, c, t),
                )
                self.finished_apply.emit(True, "已下載更新檔，準備重新啟動套用更新。", str(bat))
            except Exception as exc:
                self.finished_apply.emit(False, f"下載更新失敗：{exc}", "")
        else:
            self.stage_changed.emit("git", 50, 100)
            ok, msg = updater.apply_git_update()
            self.finished_apply.emit(ok, msg, "")


class SettingsInterface(ScrollArea):
    settings_saved = Signal()
    hoyolab_updated = Signal()
    skport_updated = Signal()
    update_restart_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("settingsInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self._email_worker: _EmailTestWorker | None = None
        self._hoyolab_worker: _HoYoLabTestWorker | None = None
        self._skport_worker: _SkportTestWorker | None = None
        self.container = QWidget(self)
        self.setWidget(self.container)
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        layout.addWidget(TitleLabel("通知與系統設定", self.container))
        layout.addWidget(
            CaptionLabel(
                "本工具不會定時自動啟動遊戲，僅會在每日指定時間（預設 23:00）檢查尚未完成的日程並通知您。",
                self.container,
            )
        )

        # ------------------------------------------------- Card 1: 提醒時間與規則
        rule_card = HeaderCardWidget("提醒時間與規則", self.container)
        rule_form = QFormLayout()
        rule_form.setSpacing(12)

        self.enabled_sw = SwitchButton(rule_card)
        rule_form.addRow("啟用每日未完成提醒：", self.enabled_sw)

        time_row = QHBoxLayout()
        self.hour_spin = _NoWheelSpinBox(rule_card)
        self.hour_spin.setRange(0, 23)
        self.min_spin = _NoWheelSpinBox(rule_card)
        self.min_spin.setRange(0, 59)
        time_row.addWidget(self.hour_spin)
        time_row.addWidget(BodyLabel("時", rule_card))
        time_row.addWidget(self.min_spin)
        time_row.addWidget(BodyLabel("分", rule_card))
        time_row.addStretch(1)
        rule_form.addRow("每日提醒時間：", time_row)

        self.reset_hour_spin = _NoWheelSpinBox(rule_card)
        self.reset_hour_spin.setRange(0, 23)
        rule_form.addRow("遊戲換日時間（時）：", self.reset_hour_spin)

        self.weekly_mode_combo = ComboBox(rule_card)
        self._weekly_modes = [
            ("daily", "每天一併列出未完成每週任務"),
            ("weekend", "僅週五～週日提醒未完成每週任務"),
            ("sunday", "僅週日提醒未完成每週任務"),
            ("off", "不提醒每週任務（僅提醒每日）"),
        ]
        for _, label in self._weekly_modes:
            self.weekly_mode_combo.addItem(label)
        rule_form.addRow("每週任務提醒策略：", self.weekly_mode_combo)

        self.all_done_sw = SwitchButton(rule_card)
        rule_form.addRow("全部完成時仍發送通知：", self.all_done_sw)

        rule_card.viewLayout.addLayout(rule_form)
        layout.addWidget(rule_card)

        # ------------------------------------------------- Card 2: Windows 通知與常駐
        win_card = HeaderCardWidget("Windows 通知與常駐設定", self.container)
        win_form = QFormLayout()
        win_form.setSpacing(12)

        toast_row = QHBoxLayout()
        self.toast_sw = SwitchButton(win_card)
        self.test_toast_btn = PushButton(FIF.RINGER, "測試 Windows 通知", win_card)
        self.test_toast_btn.clicked.connect(self._on_test_toast)
        toast_row.addWidget(self.toast_sw)
        toast_row.addSpacing(12)
        toast_row.addWidget(self.test_toast_btn)
        toast_row.addStretch(1)
        win_form.addRow("啟用 Windows 桌面通知：", toast_row)

        self.close_action_combo = ComboBox(win_card)
        self._close_actions = [
            ("ask", "每次詢問（最小化或關閉）"),
            ("tray", "直接縮小至系統匣"),
            ("exit", "直接關閉程式"),
        ]
        for _, label in self._close_actions:
            self.close_action_combo.addItem(label)
        win_form.addRow("關閉視窗時的動作：", self.close_action_combo)

        sched_col = QVBoxLayout()
        sched_row = QHBoxLayout()
        self.sched_status_lbl = BodyLabel("狀態檢查中…", win_card)
        self.sched_toggle_btn = PushButton("啟用 Windows 23:00 提醒排程", win_card)
        self.sched_toggle_btn.clicked.connect(self._on_toggle_reminder_task)
        sched_row.addWidget(self.sched_status_lbl)
        sched_row.addSpacing(12)
        sched_row.addWidget(self.sched_toggle_btn)
        sched_row.addStretch(1)
        sched_col.addLayout(sched_row)
        sched_col.addWidget(
            CaptionLabel(
                "可選：即使沒開本程式視窗，僅在電腦開機時於指定時間檢查未完成清單並發通知，不會自動開啟任何遊戲。",
                win_card,
            )
        )
        win_form.addRow("Windows 輕量提醒排程：", sched_col)

        win_card.viewLayout.addLayout(win_form)
        layout.addWidget(win_card)

        # ------------------------------------------------- Card 3: Email 設定
        email_card = HeaderCardWidget("Email 郵件通知設定 (SMTP)", self.container)
        email_form = QFormLayout()
        email_form.setSpacing(12)

        self.email_sw = SwitchButton(email_card)
        email_form.addRow("啟用 Email 通知：", self.email_sw)

        self.smtp_host_edit = LineEdit(email_card)
        self.smtp_host_edit.setPlaceholderText("smtp.gmail.com")
        email_form.addRow("SMTP 伺服器：", self.smtp_host_edit)

        port_row = QHBoxLayout()
        self.smtp_port_spin = _NoWheelSpinBox(email_card)
        self.smtp_port_spin.setRange(1, 65535)
        self.smtp_sec_combo = ComboBox(email_card)
        self._sec_modes = [("starttls", "STARTTLS (587)"), ("ssl", "SSL/TLS (465)")]
        for _, label in self._sec_modes:
            self.smtp_sec_combo.addItem(label)
        port_row.addWidget(self.smtp_port_spin)
        port_row.addWidget(self.smtp_sec_combo)
        port_row.addStretch(1)
        email_form.addRow("連接埠與加密：", port_row)

        self.smtp_user_edit = LineEdit(email_card)
        self.smtp_user_edit.setPlaceholderText("your_name@gmail.com")
        email_form.addRow("寄件者信箱：", self.smtp_user_edit)

        pwd_col = QVBoxLayout()
        self.smtp_pwd_edit = PasswordLineEdit(email_card)
        self.smtp_pwd_edit.setPlaceholderText("輸入 16 碼應用程式密碼")
        pwd_col.addWidget(self.smtp_pwd_edit)
        pwd_col.addWidget(
            CaptionLabel(
                "Gmail 請至「Google 帳戶 → 安全性 → 兩步驟驗證 → 應用程式密碼」產生 16 碼專用密碼。",
                email_card,
            )
        )
        email_form.addRow("應用程式密碼：", pwd_col)

        self.recipient_edit = LineEdit(email_card)
        self.recipient_edit.setPlaceholderText("可填多個收件者，以逗號分隔")
        email_form.addRow("收件者信箱：", self.recipient_edit)

        email_card.viewLayout.addLayout(email_form)
        layout.addWidget(email_card)

        # ------------------------------------------------- Card 3.5: HoYoLAB 帳號連線
        hoyo_card = HeaderCardWidget("HoYoLAB 帳號連線（絕區零 / 星穹鐵道即時資訊）", self.container)
        hoyo_form = QFormLayout()
        hoyo_form.setSpacing(12)

        self.hoyo_enabled_sw = SwitchButton(hoyo_card)
        hoyo_form.addRow("啟用 HoYoLAB 即時資訊：", self.hoyo_enabled_sw)

        interval_row = QHBoxLayout()
        self.hoyo_interval_spin = _NoWheelSpinBox(hoyo_card)
        self.hoyo_interval_spin.setRange(5, 180)
        interval_row.addWidget(self.hoyo_interval_spin)
        interval_row.addWidget(BodyLabel("分鐘（預設 30 分鐘自動更新）", hoyo_card))
        interval_row.addStretch(1)
        hoyo_form.addRow("自動更新間隔：", interval_row)

        cookie_col = QVBoxLayout()
        cookie_col.setSpacing(6)
        self.hoyo_cookie_edit = PasswordLineEdit(hoyo_card)
        self.hoyo_cookie_edit.setPlaceholderText("貼上 HoYoLAB Cookie（ltuid_v2=...; ltoken_v2=...），或點下方登入自動取得")
        cookie_col.addWidget(self.hoyo_cookie_edit)

        hoyo_btn_row = QHBoxLayout()
        hoyo_btn_row.setSpacing(8)
        self.hoyo_webview_btn = PrimaryPushButton(FIF.GLOBE, "內建視窗登入自動取得", hoyo_card)
        self.hoyo_webview_btn.clicked.connect(self._on_hoyolab_webview_login)
        self.hoyo_browser_btn = PushButton(FIF.LINK, "開啟預設瀏覽器登入", hoyo_card)
        self.hoyo_browser_btn.clicked.connect(self._on_open_hoyolab_browser)
        self.hoyo_test_btn = PushButton(FIF.SYNC, "測試連線並立即更新", hoyo_card)
        self.hoyo_test_btn.clicked.connect(self._on_test_hoyolab)
        hoyo_btn_row.addWidget(self.hoyo_webview_btn)
        hoyo_btn_row.addWidget(self.hoyo_browser_btn)
        hoyo_btn_row.addWidget(self.hoyo_test_btn)
        hoyo_btn_row.addStretch(1)
        cookie_col.addLayout(hoyo_btn_row)

        self.hoyo_status_lbl = CaptionLabel("尚未連線 HoYoLAB", hoyo_card)
        cookie_col.addWidget(self.hoyo_status_lbl)
        hoyo_form.addRow("HoYoLAB Cookie：", cookie_col)

        hoyo_card.viewLayout.addLayout(hoyo_form)
        layout.addWidget(hoyo_card)

        # ------------------------------------------------- Card 3.6: SKPORT 帳號連線
        skp_card = HeaderCardWidget("SKPORT 帳號連線（明日方舟：終末地即時資訊）", self.container)
        skp_form = QFormLayout()
        skp_form.setSpacing(12)

        self.skp_enabled_sw = SwitchButton(skp_card)
        skp_form.addRow("啟用 SKPORT 即時資訊：", self.skp_enabled_sw)

        skp_int_row = QHBoxLayout()
        self.skp_interval_spin = _NoWheelSpinBox(skp_card)
        self.skp_interval_spin.setRange(5, 180)
        skp_int_row.addWidget(self.skp_interval_spin)
        skp_int_row.addWidget(BodyLabel("分鐘（預設 30 分鐘自動更新）", skp_card))
        skp_int_row.addStretch(1)
        skp_form.addRow("自動更新間隔：", skp_int_row)

        skp_col = QVBoxLayout()
        skp_col.setSpacing(6)
        self.skp_token_edit = PasswordLineEdit(skp_card)
        self.skp_token_edit.setPlaceholderText("貼上 ACCOUNT_TOKEN 或完整 Cookie，或點下方登入自動取得")
        skp_col.addWidget(self.skp_token_edit)

        skp_btn_row = QHBoxLayout()
        skp_btn_row.setSpacing(8)
        self.skp_webview_btn = PrimaryPushButton(FIF.GLOBE, "內建視窗登入自動取得", skp_card)
        self.skp_webview_btn.clicked.connect(self._on_skport_webview_login)
        self.skp_browser_btn = PushButton(FIF.LINK, "開啟預設瀏覽器登入", skp_card)
        self.skp_browser_btn.clicked.connect(self._on_open_skport_browser)
        self.skp_test_btn = PushButton(FIF.SYNC, "測試連線並立即更新", skp_card)
        self.skp_test_btn.clicked.connect(self._on_test_skport)
        skp_btn_row.addWidget(self.skp_webview_btn)
        skp_btn_row.addWidget(self.skp_browser_btn)
        skp_btn_row.addWidget(self.skp_test_btn)
        skp_btn_row.addStretch(1)
        skp_col.addLayout(skp_btn_row)

        self.skp_status_lbl = CaptionLabel("尚未連線 SKPORT", skp_card)
        skp_col.addWidget(self.skp_status_lbl)
        skp_form.addRow("SKPORT 憑證：", skp_col)

        skp_card.viewLayout.addLayout(skp_form)
        layout.addWidget(skp_card)

        # ------------------------------------------------- Card 4: 外觀設定
        theme_card = HeaderCardWidget("外觀設定", self.container)
        theme_form = QFormLayout()
        self.theme_combo = ComboBox(theme_card)
        self._themes = [("auto", "跟隨系統"), ("light", "淺色"), ("dark", "深色")]
        for _, label in self._themes:
            self.theme_combo.addItem(label)
        theme_form.addRow("主題模式：", self.theme_combo)
        theme_card.viewLayout.addLayout(theme_form)
        layout.addWidget(theme_card)

        # ------------------------------------------------- Card 5: 軟體更新（GitHub Releases）
        update_card = HeaderCardWidget("軟體更新（GitHub Releases）", self.container)
        update_form = QFormLayout()
        update_form.setSpacing(10)

        mode_label = "免安裝版" if getattr(sys, "frozen", False) else "原始碼模式"
        self.update_cur_lbl = BodyLabel(f"v{__version__}（{mode_label}）", update_card)
        update_form.addRow("目前版本：", self.update_cur_lbl)

        self.update_repo_edit = LineEdit(update_card)
        self.update_repo_edit.setPlaceholderText("例如：owner/repo 或完整 GitHub 網址")
        update_form.addRow("GitHub 倉庫：", self.update_repo_edit)

        self.update_check_startup_sw = SwitchButton(update_card)
        update_form.addRow("啟動時自動檢查更新：", self.update_check_startup_sw)

        self.update_auto_sw = SwitchButton(update_card)
        update_form.addRow("發現新版本時自動下載並更新：", self.update_auto_sw)

        u_ctrl_col = QVBoxLayout()
        u_ctrl_col.setSpacing(6)
        u_btn_row = QHBoxLayout()
        u_btn_row.setSpacing(8)
        self.update_check_btn = PrimaryPushButton(FIF.SYNC, "立即檢查更新", update_card)
        self.update_check_btn.clicked.connect(self._on_check_update)
        self.update_apply_btn = PushButton(FIF.DOWNLOAD, "下載並更新", update_card)
        self.update_apply_btn.setEnabled(False)
        self.update_apply_btn.clicked.connect(lambda: self.start_update(auto=False))
        self.update_open_btn = PushButton(FIF.LINK, "開啟 Release 頁面", update_card)
        self.update_open_btn.setEnabled(False)
        self.update_open_btn.clicked.connect(self._on_open_release_page)
        u_btn_row.addWidget(self.update_check_btn)
        u_btn_row.addWidget(self.update_apply_btn)
        u_btn_row.addWidget(self.update_open_btn)
        u_btn_row.addStretch(1)
        u_ctrl_col.addLayout(u_btn_row)

        self.update_progress = ProgressBar(update_card)
        self.update_progress.setRange(0, 100)
        self.update_progress.setVisible(False)
        u_ctrl_col.addWidget(self.update_progress)

        self.update_status_lbl = CaptionLabel("尚未檢查更新", update_card)
        u_ctrl_col.addWidget(self.update_status_lbl)
        update_form.addRow("更新狀態：", u_ctrl_col)

        update_card.viewLayout.addLayout(update_form)
        layout.addWidget(update_card)

        self._update_check_worker: _UpdateCheckWorker | None = None
        self._update_apply_worker: _UpdateApplyWorker | None = None
        self._update_dlg: _UpdateProgressDialog | None = None
        self._latest_update_info: dict[str, Any] = {}

        # 底部儲存列
        action_row = QHBoxLayout()
        self.save_btn = PrimaryPushButton(FIF.SAVE, "儲存所有設定", self.container)
        self.save_btn.clicked.connect(self._on_save)
        self.test_email_btn = PushButton(FIF.SEND, "發送測試 Email", self.container)
        self.test_email_btn.clicked.connect(self._on_test_email)
        action_row.addWidget(self.save_btn)
        action_row.addWidget(self.test_email_btn)
        action_row.addStretch(1)
        layout.addLayout(action_row)
        layout.addStretch(1)

    def load_values(
        self,
        cfg: dict[str, Any],
        notify_cfg: dict[str, Any],
        hoyolab_cfg: dict[str, Any] | None = None,
        hoyolab_cache: dict[str, Any] | None = None,
        skport_cfg: dict[str, Any] | None = None,
        skport_cache: dict[str, Any] | None = None,
    ) -> None:
        self.enabled_sw.setChecked(bool(notify_cfg.get("enabled", True)))
        try:
            hh, mm = str(notify_cfg.get("notify_time", "23:00")).split(":")
            self.hour_spin.setValue(int(hh))
            self.min_spin.setValue(int(mm))
        except Exception:
            self.hour_spin.setValue(23)
            self.min_spin.setValue(0)

        self.reset_hour_spin.setValue(int(cfg.get("settings", {}).get("reset_hour", 4)))

        w_mode = notify_cfg.get("weekly_alert_mode", "daily")
        for idx, (k, _) in enumerate(self._weekly_modes):
            if k == w_mode:
                self.weekly_mode_combo.setCurrentIndex(idx)
                break

        self.all_done_sw.setChecked(bool(notify_cfg.get("notify_when_all_done", False)))
        self.toast_sw.setChecked(bool(notify_cfg.get("windows_toast", True)))
        c_action = str(notify_cfg.get("close_action", "ask"))
        for idx, (k, _) in enumerate(self._close_actions):
            if k == c_action:
                self.close_action_combo.setCurrentIndex(idx)
                break

        self.email_sw.setChecked(bool(notify_cfg.get("email_enabled", False)))
        self.smtp_host_edit.setText(str(notify_cfg.get("smtp_host", "smtp.gmail.com")))
        self.smtp_port_spin.setValue(int(notify_cfg.get("smtp_port", 587)))
        sec = str(notify_cfg.get("smtp_security", "starttls"))
        for idx, (k, _) in enumerate(self._sec_modes):
            if k == sec:
                self.smtp_sec_combo.setCurrentIndex(idx)
                break
        self.smtp_user_edit.setText(str(notify_cfg.get("smtp_user", "")))
        self.smtp_pwd_edit.setText(str(notify_cfg.get("smtp_password", "")))
        self.recipient_edit.setText(str(notify_cfg.get("recipient_email", "")))

        th = str(notify_cfg.get("theme", "auto"))
        for idx, (k, _) in enumerate(self._themes):
            if k == th:
                self.theme_combo.setCurrentIndex(idx)
                break

        self._refresh_sched_status()

        h_cfg = hoyolab_cfg if hoyolab_cfg is not None else hoyolab_client.load_hoyolab_config()
        h_cache = hoyolab_cache if hoyolab_cache is not None else hoyolab_client.load_hoyolab_cache()
        self.hoyo_enabled_sw.setChecked(bool(h_cfg.get("enabled", True)))
        self.hoyo_interval_spin.setValue(int(h_cfg.get("refresh_interval_minutes", 30)))
        self.hoyo_cookie_edit.setText(str(h_cfg.get("cookie", "")))
        self._update_hoyolab_status_label(h_cfg, h_cache)

        s_cfg = skport_cfg if skport_cfg is not None else skport_client.load_skport_config()
        s_cache = skport_cache if skport_cache is not None else skport_client.load_skport_cache()
        self.skp_enabled_sw.setChecked(bool(s_cfg.get("enabled", True)))
        self.skp_interval_spin.setValue(int(s_cfg.get("refresh_interval_minutes", 30)))
        self.skp_token_edit.setText(str(s_cfg.get("account_token", "") or s_cfg.get("cred", "")))
        self._update_skport_status_label(s_cfg, s_cache)

        u_cfg = updater.load_update_config()
        self.update_repo_edit.setText(str(u_cfg.get("repo", "")))
        self.update_check_startup_sw.setChecked(bool(u_cfg.get("check_on_startup", True)))
        self.update_auto_sw.setChecked(bool(u_cfg.get("auto_update", False)))

    def _update_hoyolab_status_label(self, h_cfg: dict[str, Any], h_cache: dict[str, Any]) -> None:
        if not str(h_cfg.get("cookie", "")).strip():
            self.hoyo_status_lbl.setText("尚未設定 Cookie。建議點「內建視窗登入自動取得」或於瀏覽器登入後貼上。")
            return
        acc = (h_cache or {}).get("accounts") or {}
        parts = []
        if "zzz" in acc:
            parts.append(f"ZZZ UID {acc['zzz']['uid']}")
        if "hsr" in acc:
            parts.append(f"HSR UID {acc['hsr']['uid']}")
        updated = str((h_cache or {}).get("updated_at") or "")
        if (h_cache or {}).get("ok") and parts:
            self.hoyo_status_lbl.setText(f"已連線：{' / '.join(parts)}（更新：{updated}）")
        elif (h_cache or {}).get("error"):
            self.hoyo_status_lbl.setText(f"上次錯誤：{h_cache['error']}")
        else:
            self.hoyo_status_lbl.setText("已填入 Cookie，請點「測試連線並立即更新」")

    def _collect_hoyolab_cfg(self) -> dict[str, Any]:
        old = hoyolab_client.load_hoyolab_config()
        old["enabled"] = self.hoyo_enabled_sw.isChecked()
        old["refresh_interval_minutes"] = int(self.hoyo_interval_spin.value())
        old["cookie"] = self.hoyo_cookie_edit.text().strip()
        old["auto_refresh"] = True
        return old

    def _update_skport_status_label(self, s_cfg: dict[str, Any], s_cache: dict[str, Any]) -> None:
        if not str(s_cfg.get("account_token", "") or s_cfg.get("cred", "")).strip():
            self.skp_status_lbl.setText("尚未設定憑證。建議點「內建視窗登入自動取得」或貼上 ACCOUNT_TOKEN。")
            return
        role = (s_cache or {}).get("role") or {}
        updated = str((s_cache or {}).get("updated_at") or "")
        if (s_cache or {}).get("ok") and role:
            nick = role.get("nickname") or role.get("role_id") or ""
            self.skp_status_lbl.setText(f"已連線：{nick}（更新：{updated}）")
        elif (s_cache or {}).get("error"):
            self.skp_status_lbl.setText(f"上次錯誤：{s_cache['error']}")
        else:
            self.skp_status_lbl.setText("已填入憑證，請點「測試連線並立即更新」")

    def _collect_skport_cfg(self) -> dict[str, Any]:
        old = skport_client.load_skport_config()
        old["enabled"] = self.skp_enabled_sw.isChecked()
        old["refresh_interval_minutes"] = int(self.skp_interval_spin.value())
        raw = self.skp_token_edit.text().strip()
        tok, cr = skport_client.parse_skport_credential(raw)
        if tok:
            old["account_token"] = tok
        elif raw and "=" not in raw and ";" not in raw:
            old["account_token"] = raw
        elif not raw:
            old["account_token"] = ""
            old["cred"] = ""
        if cr:
            old["cred"] = cr
        old["auto_refresh"] = True
        return old

    def _collect_notify_cfg(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled_sw.isChecked(),
            "notify_time": f"{self.hour_spin.value():02d}:{self.min_spin.value():02d}",
            "windows_toast": self.toast_sw.isChecked(),
            "email_enabled": self.email_sw.isChecked(),
            "smtp_host": self.smtp_host_edit.text().strip() or "smtp.gmail.com",
            "smtp_port": int(self.smtp_port_spin.value()),
            "smtp_security": self._sec_modes[self.smtp_sec_combo.currentIndex()][0],
            "smtp_user": self.smtp_user_edit.text().strip(),
            "smtp_password": self.smtp_pwd_edit.text().strip(),
            "recipient_email": self.recipient_edit.text().strip(),
            "weekly_alert_mode": self._weekly_modes[self.weekly_mode_combo.currentIndex()][0],
            "notify_when_all_done": self.all_done_sw.isChecked(),
            "close_action": self._close_actions[self.close_action_combo.currentIndex()][0],
            "close_to_tray": self._close_actions[self.close_action_combo.currentIndex()][0] == "tray",
            "theme": self._themes[self.theme_combo.currentIndex()][0],
        }

    def _apply_theme(self, theme_key: str) -> None:
        mapping = {"auto": Theme.AUTO, "light": Theme.LIGHT, "dark": Theme.DARK}
        setTheme(mapping.get(theme_key, Theme.AUTO))

    def _on_save(self) -> None:
        notify_cfg = self._collect_notify_cfg()
        notifier.save_notify_config(notify_cfg)

        h_cfg = self._collect_hoyolab_cfg()
        hoyolab_client.save_hoyolab_config(h_cfg)

        s_cfg = self._collect_skport_cfg()
        skport_client.save_skport_config(s_cfg)

        u_cfg = self._collect_update_cfg()
        updater.save_update_config(u_cfg)

        cfg = tracker.load_yaml_config()
        cfg.setdefault("settings", {})["reset_hour"] = int(self.reset_hour_spin.value())
        tracker.save_yaml_config(cfg)

        self._apply_theme(notify_cfg["theme"])
        if notifier.is_reminder_task_registered():
            notifier.register_reminder_task(notify_cfg["notify_time"])
            self._refresh_sched_status()

        self.settings_saved.emit()
        InfoBar.success(
            title="已儲存",
            content="通知與系統設定已更新",
            position=InfoBarPosition.TOP_RIGHT,
            duration=2500,
            parent=self.window(),
        )

    def _on_test_toast(self) -> None:
        cfg = tracker.load_yaml_config()
        notify_cfg = self._collect_notify_cfg()
        report = notifier.evaluate_unfinished(cfg, notify_cfg)
        ok, msg = notifier.send_windows_toast(report["title"], report["toast_body"])
        bar = InfoBar.success if ok else InfoBar.error
        bar("Windows 通知測試", msg, position=InfoBarPosition.TOP_RIGHT, duration=3500, parent=self.window())

    def _on_test_email(self) -> None:
        if self._email_worker and self._email_worker.isRunning():
            return
        cfg = tracker.load_yaml_config()
        notify_cfg = self._collect_notify_cfg()
        self.test_email_btn.setEnabled(False)
        self.test_email_btn.setText("發送中…")
        self._email_worker = _EmailTestWorker(cfg, notify_cfg)
        self._email_worker.finished_test.connect(self._on_email_test_done)
        self._email_worker.start()

    def _on_email_test_done(self, ok: bool, msg: str) -> None:
        self.test_email_btn.setEnabled(True)
        self.test_email_btn.setText("發送測試 Email")
        bar = InfoBar.success if ok else InfoBar.error
        bar("Email 測試", msg, position=InfoBarPosition.TOP_RIGHT, duration=4500, parent=self.window())

    def _refresh_sched_status(self) -> None:
        reg = notifier.is_reminder_task_registered()
        if reg:
            self.sched_status_lbl.setText("已啟用（DailyGameReminder）")
            self.sched_toggle_btn.setText("停用 Windows 提醒排程")
        else:
            self.sched_status_lbl.setText("未啟用")
            self.sched_toggle_btn.setText("啟用 Windows 提醒排程")

    def _on_toggle_reminder_task(self) -> None:
        if notifier.is_reminder_task_registered():
            ok, msg = notifier.unregister_reminder_task()
        else:
            hhmm = f"{self.hour_spin.value():02d}:{self.min_spin.value():02d}"
            ok, msg = notifier.register_reminder_task(hhmm)
        self._refresh_sched_status()
        bar = InfoBar.success if ok else InfoBar.error
        bar("Windows 提醒排程", msg, position=InfoBarPosition.TOP_RIGHT, duration=3500, parent=self.window())

    def _on_open_hoyolab_browser(self) -> None:
        webbrowser.open("https://www.hoyolab.com/home")
        InfoBar.info(
            "已開啟預設瀏覽器",
            "登入 HoYoLAB 後可按 F12 → Application → Cookies 複製 Cookie 貼回；或改用「內建視窗登入自動取得」免手動複製。",
            position=InfoBarPosition.TOP_RIGHT,
            duration=6000,
            parent=self.window(),
        )

    def _on_hoyolab_webview_login(self) -> None:
        try:
            dlg = _HoYoLabLoginDialog(self.window())
        except Exception as exc:
            InfoBar.error(
                "無法開啟內建登入視窗",
                str(exc),
                position=InfoBarPosition.TOP_RIGHT,
                duration=4000,
                parent=self.window(),
            )
            return
        if dlg.exec():
            cookie_str = dlg.cookie_string()
            if cookie_str:
                self.hoyo_cookie_edit.setText(cookie_str)
                h_cfg = self._collect_hoyolab_cfg()
                hoyolab_client.save_hoyolab_config(h_cfg)
                self._on_test_hoyolab()

    def _on_test_hoyolab(self) -> None:
        if self._hoyolab_worker and self._hoyolab_worker.isRunning():
            return
        h_cfg = self._collect_hoyolab_cfg()
        hoyolab_client.save_hoyolab_config(h_cfg)
        self.hoyo_test_btn.setEnabled(False)
        self.hoyo_test_btn.setText("更新中…")
        self._hoyolab_worker = _HoYoLabTestWorker(h_cfg)
        self._hoyolab_worker.finished_fetch.connect(self._on_hoyolab_test_done)
        self._hoyolab_worker.start()

    def _on_hoyolab_test_done(self, ok: bool, msg: str, cache: dict[str, Any]) -> None:
        self.hoyo_test_btn.setEnabled(True)
        self.hoyo_test_btn.setText("測試連線並立即更新")
        h_cfg = hoyolab_client.load_hoyolab_config()
        self._update_hoyolab_status_label(h_cfg, cache)
        bar = InfoBar.success if ok else InfoBar.error
        bar("HoYoLAB 連線", msg, position=InfoBarPosition.TOP_RIGHT, duration=4000, parent=self.window())
        self.hoyolab_updated.emit()

    def _on_open_skport_browser(self) -> None:
        webbrowser.open("https://www.skport.com/")
        InfoBar.info(
            "已開啟預設瀏覽器",
            "登入 SKPORT 後可按 F12 → Application → Cookies 複製 ACCOUNT_TOKEN 貼回；或改用「內建視窗登入自動取得」。",
            position=InfoBarPosition.TOP_RIGHT,
            duration=6000,
            parent=self.window(),
        )

    def _on_skport_webview_login(self) -> None:
        try:
            dlg = _SkportLoginDialog(self.window())
        except Exception as exc:
            InfoBar.error(
                "無法開啟內建登入視窗",
                str(exc),
                position=InfoBarPosition.TOP_RIGHT,
                duration=4000,
                parent=self.window(),
            )
            return
        if dlg.exec():
            cred_str = dlg.credential_string()
            if cred_str:
                self.skp_token_edit.setText(cred_str)
                s_cfg = self._collect_skport_cfg()
                skport_client.save_skport_config(s_cfg)
                self._on_test_skport()

    def _on_test_skport(self) -> None:
        if self._skport_worker and self._skport_worker.isRunning():
            return
        s_cfg = self._collect_skport_cfg()
        skport_client.save_skport_config(s_cfg)
        self.skp_test_btn.setEnabled(False)
        self.skp_test_btn.setText("更新中…")
        self._skport_worker = _SkportTestWorker(s_cfg)
        self._skport_worker.finished_fetch.connect(self._on_skport_test_done)
        self._skport_worker.start()

    def _on_skport_test_done(self, ok: bool, msg: str, cache: dict[str, Any]) -> None:
        self.skp_test_btn.setEnabled(True)
        self.skp_test_btn.setText("測試連線並立即更新")
        s_cfg = skport_client.load_skport_config()
        self._update_skport_status_label(s_cfg, cache)
        bar = InfoBar.success if ok else InfoBar.error
        bar("SKPORT 連線", msg, position=InfoBarPosition.TOP_RIGHT, duration=4000, parent=self.window())
        self.skport_updated.emit()

    def _collect_update_cfg(self) -> dict[str, Any]:
        return {
            "repo": self.update_repo_edit.text().strip(),
            "check_on_startup": self.update_check_startup_sw.isChecked(),
            "auto_update": self.update_auto_sw.isChecked(),
        }

    def _on_check_update(self) -> None:
        if self._update_check_worker and self._update_check_worker.isRunning():
            return
        u_cfg = self._collect_update_cfg()
        updater.save_update_config(u_cfg)
        self.update_check_btn.setEnabled(False)
        self.update_check_btn.setText("檢查中…")
        self.update_status_lbl.setText("正在查詢 GitHub Releases…")
        self._update_check_worker = _UpdateCheckWorker(u_cfg.get("repo", ""))
        self._update_check_worker.finished_check.connect(lambda res: self.apply_check_result(res, silent=False))
        self._update_check_worker.start()

    def apply_check_result(self, res: dict[str, Any], silent: bool = False) -> None:
        self.update_check_btn.setEnabled(True)
        self.update_check_btn.setText("立即檢查更新")
        self._latest_update_info = dict(res or {})

        if not res.get("ok"):
            err = str(res.get("error") or "檢查更新失敗")
            self.update_status_lbl.setText(err)
            self.update_apply_btn.setEnabled(False)
            self.update_open_btn.setEnabled(False)
            if not silent:
                InfoBar.error("檢查更新", err, position=InfoBarPosition.TOP_RIGHT, duration=4000, parent=self.window())
            return

        rel_url = str(res.get("release_url") or "")
        self.update_open_btn.setEnabled(bool(rel_url))
        latest = str(res.get("latest_version") or "")
        if res.get("has_update"):
            can_apply = bool(res.get("download_url")) if res.get("is_frozen") else (updater.ROOT / ".git").exists()
            self.update_apply_btn.setEnabled(can_apply)
            self.update_status_lbl.setText(f"發現新版本 v{latest}（目前 v{res.get('current_version')}）")
            if not silent:
                InfoBar.info(
                    "發現新版本",
                    f"已有新版本 v{latest}，可點「下載並更新」進行更新。",
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=4500,
                    parent=self.window(),
                )
        else:
            self.update_apply_btn.setEnabled(False)
            self.update_status_lbl.setText(f"目前已是最新版本（v{res.get('current_version')}）")
            if not silent:
                InfoBar.success(
                    "檢查更新",
                    f"目前已是最新版本（v{res.get('current_version')}）",
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=3000,
                    parent=self.window(),
                )

    def start_update(self, auto: bool = False) -> None:
        if self._update_apply_worker and self._update_apply_worker.isRunning():
            return
        info = self._latest_update_info or {}
        if not info.get("has_update"):
            return
        self.update_check_btn.setEnabled(False)
        self.update_apply_btn.setEnabled(False)
        self.update_apply_btn.setText("更新中…")

        latest = str(info.get("latest_version") or "?")
        is_patch = bool(info.get("is_patch", False))
        if getattr(sys, "frozen", False):
            self.update_progress.setValue(0)
            self.update_progress.setVisible(True)
            self.update_status_lbl.setText("正在下載更新壓縮檔…")
        else:
            self.update_status_lbl.setText("正在透過 git pull 拉取最新版本…")

        if self._update_dlg is not None:
            try:
                self._update_dlg.close()
            except Exception:
                pass
        self._update_dlg = _UpdateProgressDialog(latest, is_patch, self.window())
        if not getattr(sys, "frozen", False):
            self._update_dlg.set_progress(30, "正在透過 git pull 拉取最新版本…")
        self._update_dlg.show()

        self._update_apply_worker = _UpdateApplyWorker(str(info.get("download_url") or ""))
        self._update_apply_worker.progress_changed.connect(self._on_update_progress)
        self._update_apply_worker.stage_changed.connect(self._on_update_stage)
        self._update_apply_worker.finished_apply.connect(self._on_update_applied)
        self._update_apply_worker.start()

    def _on_update_progress(self, downloaded: int, total: int) -> None:
        if total > 0:
            pct = max(0, min(85, int(downloaded * 85 / total)))
            self.update_progress.setValue(pct)
            mb_d = downloaded / (1024 * 1024)
            mb_t = total / (1024 * 1024)
            msg = f"正在下載更新：{mb_d:.1f} / {mb_t:.1f} MB ({pct}%)"
            self.update_status_lbl.setText(msg)
            if self._update_dlg is not None:
                self._update_dlg.set_progress(pct, msg)

    def _on_update_stage(self, stage: str, cur: int, total: int) -> None:
        if stage == "extract" and total > 0:
            pct = 85 + max(0, min(14, int(cur * 14 / total)))
            msg = f"正在解壓縮更新檔… ({cur}/{total})"
            self.update_progress.setValue(pct)
            self.update_status_lbl.setText(msg)
            if self._update_dlg is not None:
                self._update_dlg.set_progress(pct, msg, "即將自動套用更新並重新啟動…")

    def _on_update_applied(self, ok: bool, msg: str, bat_path: str) -> None:
        if self._update_dlg is not None:
            try:
                self._update_dlg.close()
            except Exception:
                pass
            self._update_dlg = None

        self.update_check_btn.setEnabled(True)
        self.update_apply_btn.setText("下載並更新")
        self.update_progress.setVisible(False)
        if not ok:
            self.update_apply_btn.setEnabled(bool(self._latest_update_info.get("has_update")))
            self.update_status_lbl.setText(msg)
            InfoBar.error("更新失敗", msg, position=InfoBarPosition.TOP_RIGHT, duration=5000, parent=self.window())
            return

        if bat_path:
            self.update_status_lbl.setText(msg)
            updater.launch_update_script(Path(bat_path))
            self.update_restart_requested.emit()
        else:
            self.update_status_lbl.setText("更新完成，請重新啟動程式以套用更新。")
            InfoBar.success(
                "更新完成",
                "已拉取最新版本，請重新啟動程式以套用更新。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=5000,
                parent=self.window(),
            )

    def _on_open_release_page(self) -> None:
        url = str(self._latest_update_info.get("release_url") or "")
        if url:
            webbrowser.open(url)
