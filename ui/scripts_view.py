"""腳本設定頁面：管理各遊戲自動化軟體（ok-nte、ok-ww、MaaEnd 等）的路徑與參數"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFileDialog, QFormLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    ComboBox,
    FluentIcon as FIF,
    HeaderCardWidget,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SpinBox,
    TitleLabel,
)

from paths import ROOT
import tracker


class _NoWheelSpinBox(SpinBox):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        event.ignore()


def _load_maa_instances(maa_dir: str) -> list[tuple[str, str]]:
    """讀取 MaaEnd 設定檔中的實例清單，回傳 [(instance_id, instance_name), ...]。"""
    cfg_path = Path(maa_dir) / "config" / "mxu-MaaEnd.json"
    if not cfg_path.is_file():
        return []
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        out: list[tuple[str, str]] = []
        for inst in data.get("instances") or []:
            iid = str(inst.get("id") or "").strip()
            iname = str(inst.get("name") or iid).strip()
            if iid:
                out.append((iid, iname))
        return out
    except Exception:
        return []


class GameScriptCard(HeaderCardWidget):
    def __init__(self, game_cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.game_id = game_cfg["id"]
        self.launch_type = str((game_cfg.get("launch") or {}).get("type", "ok"))
        if game_cfg.get("runner") == "maa" or "maa" in game_cfg:
            self.runner_type = "maa"
            engine_label = "MaaEnd"
        elif game_cfg.get("runner") == "od" or "od" in game_cfg:
            self.runner_type = "od"
            engine_label = "OneDragon"
        elif game_cfg.get("runner") == "m7a" or "m7a" in game_cfg:
            self.runner_type = "m7a"
            engine_label = "三月七小助手"
        else:
            self.runner_type = "ok"
            engine_label = "ok-script"
        self.is_maa = self.runner_type == "maa"
        self.setTitle(f"{game_cfg['name']}（{engine_label}）")

        form = QFormLayout()
        form.setSpacing(10)

        self.dir_edit = LineEdit(self)
        self.dir_browse_btn = PushButton(FIF.FOLDER, "瀏覽", self)
        self.dir_browse_btn.clicked.connect(self._browse_dir)
        self.status_label = CaptionLabel("", self)

        dir_col = QVBoxLayout()
        dir_col.setSpacing(4)
        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(self.dir_browse_btn)
        dir_col.addLayout(dir_row)
        dir_col.addWidget(self.status_label)

        if self.is_maa:
            maa_cfg = game_cfg.get("maa") or {}
            self._old_dir = str(maa_cfg.get("dir", ""))
            self.dir_edit.setText(self._old_dir)
            form.addRow("MaaEnd 軟體目錄：", dir_col)

            self.exe_edit = LineEdit(self)
            self.exe_edit.setText(str(maa_cfg.get("exe", "MaaEnd.exe")))
            form.addRow("執行檔名稱：", self.exe_edit)

            self._maa_instances: list[tuple[str, str]] = []
            self.instance_combo = ComboBox(self)
            self._fallback_instance = (
                str(maa_cfg.get("instance_id", "")),
                str(maa_cfg.get("instance_name", "")),
            )
            self._refresh_maa_instances(select_id=self._fallback_instance[0])
            form.addRow("執行實例：", self.instance_combo)

            self.timeout_spin = _NoWheelSpinBox(self)
            self.timeout_spin.setRange(5, 180)
            self.timeout_spin.setValue(int(maa_cfg.get("timeout_min", 40)))
            form.addRow("超時上限（分鐘）：", self.timeout_spin)

            self.dir_edit.textChanged.connect(self._on_maa_dir_changed)
            self.exe_edit.textChanged.connect(self._validate_path)
        elif self.runner_type == "od":
            od_cfg = game_cfg.get("od") or {}
            self._old_dir = str(od_cfg.get("dir", ""))
            self.dir_edit.setText(self._old_dir)
            form.addRow("OneDragon 軟體目錄：", dir_col)

            self.exe_edit = LineEdit(self)
            self.exe_edit.setText(str(od_cfg.get("exe", "OneDragon-RuntimeLauncher.exe")))
            form.addRow("執行檔名稱：", self.exe_edit)

            self.instance_edit = LineEdit(self)
            self.instance_edit.setText(str(od_cfg.get("instance", "01")))
            form.addRow("帳號實例編號：", self.instance_edit)

            self.timeout_spin = _NoWheelSpinBox(self)
            self.timeout_spin.setRange(5, 180)
            self.timeout_spin.setValue(int(od_cfg.get("timeout_min", 45)))
            form.addRow("超時上限（分鐘）：", self.timeout_spin)

            self.dir_edit.textChanged.connect(self._validate_path)
            self.exe_edit.textChanged.connect(self._validate_path)
        elif self.runner_type == "m7a":
            m7a_cfg = game_cfg.get("m7a") or {}
            self._old_dir = str(m7a_cfg.get("dir", ""))
            self.dir_edit.setText(self._old_dir)
            form.addRow("三月七小助手目錄：", dir_col)

            self.exe_edit = LineEdit(self)
            self.exe_edit.setText(str(m7a_cfg.get("exe", "m7a.exe")))
            form.addRow("執行檔名稱：", self.exe_edit)

            self.task_edit = LineEdit(self)
            self.task_edit.setText(str(m7a_cfg.get("task", "main")))
            form.addRow("執行任務：", self.task_edit)

            self.timeout_spin = _NoWheelSpinBox(self)
            self.timeout_spin.setRange(5, 180)
            self.timeout_spin.setValue(int(m7a_cfg.get("timeout_min", 45)))
            form.addRow("超時上限（分鐘）：", self.timeout_spin)

            self.dir_edit.textChanged.connect(self._validate_path)
            self.exe_edit.textChanged.connect(self._validate_path)
        else:
            ok_cfg = game_cfg.get("ok") or {}
            self._old_dir = str(ok_cfg.get("dir", ""))
            self.dir_edit.setText(self._old_dir)
            form.addRow("ok 軟體目錄：", dir_col)

            self.app_edit = LineEdit(self)
            self.app_edit.setText(str(ok_cfg.get("app", "")))
            form.addRow("應用名稱 (app)：", self.app_edit)

            self.task_edit = LineEdit(self)
            self.task_edit.setText(str(ok_cfg.get("task", "")))
            form.addRow("執行任務 (-t)：", self.task_edit)

            self.timeout_spin = _NoWheelSpinBox(self)
            self.timeout_spin.setRange(5, 180)
            self.timeout_spin.setValue(int(ok_cfg.get("timeout_min", 40)))
            form.addRow("超時上限（分鐘）：", self.timeout_spin)

            self.dir_edit.textChanged.connect(self._validate_path)
            self.app_edit.textChanged.connect(self._validate_path)

        # 圖示路徑
        self.icon_edit = LineEdit(self)
        self.icon_edit.setText(str(game_cfg.get("icon", "")))
        self.icon_browse_btn = PushButton(FIF.FOLDER, "瀏覽", self)
        self.icon_browse_btn.clicked.connect(self._browse_icon)
        icon_row = QHBoxLayout()
        icon_row.setSpacing(8)
        icon_row.addWidget(self.icon_edit, 1)
        icon_row.addWidget(self.icon_browse_btn)
        form.addRow("圖示路徑：", icon_row)

        self.calib_status_label: CaptionLabel | None = None
        self.calib_btn: PushButton | None = None
        if self.launch_type in ("epic", "exe"):
            self.calib_status_label = CaptionLabel("", self)
            self.calib_btn = PushButton(FIF.EDIT, "校準啟動器按鈕", self)
            self.calib_btn.clicked.connect(self._run_calibrate)
            self.calib_refresh_btn = PushButton(FIF.SYNC, "重新檢查", self)
            self.calib_refresh_btn.clicked.connect(self._refresh_calib_status)
            calib_row = QHBoxLayout()
            calib_row.setSpacing(8)
            calib_row.addWidget(self.calib_status_label, 1)
            calib_row.addWidget(self.calib_btn)
            calib_row.addWidget(self.calib_refresh_btn)
            form.addRow("啟動器按鈕校準：", calib_row)
            self._refresh_calib_status()

        self.viewLayout.addLayout(form)
        self._validate_path()

    def _browse_dir(self) -> None:
        start_dir = self.dir_edit.text().strip() or str(ROOT)
        if self.runner_type == "maa":
            title = "選擇 MaaEnd 目錄"
        elif self.runner_type == "od":
            title = "選擇 OneDragon 目錄"
        elif self.runner_type == "m7a":
            title = "選擇三月七小助手目錄"
        else:
            title = "選擇 ok 軟體目錄"
        chosen = QFileDialog.getExistingDirectory(self.window(), title, start_dir)
        if not chosen:
            return
        chosen_norm = str(Path(chosen))
        old_dir = self._old_dir
        self.dir_edit.setText(chosen_norm)
        self._old_dir = chosen_norm

        if self.runner_type == "ok":
            app_name = self.app_edit.text().strip()
            candidate_icon = Path(chosen_norm) / "data" / "apps" / app_name / "working" / "icons" / "icon.png"
            cur_icon = self.icon_edit.text().strip()
            if candidate_icon.is_file() and (not cur_icon or (old_dir and old_dir.lower() in cur_icon.lower())):
                self.icon_edit.setText(str(candidate_icon))

    def _browse_icon(self) -> None:
        cur = self.icon_edit.text().strip()
        start_dir = str(Path(cur).parent) if cur and Path(cur).parent.exists() else (self.dir_edit.text().strip() or str(ROOT))
        chosen, _ = QFileDialog.getOpenFileName(
            self.window(), "選擇遊戲圖示", start_dir, "圖片檔案 (*.png *.ico *.jpg)"
        )
        if chosen:
            self.icon_edit.setText(str(Path(chosen)))

    def _on_maa_dir_changed(self) -> None:
        cur_id = self._selected_maa_instance()[0]
        self._refresh_maa_instances(select_id=cur_id or self._fallback_instance[0])
        self._validate_path()

    def _refresh_maa_instances(self, select_id: str = "") -> None:
        instances = _load_maa_instances(self.dir_edit.text().strip())
        if not instances and self._fallback_instance[0]:
            instances = [(self._fallback_instance[0], self._fallback_instance[1] or self._fallback_instance[0])]
        self._maa_instances = instances
        self.instance_combo.clear()
        sel_idx = 0
        for idx, (iid, iname) in enumerate(instances):
            self.instance_combo.addItem(f"{iname} ({iid})")
            if iid == select_id:
                sel_idx = idx
        if instances:
            self.instance_combo.setCurrentIndex(sel_idx)

    def _selected_maa_instance(self) -> tuple[str, str]:
        idx = self.instance_combo.currentIndex()
        if 0 <= idx < len(self._maa_instances):
            return self._maa_instances[idx]
        return self._fallback_instance

    def _validate_path(self) -> None:
        base = self.dir_edit.text().strip()
        if not base:
            self.status_label.setText("⚠ 尚未填寫軟體目錄")
            self.status_label.setStyleSheet("color: #CA5010;")
            return
        if self.runner_type == "maa":
            exe_name = self.exe_edit.text().strip() or "MaaEnd.exe"
            target = Path(base) / exe_name
            if target.is_file():
                self.status_label.setText(f"✔ 路徑有效（{target}）")
                self.status_label.setStyleSheet("color: #107C10;")
            else:
                self.status_label.setText(f"⚠ 找不到執行檔：{target}")
                self.status_label.setStyleSheet("color: #CA5010;")
        elif self.runner_type == "od":
            exe_name = self.exe_edit.text().strip() or "OneDragon-RuntimeLauncher.exe"
            target = Path(base) / exe_name
            if target.is_file():
                self.status_label.setText(f"✔ 路徑有效（{target}）")
                self.status_label.setStyleSheet("color: #107C10;")
            else:
                self.status_label.setText(f"⚠ 找不到執行檔：{target}")
                self.status_label.setStyleSheet("color: #CA5010;")
        elif self.runner_type == "m7a":
            exe_name = self.exe_edit.text().strip() or "m7a.exe"
            target = Path(base) / exe_name
            if target.is_file():
                self.status_label.setText(f"✔ 路徑有效（{target}）")
                self.status_label.setStyleSheet("color: #107C10;")
            else:
                self.status_label.setText(f"⚠ 找不到執行檔：{target}")
                self.status_label.setStyleSheet("color: #CA5010;")
        else:
            app_name = self.app_edit.text().strip()
            target = Path(base) / "data" / "apps" / app_name / "python" / "pythonw.exe"
            if app_name and target.is_file():
                self.status_label.setText(f"✔ 路徑有效（{target}）")
                self.status_label.setStyleSheet("color: #107C10;")
            else:
                self.status_label.setText(f"⚠ 找不到 pythonw.exe：{target}")
                self.status_label.setStyleSheet("color: #CA5010;")

    def _refresh_calib_status(self) -> None:
        if self.calib_status_label is None:
            return
        calib_dir = ROOT / "calib"
        ok = (calib_dir / f"{self.game_id}.json").is_file() or (calib_dir / f"{self.game_id}.png").is_file()
        if ok:
            self.calib_status_label.setText("✔ 已校準開始按鈕")
            self.calib_status_label.setStyleSheet("color: #107C10;")
        else:
            self.calib_status_label.setText("⚠ 尚未校準，請先點右側校準按鈕再執行")
            self.calib_status_label.setStyleSheet("color: #CA5010;")

    def _run_calibrate(self) -> None:
        if getattr(sys, "frozen", False):
            cmd = ["cmd.exe", "/c", "start", "", sys.executable, "--daily-cli", "calibrate", self.game_id]
        else:
            cmd = ["cmd.exe", "/c", "start", "", "cmd", "/k", "run.bat", "calibrate", self.game_id]
        subprocess.Popen(cmd, cwd=str(ROOT))

    def apply_to_game_cfg(self, game_cfg: dict[str, Any]) -> None:
        if self.runner_type == "maa":
            maa_cfg = game_cfg.setdefault("maa", {})
            maa_cfg["dir"] = self.dir_edit.text().strip()
            maa_cfg["exe"] = self.exe_edit.text().strip() or "MaaEnd.exe"
            iid, iname = self._selected_maa_instance()
            if iid:
                maa_cfg["instance_id"] = iid
                maa_cfg["instance_name"] = iname
            maa_cfg["timeout_min"] = int(self.timeout_spin.value())
        elif self.runner_type == "od":
            od_cfg = game_cfg.setdefault("od", {})
            od_cfg["dir"] = self.dir_edit.text().strip()
            od_cfg["exe"] = self.exe_edit.text().strip() or "OneDragon-RuntimeLauncher.exe"
            od_cfg["instance"] = self.instance_edit.text().strip() or "01"
            od_cfg["timeout_min"] = int(self.timeout_spin.value())
        elif self.runner_type == "m7a":
            m7a_cfg = game_cfg.setdefault("m7a", {})
            m7a_cfg["dir"] = self.dir_edit.text().strip()
            m7a_cfg["exe"] = self.exe_edit.text().strip() or "m7a.exe"
            m7a_cfg["task"] = self.task_edit.text().strip() or "main"
            m7a_cfg["timeout_min"] = int(self.timeout_spin.value())
        else:
            ok_cfg = game_cfg.setdefault("ok", {})
            ok_cfg["dir"] = self.dir_edit.text().strip()
            ok_cfg["app"] = self.app_edit.text().strip()
            ok_cfg["task"] = self.task_edit.text().strip()
            ok_cfg["timeout_min"] = int(self.timeout_spin.value())

        icon_path = self.icon_edit.text().strip()
        if icon_path:
            game_cfg["icon"] = icon_path


class ScriptSettingsInterface(ScrollArea):
    scripts_saved = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("scriptSettingsInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self.container = QWidget(self)
        self.setWidget(self.container)
        self.root_layout = QVBoxLayout(self.container)
        self.root_layout.setContentsMargins(28, 24, 28, 24)
        self.root_layout.setSpacing(16)

        self.root_layout.addWidget(TitleLabel("腳本設定", self.container))
        self.root_layout.addWidget(
            CaptionLabel(
                "設定各遊戲對應自動化軟體（ok-nte、ok-ww、MaaEnd、zzz-od、三月七小助手）的安裝目錄、執行任務與超時上限，儲存後將寫回 config.yaml。",
                self.container,
            )
        )

        self.cards_layout = QVBoxLayout()
        self.cards_layout.setSpacing(14)
        self.root_layout.addLayout(self.cards_layout)
        self.cards: dict[str, GameScriptCard] = {}

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.save_btn = PrimaryPushButton(FIF.SAVE, "儲存腳本設定", self.container)
        self.save_btn.clicked.connect(self._on_save)
        self.open_cfg_btn = PushButton(FIF.DOCUMENT, "開啟 config.yaml", self.container)
        self.open_cfg_btn.clicked.connect(self._open_config_file)
        btn_row.addWidget(self.save_btn)
        btn_row.addWidget(self.open_cfg_btn)
        btn_row.addStretch(1)
        self.root_layout.addLayout(btn_row)
        self.root_layout.addStretch(1)

    def load_values(self, cfg: dict[str, Any]) -> None:
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.cards.clear()

        for g in cfg.get("games", []):
            card = GameScriptCard(g, self.container)
            self.cards_layout.addWidget(card)
            self.cards[g["id"]] = card

    def _open_config_file(self) -> None:
        cfg_path = ROOT / "config.yaml"
        if cfg_path.exists():
            os.startfile(str(cfg_path))

    def _on_save(self) -> None:
        cfg = tracker.load_yaml_config()
        for g in cfg.get("games", []):
            card = self.cards.get(g["id"])
            if card is not None:
                card.apply_to_game_cfg(g)
        tracker.save_yaml_config(cfg)
        self.scripts_saved.emit()
        InfoBar.success(
            title="已儲存",
            content="腳本軟體路徑與參數已更新至 config.yaml",
            position=InfoBarPosition.TOP_RIGHT,
            duration=2500,
            parent=self.window(),
        )
