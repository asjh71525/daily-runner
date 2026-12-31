"""子畫面模式頁面：內嵌 Windows 原生 Child Session RDP 檢視器與連線控制"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QRegularExpression, Qt, QTimer, Signal
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QApplication, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FluentIcon as FIF,
    InfoBadge,
    InfoBar,
    InfoBarPosition,
    MessageBoxBase,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SpinBox,
    SubtitleLabel,
    SwitchButton,
    TitleLabel,
)

import child_session
import real_desktop


class _NoWheelSpinBox(SpinBox):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        event.ignore()

RDP_CLSID = "{8B918B82-7985-4C24-89DF-C33AD2BBFBCD}"  # MsRdpClient9NotSafeForScripting
WS_CHILD, WS_CLIPCHILDREN = 0x40000000, 0x02000000
SW_HIDE, SW_SHOWNA = 0, 8
SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010


class _RdpEvents:
    def __init__(self, view: "RdpView"):
        self.view = view

    def OnConnected(self, _this):
        self.view.connected.emit()

    def OnLoginComplete(self, _this):
        self.view.login_complete.emit()

    def OnDisconnected(self, _this, reason):
        self.view.disconnected.emit(int(reason))

    def OnLogonError(self, _this, code):
        if int(code) not in (-2,):
            self.view.logon_error.emit(int(code))

    def OnFatalError(self, _this, code):
        self.view.disconnected.emit(-1000 - int(code))


class RdpView(QWidget):
    connected = Signal()
    login_complete = Signal()
    disconnected = Signal(int)
    logon_error = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self._hwnd: int | None = None
        self._rdp: Any = None
        self._events: _RdpEvents | None = None
        self._event_conn: Any = None
        self._view_only = True
        self._session_active = False
        self._filter_installed = False
        self.is_connected = False

        self.connected.connect(self._on_connected)
        self.disconnected.connect(self._on_disconnected)

    def _user32(self):
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        u.DestroyWindow.argtypes = [wintypes.HWND]
        return u

    def _native_rect(self) -> tuple[int, int, int, int]:
        win = self.window()
        top_left = self.mapTo(win, QPoint(0, 0))
        dpr = float(self.devicePixelRatioF() or 1.0)
        return (
            round(top_left.x() * dpr),
            round(top_left.y() * dpr),
            max(1, round(self.width() * dpr)),
            max(1, round(self.height() * dpr)),
        )

    def _sync_native_window(self) -> None:
        if not self._hwnd:
            return
        u = self._user32()
        should_show = self._session_active and self.isVisible() and self.window().isVisible()
        if should_show:
            x, y, w, h = self._native_rect()
            u.MoveWindow(wintypes.HWND(self._hwnd), x, y, w, h, True)
            u.ShowWindow(wintypes.HWND(self._hwnd), SW_SHOWNA)
        else:
            u.ShowWindow(wintypes.HWND(self._hwnd), SW_HIDE)

    def _on_connected(self) -> None:
        self.is_connected = True
        self._session_active = True
        self._sync_native_window()

    def _on_disconnected(self, _reason: int) -> None:
        self.is_connected = False
        self._session_active = False
        self._sync_native_window()

    def set_view_only(self, view_only: bool) -> None:
        self._view_only = bool(view_only)
        if self._hwnd:
            self._user32().EnableWindow(wintypes.HWND(self._hwnd), not self._view_only)

    def _create_control(self) -> None:
        if self._rdp is not None:
            return
        import comtypes
        import comtypes.client

        mstsc = comtypes.client.GetModule("mstscax.dll")
        u = self._user32()
        atl = ctypes.WinDLL("atl")
        atl.AtlAxWinInit()

        parent_hwnd = int(self.window().winId())
        x, y, w, h = self._native_rect()
        hwnd = u.CreateWindowExW(
            0,
            "AtlAxWin",
            RDP_CLSID,
            WS_CHILD | WS_CLIPCHILDREN,
            x,
            y,
            w,
            h,
            wintypes.HWND(parent_hwnd),
            None,
            None,
            None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())

        unknown = ctypes.POINTER(comtypes.IUnknown)()
        res = atl.AtlAxGetControl(wintypes.HWND(hwnd), ctypes.byref(unknown))
        if res != 0:
            u.DestroyWindow(wintypes.HWND(hwnd))
            raise OSError(f"AtlAxGetControl failed: {res:#x}")

        self._hwnd = hwnd
        try:
            self._rdp = unknown.QueryInterface(mstsc.IMsRdpClient9)
            self._events = _RdpEvents(self)
            self._event_conn = comtypes.client.GetEvents(
                self._rdp, self._events, interface=mstsc.IMsTscAxEvents
            )
        except Exception:
            self._event_conn = None
            self._events = None
            self._rdp = None
            self._hwnd = None
            u.DestroyWindow(wintypes.HWND(hwnd))
            raise

        self.set_view_only(self._view_only)
        if not self._filter_installed:
            self.window().installEventFilter(self)
            self._filter_installed = True

    def connect_session(self, width: int, height: int, user_name: str, password: str) -> None:
        import comtypes.client

        self._create_control()
        rdp = self._rdp
        if self.is_connected:
            self._session_active = True
            self._sync_native_window()
            return
        mstsc = comtypes.client.GetModule("mstscax.dll")
        rdp.Server = "localhost"
        rdp.UserName = user_name
        rdp.DesktopWidth = int(width)
        rdp.DesktopHeight = int(height)
        adv = rdp.AdvancedSettings9
        adv.SmartSizing = True
        adv.EnableCredSspSupport = True
        adv.ClearTextPassword = password
        rdp.SecuredSettings3.KeyboardHookMode = 1
        rdp.QueryInterface(mstsc.IMsRdpExtendedSettings).Property["ConnectToChildSession"] = True
        self._session_active = True
        self._sync_native_window()
        try:
            rdp.Connect()
        except Exception:
            self._session_active = False
            self._sync_native_window()
            raise

    def disconnect_session(self) -> None:
        self._session_active = False
        self._sync_native_window()
        if self._rdp is not None and self.is_connected:
            try:
                self._rdp.Disconnect()
            except Exception:
                pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_native_window()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync_native_window()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_native_window()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_native_window()

    def eventFilter(self, obj, event) -> bool:
        if obj is self.window() and event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.Move,
            QEvent.Type.Resize,
        ):
            self._sync_native_window()
        return super().eventFilter(obj, event)


class AspectView(QWidget):
    def __init__(self, view: QWidget, width: int = 1920, height: int = 1080, parent: QWidget | None = None):
        super().__init__(parent)
        self.view = view
        self.ratio = width / height if height else 16 / 9
        view.setParent(self)
        self.setMinimumSize(480, 270)

    def _relayout(self) -> None:
        w, h = self.width(), self.height()
        if w / max(h, 1) > self.ratio:
            fw, fh = round(h * self.ratio), h
        else:
            fw, fh = w, round(w / self.ratio)
        self.view.setGeometry(QRect((w - fw) // 2, (h - fh) // 2, fw, fh))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout()


class _PasswordDialog(MessageBoxBase):
    def __init__(self, username: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.titleLabel = SubtitleLabel("輸入 Windows 子畫面登入密碼", self)
        self.userLabel = BodyLabel(
            f"登入帳號：{username}\n（Microsoft 帳號請輸入「帳號密碼」，並非 Windows Hello PIN 碼）",
            self,
        )
        self.pwdEdit = PasswordLineEdit(self)
        self.pwdEdit.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, False)
        self.pwdEdit.setInputMethodHints(
            Qt.InputMethodHint.ImhHiddenText
            | Qt.InputMethodHint.ImhNoAutoUppercase
            | Qt.InputMethodHint.ImhNoPredictiveText
            | Qt.InputMethodHint.ImhPreferLatin
            | Qt.InputMethodHint.ImhSensitiveData
        )
        self.pwdEdit.setValidator(QRegularExpressionValidator(QRegularExpression(r"^[ -~]*$"), self.pwdEdit))
        self.pwdEdit.setPlaceholderText("請輸入 Windows 密碼（英文、數字與符號）")
        self.saveCheck = CheckBox("記住密碼（加密儲存於 Windows 認證管理員）", self)
        self.saveCheck.setChecked(True)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.userLabel)
        self.viewLayout.addWidget(self.pwdEdit)
        self.viewLayout.addWidget(self.saveCheck)

        self.yesButton.setText("連接")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(420)

    def validate(self) -> bool:
        return bool(self.pwdEdit.text())


class ChildSessionInterface(ScrollArea):
    mode_changed = Signal(bool)
    connection_changed = Signal(bool)

    _RES_OPTIONS = [
        ("1920x1080", "1920 × 1080 (1080p)", 1920, 1080),
        ("2560x1440", "2560 × 1440 (2K)", 2560, 1440),
        ("3840x2160", "3840 × 2160 (4K)", 3840, 2160),
        ("primary", "跟隨主螢幕", 0, 0),
    ]

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("childSessionInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self._cfg = child_session.load_config()
        self._updating = False
        self._agent_ready = False
        self._startup_guard: child_session.StartupAppsLogonGuard | None = None

        self.container = QWidget(self)
        self.setWidget(self.container)
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)

        header = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        t_col.addWidget(TitleLabel("子畫面模式（獨立背景桌面）", self.container))
        t_col.addWidget(
            CaptionLabel(
                "在 Windows 原生 Child Session（1920×1080）中執行腳本與遊戲，不佔用主桌面滑鼠鍵盤。",
                self.container,
            )
        )
        header.addLayout(t_col)
        header.addStretch(1)

        self.badge_holder = QHBoxLayout()
        self.status_badge = InfoBadge.attension("未連接", self.container)
        self.badge_holder.addWidget(self.status_badge)
        header.addLayout(self.badge_holder)
        layout.addLayout(header)

        # 控制卡片
        ctrl_card = CardWidget(self.container)
        c_lay = QVBoxLayout(ctrl_card)
        c_lay.setContentsMargins(18, 14, 18, 14)
        c_lay.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(10)
        self.mode_sw = SwitchButton("啟用子畫面背景執行", ctrl_card)
        self.mode_sw.setChecked(bool(self._cfg.get("enabled", False)))
        self.mode_sw.checkedChanged.connect(self._on_mode_sw_changed)

        self.connect_btn = PrimaryPushButton(FIF.PLAY, "連接子畫面", ctrl_card)
        self.connect_btn.clicked.connect(self.connect_child_session)

        self.disconnect_btn = PushButton(FIF.CLOSE, "斷開並登出", ctrl_card)
        self.disconnect_btn.setEnabled(False)
        self.disconnect_btn.clicked.connect(self.disconnect_and_logoff)

        self.view_only_chk = CheckBox("僅檢視（不攔截滑鼠）", ctrl_card)
        self.view_only_chk.setChecked(bool(self._cfg.get("view_only", True)))
        self.view_only_chk.stateChanged.connect(self._on_view_only_changed)

        self.reset_pwd_btn = PushButton(FIF.EDIT, "重設密碼", ctrl_card)
        self.reset_pwd_btn.clicked.connect(self._on_reset_password)

        self.res_combo = ComboBox(ctrl_card)
        for _, label, _, _ in self._RES_OPTIONS:
            self.res_combo.addItem(label)
        self._init_resolution_combo()
        self.res_combo.currentIndexChanged.connect(self._on_resolution_changed)

        row1.addWidget(self.mode_sw)
        row1.addSpacing(8)
        row1.addWidget(self.connect_btn)
        row1.addWidget(self.disconnect_btn)
        row1.addWidget(self.res_combo)
        row1.addWidget(self.view_only_chk)
        row1.addWidget(self.reset_pwd_btn)
        row1.addStretch(1)
        c_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(10)
        self.auto_close_epic_chk = CheckBox("執行前自動關閉主桌面 Epic（避免登入衝突）", ctrl_card)
        self.auto_close_epic_chk.setChecked(bool(self._cfg.get("auto_close_host_epic", True)))
        self.auto_close_epic_chk.stateChanged.connect(self._on_auto_close_epic_changed)
        self.close_startup_chk = CheckBox("禁止子畫面載入開機自啟動程式（不影響主桌面）", ctrl_card)
        self.close_startup_chk.setChecked(bool(self._cfg.get("close_all_startup_apps", True)))
        self.close_startup_chk.stateChanged.connect(self._on_close_startup_changed)
        self.guard_sec_spin = _NoWheelSpinBox(ctrl_card)
        self.guard_sec_spin.setRange(5, 300)
        self.guard_sec_spin.setValue(max(5, min(300, int(self._cfg.get("startup_guard_sec", 100)))))
        self.guard_sec_spin.setEnabled(self.close_startup_chk.isChecked())
        self.guard_sec_spin.setFixedWidth(120)
        self.guard_sec_spin.valueChanged.connect(self._on_guard_sec_changed)
        row2.addWidget(self.auto_close_epic_chk)
        row2.addWidget(self.close_startup_chk)
        row2.addSpacing(4)
        row2.addWidget(CaptionLabel("登入後阻擋：", ctrl_card))
        row2.addWidget(self.guard_sec_spin)
        row2.addWidget(CaptionLabel("秒", ctrl_card))
        row2.addStretch(1)
        c_lay.addLayout(row2)

        self.hint_lbl = CaptionLabel("尚未連接子畫面。首次使用請點「連接子畫面」並輸入 Windows 密碼。", ctrl_card)
        c_lay.addWidget(self.hint_lbl)
        layout.addWidget(ctrl_card)

        # 16:9 預覽框
        view_card = CardWidget(self.container)
        v_lay = QVBoxLayout(view_card)
        v_lay.setContentsMargins(12, 12, 12, 12)
        self.rdp_view = RdpView(view_card)
        self.rdp_view.set_view_only(bool(self._cfg.get("view_only", True)))
        self.rdp_view.connected.connect(self._on_rdp_connected)
        self.rdp_view.login_complete.connect(self._on_rdp_login_complete)
        self.rdp_view.disconnected.connect(self._on_rdp_disconnected)
        self.rdp_view.logon_error.connect(self._on_rdp_logon_error)

        self.aspect_view = AspectView(
            self.rdp_view,
            int(self._cfg.get("width", 1920)),
            int(self._cfg.get("height", 1080)),
            view_card,
        )
        self.aspect_view.setMinimumHeight(420)
        v_lay.addWidget(self.aspect_view, 1)
        layout.addWidget(view_card, 1)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_agent)

    def _set_badge(self, kind: str, text: str) -> None:
        self.badge_holder.removeWidget(self.status_badge)
        self.status_badge.deleteLater()
        if kind == "success":
            self.status_badge = InfoBadge.success(text, self.container)
        elif kind == "warning":
            self.status_badge = InfoBadge.warning(text, self.container)
        else:
            self.status_badge = InfoBadge.attension(text, self.container)
        self.badge_holder.addWidget(self.status_badge)

    def set_mode_enabled(self, enabled: bool) -> None:
        self._updating = True
        self.mode_sw.setChecked(bool(enabled))
        self._updating = False
        self._cfg["enabled"] = bool(enabled)
        child_session.save_config(self._cfg)

    def _on_mode_sw_changed(self, checked: bool) -> None:
        if self._updating:
            return
        self._cfg["enabled"] = bool(checked)
        child_session.save_config(self._cfg)
        self.mode_changed.emit(bool(checked))

    def _on_view_only_changed(self) -> None:
        vo = self.view_only_chk.isChecked()
        self._cfg["view_only"] = vo
        child_session.save_config(self._cfg)
        self.rdp_view.set_view_only(vo)

    def _on_auto_close_epic_changed(self) -> None:
        self._cfg["auto_close_host_epic"] = self.auto_close_epic_chk.isChecked()
        child_session.save_config(self._cfg)

    def _on_close_startup_changed(self) -> None:
        checked = self.close_startup_chk.isChecked()
        self._cfg["close_all_startup_apps"] = checked
        self.guard_sec_spin.setEnabled(checked)
        child_session.save_config(self._cfg)

    def _on_guard_sec_changed(self, val: int) -> None:
        self._cfg["startup_guard_sec"] = int(val)
        child_session.save_config(self._cfg)

    def _release_startup_guard(self) -> None:
        if self._startup_guard is not None:
            guard = self._startup_guard
            self._startup_guard = None
            try:
                res = guard.restore()
            except Exception as exc:
                res = (False, str(exc))
            if isinstance(res, tuple) and len(res) == 2 and not res[0]:
                try:
                    InfoBar.warning(
                        "啟動項還原提醒",
                        str(res[1]),
                        position=InfoBarPosition.TOP_RIGHT,
                        duration=8000,
                        parent=self.window(),
                    )
                except Exception:
                    pass

    def _init_resolution_combo(self) -> None:
        preset = str(self._cfg.get("resolution_preset") or "")
        if not preset:
            w, h = int(self._cfg.get("width", 1920)), int(self._cfg.get("height", 1080))
            preset = f"{w}x{h}"
        idx = 0
        for i, (key, _, _, _) in enumerate(self._RES_OPTIONS):
            if key == preset:
                idx = i
                break
        self.res_combo.setCurrentIndex(idx)

    def _resolve_resolution(self) -> tuple[str, int, int]:
        idx = max(0, self.res_combo.currentIndex())
        key, _, w, h = self._RES_OPTIONS[idx]
        if key == "primary":
            scr = QApplication.primaryScreen()
            if scr is not None:
                geo = scr.geometry()
                dpr = float(scr.devicePixelRatio() or 1.0)
                w, h = max(1280, round(geo.width() * dpr)), max(720, round(geo.height() * dpr))
            else:
                w, h = 1920, 1080
        return key, w, h

    def _on_resolution_changed(self, _idx: int) -> None:
        key, w, h = self._resolve_resolution()
        self._cfg["resolution_preset"] = key
        self._cfg["width"] = w
        self._cfg["height"] = h
        child_session.save_config(self._cfg)
        self.aspect_view.ratio = w / h if h else 16 / 9
        self.aspect_view._relayout()
        if self.rdp_view.is_connected:
            InfoBar.info(
                "解析度已儲存",
                f"已設定為 {w}×{h}，請先「斷開並登出」後再重新連接以套用。",
                position=InfoBarPosition.TOP_RIGHT,
                duration=4000,
                parent=self.window(),
            )

    def _on_reset_password(self) -> None:
        child_session.delete_password()
        InfoBar.info(
            "已清除儲存的密碼",
            "下次連接子畫面時會重新詢問 Windows 密碼。",
            position=InfoBarPosition.TOP_RIGHT,
            duration=3000,
            parent=self.window(),
        )

    def connect_child_session(self) -> None:
        if not child_session.is_child_session_enabled():
            if not child_session.enable_child_session(True):
                InfoBar.error(
                    "無法啟用子會話",
                    "請以系統管理員身分執行本程式，或確認 Windows 為專業版以上。",
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=4500,
                    parent=self.window(),
                )
                return

        try:
            mode, _ = child_session.ensure_autostart()
            if mode == "shortcut":
                InfoBar.info(
                    "未以管理員權限執行",
                    "已改用一般啟動捷徑；若要子畫面免跳 UAC，請以管理員身分執行本程式。",
                    position=InfoBarPosition.TOP_RIGHT,
                    duration=4500,
                    parent=self.window(),
                )
        except Exception as exc:
            InfoBar.error(
                "建立子畫面啟動代理失敗",
                str(exc),
                position=InfoBarPosition.TOP_RIGHT,
                duration=4500,
                parent=self.window(),
            )
            return

        saved_user, saved_pwd = child_session.load_password()
        username = saved_user or child_session.sign_in_name()
        password = saved_pwd

        if not password:
            dlg = _PasswordDialog(username, self.window())
            if not dlg.exec():
                return
            password = dlg.pwdEdit.text()
            if dlg.saveCheck.isChecked():
                try:
                    child_session.save_password(username, password)
                except Exception as exc:
                    InfoBar.warning(
                        "儲存密碼失敗",
                        str(exc),
                        position=InfoBarPosition.TOP_RIGHT,
                        duration=4000,
                        parent=self.window(),
                    )

        _, w, h = self._resolve_resolution()
        self._cfg["width"] = w
        self._cfg["height"] = h
        child_session.save_config(self._cfg)
        self.aspect_view.ratio = w / h if h else 16 / 9

        self._set_badge("warning", "連線中…")
        self.hint_lbl.setText(f"正在登入 Windows 子會話（{w}×{h}）並啟動背景代理…")
        self.connect_btn.setEnabled(False)
        self.res_combo.setEnabled(False)
        self.disconnect_btn.setEnabled(True)
        try:
            self._release_startup_guard()
            already_active = child_session.child_session_id() is not None
            if not already_active and self._cfg.get("close_all_startup_apps", True):
                if real_desktop.registry_is_private():
                    InfoBar.warning(
                        "這次擋不住自啟動程式",
                        "管家是由別的 App 開的，改不到真正的啟動設定。請關掉管家，從捷徑重新打開。",
                        position=InfoBarPosition.TOP_RIGHT,
                        duration=10000,
                        parent=self.window(),
                    )
                self._startup_guard = child_session.StartupAppsLogonGuard(
                    timeout=float(self.guard_sec_spin.value())
                )
                self.hint_lbl.setText(
                    f"正在登入 Windows 子會話（{w}×{h}）…（{self._startup_guard.state}）"
                )
            child_session.arm_child_launch()
            self.rdp_view.connect_session(w, h, username, password)
            self._poll_timer.start()
        except Exception as exc:
            self._release_startup_guard()
            child_session.clear_child_launch_arm()
            self._set_badge("attension", "連線失敗")
            self.connect_btn.setEnabled(True)
            self.res_combo.setEnabled(True)
            self.disconnect_btn.setEnabled(False)
            InfoBar.error(
                "連接子畫面失敗",
                str(exc),
                position=InfoBarPosition.TOP_RIGHT,
                duration=5000,
                parent=self.window(),
            )

    def disconnect_and_logoff(self) -> None:
        self._release_startup_guard()
        self._poll_timer.stop()
        self._agent_ready = False
        try:
            child_session.shutdown_agent()
        except Exception:
            pass
        self.rdp_view.disconnect_session()
        child_session.logoff_child_session(wait=False)
        self._set_badge("attension", "未連接")
        self.connect_btn.setEnabled(True)
        self.res_combo.setEnabled(True)
        self.disconnect_btn.setEnabled(False)
        self.hint_lbl.setText("已斷開並登出子畫面。")
        self.connection_changed.emit(False)

    def _on_rdp_connected(self) -> None:
        self._set_badge("warning", "已連線（等待 Agent）")
        self.hint_lbl.setText("子畫面已連線，正在等待 Startup Agent 啟動…")

    def _on_rdp_login_complete(self) -> None:
        if self._startup_guard is not None:
            self._startup_guard.mark_logged_in()
        self._poll_agent()

    def _on_rdp_disconnected(self, reason: int) -> None:
        self._release_startup_guard()
        self._poll_timer.stop()
        self._agent_ready = False
        self._set_badge("attension", "未連接")
        self.connect_btn.setEnabled(True)
        self.res_combo.setEnabled(True)
        self.disconnect_btn.setEnabled(False)
        if reason and reason not in (1, 2, 3):
            self.hint_lbl.setText(f"子畫面已中斷連線（代碼 {reason}）。")
        else:
            self.hint_lbl.setText("子畫面已中斷連線。")
        self.connection_changed.emit(False)

    def _on_rdp_logon_error(self, code: int) -> None:
        self.hint_lbl.setText(f"登入失敗（錯誤碼 {code}），請確認輸入的是 Microsoft 帳號密碼（非 PIN 碼）。")
        InfoBar.warning(
            "子畫面登入失敗",
            f"錯誤碼 {code}：若密碼有誤可點「重設密碼」後再試。",
            position=InfoBarPosition.TOP_RIGHT,
            duration=5000,
            parent=self.window(),
        )

    def _poll_agent(self) -> None:
        res = child_session.ping_agent(timeout=0.5)
        if res:
            if not self._agent_ready:
                self._agent_ready = True
                if self._startup_guard is not None:
                    self._startup_guard.mark_logged_in()
                self._set_badge("success", "已連線（Agent 就緒）")
                self.hint_lbl.setText(
                    f"子畫面與背景代理已就緒（Session {res.get('session_id')}），現在可在總覽頁執行任務。"
                )
                self.connection_changed.emit(True)
        elif self.rdp_view.is_connected:
            self._agent_ready = False
            self._set_badge("warning", "已連線（等待 Agent）")

    def cleanup_on_exit(self) -> None:
        self._poll_timer.stop()
        self._release_startup_guard()
        if self.rdp_view.is_connected or child_session.child_session_id() is not None:
            if self._cfg.get("auto_logoff_on_exit", True):
                self.disconnect_and_logoff()
            else:
                self.rdp_view.disconnect_session()
