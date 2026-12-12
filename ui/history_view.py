"""歷史完成度與執行紀錄頁面"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHeaderView, QTableWidgetItem, QVBoxLayout, QWidget
from qfluentwidgets import CaptionLabel, HeaderCardWidget, ScrollArea, TableWidget, TitleLabel

import tracker


class HistoryInterface(ScrollArea):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("historyInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self.container = QWidget(self)
        self.setWidget(self.container)
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        layout.addWidget(TitleLabel("執行歷史與 7 日完成度", self.container))
        layout.addWidget(
            CaptionLabel("自動匯總每日任務完成比例，以及每次透過 run.bat 或介面的執行紀錄。", self.container)
        )

        # 近 7 日完成度表
        self.week_card = HeaderCardWidget("近 7 日每日任務完成度一覽", self.container)
        self.week_table = TableWidget(self.week_card)
        self.week_table.setMinimumHeight(140)
        self.week_table.setMaximumHeight(240)
        self.week_table.verticalHeader().setVisible(False)
        self.week_table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.week_card.viewLayout.addWidget(self.week_table)
        layout.addWidget(self.week_card)

        # 近期執行紀錄表
        self.run_card = HeaderCardWidget("近期自動執行紀錄", self.container)
        self.run_table = TableWidget(self.run_card)
        self.run_table.setMinimumHeight(280)
        self.run_table.verticalHeader().setVisible(False)
        self.run_table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.run_card.viewLayout.addWidget(self.run_table)
        layout.addWidget(self.run_card)

        layout.addStretch(1)

    def refresh(self, cfg: dict[str, Any], progress_data: dict[str, Any]) -> None:
        reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
        now = datetime.now()
        days = [
            tracker.get_cycle_date(now - timedelta(days=offset), reset_hour)
            for offset in range(6, -1, -1)
        ]

        games = cfg.get("games", [])
        self.week_table.setColumnCount(1 + len(days))
        self.week_table.setHorizontalHeaderLabels(["遊戲", *[d[5:] for d in days]])
        self.week_table.setRowCount(len(games))
        self.week_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

        for row_idx, g in enumerate(games):
            name_item = QTableWidgetItem(g["name"])
            name_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.week_table.setItem(row_idx, 0, name_item)

            tasks = tracker.get_merged_tasks(g, progress_data, "daily")
            total = len(tasks)
            for col_idx, day_key in enumerate(days, start=1):
                saved = (
                    progress_data.get("daily", {})
                    .get(day_key, {})
                    .get(g["id"], {})
                    .get("items", {})
                )
                if not saved:
                    text = "—"
                else:
                    done = sum(
                        1
                        for t in tasks
                        if int((saved.get(t["id"]) or {}).get("count", 0)) >= t["target"]
                    )
                    text = "✔ 100%" if total > 0 and done >= total else f"{done}/{total}"
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.week_table.setItem(row_idx, col_idx, cell)

        history = progress_data.get("run_history") or []
        self.run_table.setColumnCount(5)
        self.run_table.setHorizontalHeaderLabels(["時間", "遊戲", "耗時", "結果", "完成細項摘要"])
        self.run_table.setRowCount(len(history))
        header = self.run_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        for r, entry in enumerate(history):
            dur = int(entry.get("duration_sec", 0))
            dur_str = f"{dur // 60} 分 {dur % 60} 秒" if dur else "-"
            ok_str = "✔ 成功" if entry.get("success") else "✘ 失敗"
            vals = [
                str(entry.get("time", "")),
                str(entry.get("game_name", "")),
                dur_str,
                ok_str,
                str(entry.get("summary", "")),
            ]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if c in (1, 2, 3):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.run_table.setItem(r, c, item)
