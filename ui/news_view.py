"""遊戲情報頁面：版本、前瞻、活動和卡池期限、兌換碼、官方公告（資料見 game_news.py）"""
from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    FluentIcon as FIF,
    HyperlinkButton,
    InfoBar,
    InfoBarPosition,
    ProgressBar,
    PushButton,
    ScrollArea,
    SegmentedWidget,
    StrongBodyLabel,
    TitleLabel,
    TransparentToolButton,
)

import game_news
from ui.dashboard import _rounded_pixmap

ALL = "all"


class _FetchWorker(QThread):
    done = Signal(dict)

    def __init__(self, force: bool, parent: QWidget | None = None):
        super().__init__(parent)
        self.force = force

    def run(self) -> None:
        try:
            self.done.emit(game_news.refresh(force=self.force))
        except Exception as exc:   # 例如 data 資料夾不能寫
            self.done.emit({**game_news.load_cache(), "failed": str(exc)})


def _plain(label, wrap: bool = True):
    """公告是網路來的文字，只當純文字顯示"""
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    return label


def _clear(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()
        elif item.layout():
            _clear(item.layout())


class GameNewsInterface(ScrollArea):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("gameNewsInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()
        self._games: list[dict[str, Any]] = []
        self._cache: dict[str, Any] = game_news.load_cache()
        self._worker: _FetchWorker | None = None
        self._selected = ALL

        self.container = QWidget(self)
        self.setWidget(self.container)
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)

        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(TitleLabel("遊戲情報", self.container))
        self.note = CaptionLabel("", self.container)
        col.addWidget(self.note)
        head.addLayout(col)
        head.addStretch(1)
        self.refresh_btn = PushButton(FIF.SYNC, "重新讀取", self.container)
        self.refresh_btn.clicked.connect(lambda: self.fetch(True))
        head.addWidget(self.refresh_btn)
        layout.addLayout(head)

        self.tabs = SegmentedWidget(self.container)
        self.tabs.currentItemChanged.connect(self._on_tab)
        layout.addWidget(self.tabs, 0, Qt.AlignmentFlag.AlignLeft)
        self.body = QVBoxLayout()
        self.body.setSpacing(12)
        layout.addLayout(self.body)
        layout.addStretch(1)

        # 每十分鐘重畫倒數；資料超過三小時才會真的上網重讀
        self._timer = QTimer(self)
        self._timer.setInterval(600_000)
        self._timer.timeout.connect(lambda: self.fetch(False))
        self._timer.start()

    # ------------------------------------------------------------ 資料
    def refresh(self, cfg: dict[str, Any]) -> None:
        games = [g for g in cfg.get("games", []) if g.get("enabled", True) and g["id"] in game_news.FETCHERS]
        if self._games and games == self._games:   # 主視窗常常重整，沒變就不重畫（會打斷正在按的按鈕）
            return
        if [g["id"] for g in games] != [g["id"] for g in self._games]:
            self._games = games
            self.tabs.blockSignals(True)
            self.tabs.clear()
            for key, name in [(ALL, "全部"), *((g["id"], g["name"]) for g in games)]:
                self.tabs.addItem(key, name)
            self._selected = self._selected if self._selected in {g["id"] for g in games} else ALL
            self.tabs.setCurrentItem(self._selected)
            self.tabs.blockSignals(False)
        self._games = games
        self.render()

    def fetch(self, force: bool) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        self.refresh_btn.setEnabled(False)
        self.note.setText("讀取官方公告中…")
        self._worker = _FetchWorker(force, self)
        self._worker.done.connect(lambda cache: self._on_fetched(cache, force))
        self._worker.start()

    def _on_fetched(self, cache: dict[str, Any], force: bool) -> None:
        self._cache = cache
        self.refresh_btn.setEnabled(True)
        self.render()
        failed = [g["name"] for g in self._games if (cache["games"].get(g["id"]) or {"error": "x"})["error"]]
        if force and (failed or cache.get("failed")):
            InfoBar.warning("有些沒讀到", "、".join(failed) + "：先顯示上次的內容，等一下再試。" if failed else cache["failed"],
                            position=InfoBarPosition.TOP_RIGHT, duration=4500, parent=self.window())

    def shutdown(self) -> None:
        self._timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(20_000)   # 讀到一半就結束會讓程式當掉

    def _on_tab(self, key: str) -> None:
        self._selected = key
        self.render()
        self.verticalScrollBar().setValue(0)

    # ------------------------------------------------------------ 畫面
    def render(self) -> None:   # noqa: A003
        now = time.time()
        _clear(self.body)
        games = [(g, self._cache["games"][g["id"]]) for g in self._games if g["id"] in self._cache["games"]]
        updated = float(self._cache.get("updated") or 0)
        self.note.setText(f"來自各遊戲官方公告，{game_news.when_text(updated, now)} 更新，每 3 小時重讀。時間是亞洲服（UTC+8）。"
                          if games else "還沒有資料，按「重新讀取」。" if self._games
                          else "目前沒有啟用的遊戲，請先到「總覽與執行」打開要玩的遊戲。")
        if self._selected == ALL:
            self._render_all(games, now)
        for g, data in games:
            if g["id"] == self._selected:
                self._render_game(g, data, now)

    def _render_all(self, games: list, now: float) -> None:
        grid = QGridLayout()
        grid.setSpacing(12)
        for i, (g, data) in enumerate(games):
            grid.addWidget(self._summary_card(g, data, now), i // 3, i % 3)
        for c in range(3):
            grid.setColumnStretch(c, 1)
        self.body.addLayout(grid)
        rows = sorted(((e, g) for g, d in games for e in d["items"] if e["end"] and e["start"] <= now < e["end"]), key=lambda x: x[0]["end"])
        self._event_card("最快結束的", [(e, g["name"]) for e, g in rows[:12]], now, "目前沒有知道期限的活動")
        codes = [(g, c) for g, d in games for c in d["codes"][:4]]
        self._code_card(codes, "最新兌換碼")

    def _summary_card(self, g: dict, data: dict, now: float) -> CardWidget:
        card = CardWidget(self.container)
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        card.clicked.connect(lambda gid=g["id"]: self.tabs.setCurrentItem(gid))
        row = QHBoxLayout(card)
        row.setContentsMargins(14, 12, 14, 12)
        row.setSpacing(12)
        icon = BodyLabel(card)
        icon.setFixedSize(44, 44)
        icon.setPixmap(_rounded_pixmap(g.get("icon"), 44))
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(StrongBodyLabel(g["name"], card))
        for text in self._facts(data, now):
            col.addWidget(_plain(CaptionLabel(text, card)))
        col.addStretch(1)
        row.addLayout(col, 1)
        return card

    @staticmethod
    def _facts(data: dict, now: float) -> list[str]:
        v, out = data["version"], []
        if v.get("name"):
            out.append(f"版本 {v['name']}")
        if data["live"]:
            out.append(f"前瞻直播：{game_news.when_text(data['live']['start'], now)}")
        if v.get("until"):
            out.append(f"下次更新：{game_news.when_text(v['until'], now)}（{game_news.left_text(v['until'], now)}）" + (f" {v['next_name']}" if v.get("next_name") else ""))
        elif v:
            out.append("下次更新：官方還沒公布")
        running = sum(e["start"] <= now for e in data["items"])
        out.append(f"進行中 {running} 個" + (f"，兌換碼 {len(data['codes'])} 個" if data["codes"] else ""))
        if data["error"]:
            out.append("這次沒讀到，顯示的是上次的內容")
        return out

    def _render_game(self, g: dict, data: dict, now: float) -> None:
        self.body.addWidget(self._summary_card(g, data, now))
        items = data["items"]
        started = [e for e in items if e["start"] <= now]
        self._event_card("進行中的活動", [(e, "") for e in started if e["kind"] == "event"], now, "沒有找到限時活動")
        if pools := [(e, "") for e in started if e["kind"] == "gacha"]:
            self._event_card("卡池", pools, now, "")
        if later := [(e, "") for e in items if e["start"] > now]:
            self._event_card("即將開始", sorted(later, key=lambda x: x[0]["start"]), now, "")
        if data["codes"]:
            self._code_card([(g, c) for c in data["codes"]], "兌換碼")
        self._news_card(g, data["news"], now)

    def _card(self, title: str) -> QVBoxLayout:
        card = CardWidget(self.container)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        layout.addWidget(StrongBodyLabel(title, card))
        self.body.addWidget(card)
        return layout

    def _event_card(self, title: str, rows: list, now: float, empty: str) -> None:
        layout = self._card(title)
        if not rows:
            layout.addWidget(CaptionLabel(empty, self.container))
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        for r, (e, name) in enumerate(rows):
            grid.addWidget(_plain(CaptionLabel(name, self.container), False), r, 0)
            grid.addWidget(_plain(BodyLabel(("卡池：" if name and e["kind"] == "gacha" else "") + e["title"], self.container)), r, 1)
            bar = ProgressBar(self.container)
            bar.setFixedWidth(90)
            if e["end"] and e["start"] <= now:
                bar.setValue(round(100 * (now - e["start"]) / max(1, e["end"] - e["start"])))
                left = game_news.left_text(e["end"], now)
            else:
                bar.hide()
                left = "到下次更新" if e["start"] <= now else f"{game_news.when_text(e['start'], now)} 開始"
            grid.addWidget(bar, r, 2)
            left_label = BodyLabel(left, self.container)
            if e["end"] and e["start"] <= now and e["end"] - now < 3 * game_news.DAY:
                left_label.setTextColor("#c42b1c", "#ff99a4")
            grid.addWidget(left_label, r, 3)
            grid.addWidget(CaptionLabel(f"到 {game_news.when_text(e['end'], now)}" if e["end"] else "", self.container), r, 4)
            grid.addWidget(self._open_button(e["url"], "看官方公告"), r, 5)
        layout.addLayout(grid)

    def _open_button(self, url: str, tip: str) -> TransparentToolButton:
        b = TransparentToolButton(FIF.LINK, self.container)
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.clicked.connect(lambda: self._open(url))
        return b

    def _code_card(self, rows: list, title: str) -> None:
        if not rows:
            return
        layout = self._card(title)
        layout.addWidget(CaptionLabel("絕區零、星鐵的碼來自玩家社群整理（hoyo-codes），可能已經過期。領過的勾起來，桌寵就不再提。", self.container))
        claimed = game_news.load_claimed()
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(2, 1)
        for r, (g, c) in enumerate(rows):
            gid, code = g["id"], c["code"]
            grid.addWidget(CaptionLabel(g["name"], self.container), r, 0)
            grid.addWidget(_plain(StrongBodyLabel(code, self.container), False), r, 1)
            grid.addWidget(_plain(CaptionLabel(c["note"], self.container)), r, 2)
            copy = TransparentToolButton(FIF.COPY, self.container)
            copy.setToolTip("複製")
            copy.setAccessibleName(f"複製 {code}")
            copy.clicked.connect(lambda _=False, text=code: self._copy(text))
            grid.addWidget(copy, r, 3)
            if gid in game_news.REDEEM_URL:
                grid.addWidget(self._open_button(game_news.REDEEM_URL[gid].format(code), "打開官方兌換頁"), r, 4)
            box = CheckBox("領過了", self.container)
            box.setChecked(f"{gid}:{code}" in claimed)
            box.toggled.connect(lambda on, a=gid, b=code: game_news.set_claimed(a, b, on))
            grid.addWidget(box, r, 5)
        layout.addLayout(grid)

    def _news_card(self, g: dict, news: list, now: float) -> None:
        layout = self._card("官方近期消息")
        for n in news:
            row = QHBoxLayout()
            row.addWidget(CaptionLabel(time.strftime("%m/%d", time.localtime(n["ts"])), self.container))
            row.addWidget(_plain(BodyLabel(n["title"], self.container)), 1)
            row.addWidget(self._open_button(n["url"], "打開"))
            layout.addLayout(row)
        more = HyperlinkButton(FIF.LINK, game_news.HOME_URL[g["id"]], "到官網看全部", self.container)
        layout.addWidget(more, 0, Qt.AlignmentFlag.AlignLeft)

    def _copy(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        InfoBar.success("已複製", text, position=InfoBarPosition.TOP_RIGHT, duration=1800, parent=self.window())

    @staticmethod
    def _open(url: str) -> None:
        if url.startswith("https://"):
            QDesktopServices.openUrl(QUrl(url))
