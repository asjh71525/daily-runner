"""每日 / 每週任務清單與進度頁面"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FluentIcon as FIF,
    HeaderCardWidget,
    LineEdit,
    MessageBoxBase,
    ProgressRing,
    PushButton,
    ScrollArea,
    SegmentedWidget,
    SpinBox,
    StrongBodyLabel,
    SubtitleLabel,
    TitleLabel,
    ToolButton,
    TransparentToolButton,
)

import tracker


class AddCustomTaskDialog(MessageBoxBase):
    def __init__(self, scope_label: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.titleLabel = SubtitleLabel(f"新增自訂{scope_label}項目", self)
        self.nameEdit = LineEdit(self)
        self.nameEdit.setPlaceholderText("輸入任務名稱（例如：清週常活動關卡）")
        self.nameEdit.setClearButtonEnabled(True)

        target_row = QHBoxLayout()
        target_row.addWidget(BodyLabel("目標次數：", self))
        self.targetSpin = SpinBox(self)
        self.targetSpin.setRange(1, 99)
        self.targetSpin.setValue(1)
        target_row.addWidget(self.targetSpin)
        target_row.addStretch(1)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.nameEdit)
        self.viewLayout.addLayout(target_row)

        self.yesButton.setText("新增")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(360)

    def validate(self) -> bool:
        return bool(self.nameEdit.text().strip())


class TaskScopeCard(HeaderCardWidget):
    changed = Signal()

    def __init__(self, title: str, scope: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setTitle(title)
        self.scope = scope
        self.game_cfg: dict[str, Any] | None = None
        self.reset_hour: int = 4

        root = QVBoxLayout()
        root.setSpacing(12)

        # 進度環 + 批次按鈕
        top = QHBoxLayout()
        top.setSpacing(14)
        self.ring = ProgressRing(self)
        self.ring.setRange(0, 100)
        self.ring.setFixedSize(64, 64)
        self.ring.setTextVisible(True)
        top.addWidget(self.ring)

        info_col = QVBoxLayout()
        info_col.setSpacing(4)
        self.count_label = StrongBodyLabel("已完成 0 / 0", self)
        info_col.addWidget(self.count_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.mark_all_btn = PushButton(FIF.COMPLETED, "全部標記完成", self)
        self.mark_all_btn.clicked.connect(self._mark_all)
        reset_txt = "重置今日" if scope == "daily" else "重置本週"
        self.reset_btn = PushButton(FIF.CANCEL, reset_txt, self)
        self.reset_btn.clicked.connect(self._reset_all)
        btn_row.addWidget(self.mark_all_btn)
        btn_row.addWidget(self.reset_btn)
        btn_row.addStretch(1)
        info_col.addLayout(btn_row)

        top.addLayout(info_col, 1)
        root.addLayout(top)

        self.items_layout = QVBoxLayout()
        self.items_layout.setSpacing(8)
        root.addLayout(self.items_layout)
        root.addStretch(1)

        self.viewLayout.addLayout(root)

    def _clear_rows(self) -> None:
        while self.items_layout.count():
            child = self.items_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                self._clear_layout(child.layout())

    def _clear_layout(self, layout) -> None:
        while layout.count():
            c = layout.takeAt(0)
            if c.widget():
                c.widget().deleteLater()
            elif c.layout():
                self._clear_layout(c.layout())

    def _mark_all(self) -> None:
        if not self.game_cfg:
            return
        tracker.mark_all_tasks(self.game_cfg, self.scope, reset_hour=self.reset_hour)
        self.changed.emit()

    def _reset_all(self) -> None:
        if not self.game_cfg:
            return
        tracker.reset_scope_tasks(self.game_cfg["id"], self.scope, reset_hour=self.reset_hour)
        self.changed.emit()

    def _add_custom(self) -> None:
        if not self.game_cfg:
            return
        label = "每日" if self.scope == "daily" else "每週"
        dlg = AddCustomTaskDialog(label, self.window())
        if dlg.exec():
            tracker.add_custom_task(
                self.game_cfg["id"],
                self.scope,
                dlg.nameEdit.text().strip(),
                dlg.targetSpin.value(),
            )
            self.changed.emit()

    def _set_item_count(self, item_id: str, count: int, target: int) -> None:
        if not self.game_cfg:
            return
        tracker.set_task_count(
            self.game_cfg["id"],
            self.scope,
            item_id,
            count,
            source="manual",
            reset_hour=self.reset_hour,
            target_limit=target,
        )
        self.changed.emit()

    def _delete_custom(self, item_id: str) -> None:
        if not self.game_cfg:
            return
        tracker.remove_custom_task(self.game_cfg["id"], self.scope, item_id)
        self.changed.emit()

    def update_items(
        self,
        game_cfg: dict[str, Any],
        done: int,
        total: int,
        pct: int,
        items: list[dict[str, Any]],
        reset_hour: int,
    ) -> None:
        self.game_cfg = game_cfg
        self.reset_hour = reset_hour
        self.ring.setValue(pct)
        self.count_label.setText(f"已完成 {done} / {total} 項（{pct}%）")

        self._clear_rows()
        for item in items:
            row = QHBoxLayout()
            row.setSpacing(8)
            tid = item["id"]
            target = item["target"]
            count = item["count"]

            if target == 1 or target >= 100:
                label = item["name"] if target == 1 else f"{item['name']}（{count} / {target}）"
                cb = CheckBox(label, self)
                cb.setChecked(item["done"])
                cb.stateChanged.connect(
                    lambda state, _tid=tid, _t=target: self._set_item_count(
                        _tid, _t if state == Qt.CheckState.Checked.value else 0, _t
                    )
                )
                row.addWidget(cb, 1)
            else:
                name_lbl = BodyLabel(item["name"], self)
                row.addWidget(name_lbl, 1)
                minus_btn = ToolButton(FIF.REMOVE if hasattr(FIF, "REMOVE") else FIF.CLOSE, self)
                minus_btn.setFixedSize(28, 28)
                minus_btn.setEnabled(count > 0)
                minus_btn.clicked.connect(
                    lambda _=False, _tid=tid, _c=count, _t=target: self._set_item_count(
                        _tid, _c - 1, _t
                    )
                )
                val_lbl = StrongBodyLabel(f" {count} / {target} ", self)
                plus_btn = ToolButton(FIF.ADD, self)
                plus_btn.setFixedSize(28, 28)
                plus_btn.setEnabled(count < target)
                plus_btn.clicked.connect(
                    lambda _=False, _tid=tid, _c=count, _t=target: self._set_item_count(
                        _tid, _c + 1, _t
                    )
                )
                row.addWidget(minus_btn)
                row.addWidget(val_lbl)
                row.addWidget(plus_btn)

            # 右側狀態標籤
            if item["done"]:
                src = "自動偵測" if item.get("source") == "auto" else "手動標記"
                ts = item.get("updated_at") or ""
                status_lbl = CaptionLabel(f"{src} {ts}".strip(), self)
                status_lbl.setStyleSheet("color: #107C10;")
            elif count > 0:
                status_lbl = CaptionLabel(f"進行中 ({count}/{target})", self)
                status_lbl.setStyleSheet("color: #CA5010;")
            else:
                status_lbl = CaptionLabel("未完成", self)
            row.addWidget(status_lbl)

            if item.get("custom"):
                del_btn = TransparentToolButton(FIF.DELETE, self)
                del_btn.setFixedSize(28, 28)
                del_btn.setToolTip("刪除自訂項目")
                del_btn.clicked.connect(lambda _=False, _tid=tid: self._delete_custom(_tid))
                row.addWidget(del_btn)

            self.items_layout.addLayout(row)


class TaskProgressInterface(ScrollArea):
    sync_requested = Signal()
    progress_updated = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("taskProgressInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self.container = QWidget(self)
        self.setWidget(self.container)
        self.root_layout = QVBoxLayout(self.container)
        self.root_layout.setContentsMargins(28, 24, 28, 24)
        self.root_layout.setSpacing(16)

        self.title_label = TitleLabel("每日 / 每週任務追蹤", self.container)
        self.cycle_label = CaptionLabel("", self.container)
        self.root_layout.addWidget(self.title_label)
        self.root_layout.addWidget(self.cycle_label)

        top_bar = QHBoxLayout()
        self.game_tabs = SegmentedWidget(self.container)
        self.game_tabs.currentItemChanged.connect(self._on_tab_changed)
        top_bar.addWidget(self.game_tabs)
        top_bar.addStretch(1)

        self.sync_btn = PushButton(FIF.SYNC, "從日誌 / 紀錄同步", self.container)
        self.sync_btn.clicked.connect(self.sync_requested.emit)
        top_bar.addWidget(self.sync_btn)
        self.root_layout.addLayout(top_bar)

        cards_row = QHBoxLayout()
        cards_row.setSpacing(16)
        self.daily_card = TaskScopeCard("📅 每日任務執行程度", "daily", self.container)
        self.weekly_card = TaskScopeCard("🗓️ 每週任務執行程度", "weekly", self.container)
        self.daily_card.changed.connect(self._on_scope_changed)
        self.weekly_card.changed.connect(self._on_scope_changed)
        cards_row.addWidget(self.daily_card, 1)
        cards_row.addWidget(self.weekly_card, 1)
        self.root_layout.addLayout(cards_row)
        self.root_layout.addStretch(1)

        self._cfg: dict[str, Any] = {}
        self._progress: dict[str, Any] = {}
        self._selected_game_id: str | None = None
        self._tab_ids: list[str] = []

    def select_game(self, game_id: str) -> None:
        if game_id in self._tab_ids:
            self._selected_game_id = game_id
            self.game_tabs.setCurrentItem(game_id)
            self._render_selected()

    def _on_tab_changed(self, route_key: str) -> None:
        self._selected_game_id = route_key
        self._render_selected()

    def _on_scope_changed(self) -> None:
        self.progress_updated.emit()

    def refresh(self, cfg: dict[str, Any], progress_data: dict[str, Any]) -> None:
        self._cfg = cfg
        self._progress = progress_data
        reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
        now = datetime.now()
        day_key = tracker.get_cycle_date(now, reset_hour)
        _, w_start, w_end = tracker.get_cycle_week(now, reset_hour)
        self.cycle_label.setText(
            f"今日重置：{reset_hour:02d}:00（{day_key}）｜ 本週週期：{w_start:%m/%d %H:%M} ~ {w_end:%m/%d %H:%M}"
        )

        games = cfg.get("games", [])
        new_ids = [g["id"] for g in games]
        if new_ids != self._tab_ids:
            self.game_tabs.clear()
            self._tab_ids = new_ids
            for g in games:
                self.game_tabs.addItem(g["id"], g["name"])
            if self._selected_game_id not in new_ids and new_ids:
                self._selected_game_id = new_ids[0]
            if self._selected_game_id:
                self.game_tabs.setCurrentItem(self._selected_game_id)

        self._render_selected()

    def _render_selected(self) -> None:
        games = {g["id"]: g for g in self._cfg.get("games", [])}
        gid = self._selected_game_id or (next(iter(games)) if games else None)
        if not gid or gid not in games:
            return
        game_cfg = games[gid]
        reset_hour = int(self._cfg.get("settings", {}).get("reset_hour", 4))
        d_done, d_total, d_pct, d_items, w_done, w_total, w_pct, w_items = (
            tracker.get_game_progress_summary(
                game_cfg, reset_hour=reset_hour, progress_data=self._progress
            )
        )
        self.daily_card.update_items(game_cfg, d_done, d_total, d_pct, d_items, reset_hour)
        has_weekly = bool(game_cfg.get("has_weekly", True))
        self.weekly_card.setVisible(has_weekly)
        if has_weekly:
            self.weekly_card.update_items(game_cfg, w_done, w_total, w_pct, w_items, reset_hour)
