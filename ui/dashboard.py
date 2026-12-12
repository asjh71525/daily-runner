"""總覽控制台頁面：執行 run.bat、查看各遊戲進度卡片與即時日誌"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    FluentIcon as FIF,
    HeaderCardWidget,
    InfoBadge,
    PlainTextEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    StrongBodyLabel,
    SwitchButton,
    TitleLabel,
)

import hoyolab_client
import notifier
from paths import ROOT
import tracker


def _rounded_pixmap(path: str | None, size: int = 48) -> QPixmap:
    pm = QPixmap(path) if path and Path(path).exists() else QPixmap()
    if pm.isNull():
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.darkGray)
        return pm
    scaled = pm.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    clip = QPainterPath()
    clip.addRoundedRect(0, 0, size, size, 10, 10)
    painter.setClipPath(clip)
    painter.drawPixmap(0, 0, scaled)
    painter.end()
    return out


class _MetricTile(QFrame):
    def __init__(self, title: str, show_bar: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(
            "_MetricTile { border: 1px solid rgba(128, 128, 128, 0.22); border-radius: 8px; background: rgba(128, 128, 128, 0.06); }"
        )
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(3)
        self.title_lbl = CaptionLabel(title, self)
        self.value_lbl = StrongBodyLabel("--", self)
        self.sub_lbl = CaptionLabel("", self)
        v.addWidget(self.title_lbl)
        v.addWidget(self.value_lbl)
        self.bar: ProgressBar | None = None
        if show_bar:
            self.bar = ProgressBar(self)
            self.bar.setRange(0, 100)
            self.bar.setFixedHeight(4)
            v.addWidget(self.bar)
        v.addWidget(self.sub_lbl)

    def set_data(self, value: str, sub: str = "", pct: int | None = None) -> None:
        self.value_lbl.setText(value)
        self.sub_lbl.setText(sub)
        self.sub_lbl.setVisible(bool(sub))
        if self.bar is not None:
            if pct is None:
                self.bar.setVisible(False)
            else:
                self.bar.setVisible(True)
                self.bar.setValue(max(0, min(100, int(pct))))


class GameStatusCard(CardWidget):
    run_single_clicked = Signal(str)
    open_tasks_clicked = Signal(str)
    enabled_toggled = Signal(str, bool)
    option_toggled = Signal(str, str, bool)

    def __init__(self, game_cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.game_id = game_cfg["id"]
        self._updating_switch = False
        self._live_mode = (
            "hoyolab" if self.game_id in ("zzz", "hsr") else ("skport" if self.game_id == "ef" else "")
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # 頂部：圖示 + 名稱 + 狀態徽章 + 啟用開關
        top = QHBoxLayout()
        top.setSpacing(12)

        self.icon_label = BodyLabel(self)
        self.icon_label.setFixedSize(48, 48)
        self.icon_label.setPixmap(_rounded_pixmap(game_cfg.get("icon"), 48))
        top.addWidget(self.icon_label)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.name_label = StrongBodyLabel(game_cfg["name"], self)
        if game_cfg.get("runner") == "maa" or "maa" in game_cfg:
            hint_text = f"MaaEnd：{(game_cfg.get('maa') or {}).get('instance_name', '全套日常')}"
        elif game_cfg.get("runner") == "od" or "od" in game_cfg:
            ltype = (game_cfg.get("launch") or {}).get("type", "od")
            hint_text = "OneDragon：一條龍（Epic 啟動）" if ltype == "epic" else "OneDragon：一條龍"
        elif game_cfg.get("runner") == "m7a" or "m7a" in game_cfg:
            hint_text = f"三月七小助手：{(game_cfg.get('m7a') or {}).get('task', 'main')}"
        else:
            hint_text = f"ok 任務：{(game_cfg.get('ok') or {}).get('task', '-')}"
        self.task_hint = CaptionLabel(hint_text, self)
        title_col.addWidget(self.name_label)
        title_col.addWidget(self.task_hint)
        top.addLayout(title_col)
        top.addStretch(1)

        self.badge_holder = QHBoxLayout()
        self.status_badge = InfoBadge.warning("今日未完成", self)
        self.badge_holder.addWidget(self.status_badge)
        top.addLayout(self.badge_holder)

        self.enable_switch = SwitchButton("啟用", self)
        self.enable_switch.setChecked(bool(game_cfg.get("enabled", True)))
        self.enable_switch.checkedChanged.connect(self._on_switch_changed)
        top.addWidget(self.enable_switch)
        layout.addLayout(top)

        # 預設每日/每週進度區塊
        self.default_body = QWidget(self)
        db_layout = QVBoxLayout(self.default_body)
        db_layout.setContentsMargins(0, 0, 0, 0)
        db_layout.setSpacing(8)

        d_row = QHBoxLayout()
        self.daily_label = BodyLabel("每日任務  0 / 0", self.default_body)
        self.daily_pct_label = CaptionLabel("0%", self.default_body)
        d_row.addWidget(self.daily_label)
        d_row.addStretch(1)
        d_row.addWidget(self.daily_pct_label)
        db_layout.addLayout(d_row)

        self.daily_bar = ProgressBar(self.default_body)
        self.daily_bar.setRange(0, 100)
        db_layout.addWidget(self.daily_bar)

        w_row = QHBoxLayout()
        self.weekly_label = BodyLabel("每週任務  0 / 0", self.default_body)
        self.weekly_pct_label = CaptionLabel("0%", self.default_body)
        w_row.addWidget(self.weekly_label)
        w_row.addStretch(1)
        w_row.addWidget(self.weekly_pct_label)
        db_layout.addLayout(w_row)

        self.weekly_bar = ProgressBar(self.default_body)
        self.weekly_bar.setRange(0, 100)
        db_layout.addWidget(self.weekly_bar)
        layout.addWidget(self.default_body)

        # HoYoLAB 即時資訊區塊（絕區零 / 星穹鐵道替代顯示）
        self.hoyolab_body = QWidget(self)
        hb_layout = QVBoxLayout(self.hoyolab_body)
        hb_layout.setContentsMargins(0, 0, 0, 0)
        hb_layout.setSpacing(8)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.tiles: dict[str, _MetricTile] = {}
        if self.game_id == "zzz":
            specs = [
                ("energy", "電量", True),
                ("engagement", "每日活躍度", True),
                ("deadly_assault", "危局強襲戰", False),
                ("shiyu_defense", "式輿防衛戰", False),
            ]
        else:
            specs = [
                ("stamina", "開拓力", True),
                ("daily_training", "每日實訓", True),
                ("echo_of_war", "歷戰餘響", False),
                ("rogue_score", "週期積分", True),
            ]
        for i, (key, title, show_bar) in enumerate(specs):
            tile = _MetricTile(title, show_bar=show_bar, parent=self.hoyolab_body)
            self.tiles[key] = tile
            grid.addWidget(tile, i // 2, i % 2)
        hb_layout.addLayout(grid)

        if self.game_id == "zzz":
            bc_tile = _MetricTile("每週委託", show_bar=True, parent=self.hoyolab_body)
            self.tiles["bounty_commission"] = bc_tile
            hb_layout.addWidget(bc_tile)
        elif self.game_id == "hsr":
            eg_row = QHBoxLayout()
            eg_row.setSpacing(8)
            for key, title in (
                ("memory_of_chaos", "忘卻之庭"),
                ("pure_fiction", "虛構敘事"),
                ("apocalyptic_shadow", "末日幻影"),
            ):
                tile = _MetricTile(title, show_bar=False, parent=self.hoyolab_body)
                self.tiles[key] = tile
                eg_row.addWidget(tile)
            hb_layout.addLayout(eg_row)

        self.hoyolab_footer = CaptionLabel("尚未連線 HoYoLAB（請至「通知與設定」登入）", self.hoyolab_body)
        hb_layout.addWidget(self.hoyolab_footer)
        layout.addWidget(self.hoyolab_body)

        # SKPORT 即時資訊區塊（終末地替代顯示）
        self.skport_body = QWidget(self)
        sb_layout = QVBoxLayout(self.skport_body)
        sb_layout.setContentsMargins(0, 0, 0, 0)
        sb_layout.setSpacing(8)

        s_grid = QGridLayout()
        s_grid.setSpacing(8)
        self.skport_tiles: dict[str, _MetricTile] = {}
        for i, (key, title, show_bar) in enumerate(
            (
                ("stamina", "理智", True),
                ("daily_mission", "每日活躍度", True),
                ("bp_system", "通行證等級", True),
                ("role", "角色資訊", False),
            )
        ):
            tile = _MetricTile(title, show_bar=show_bar, parent=self.skport_body)
            self.skport_tiles[key] = tile
            s_grid.addWidget(tile, i // 2, i % 2)
        sb_layout.addLayout(s_grid)

        self.skport_footer = CaptionLabel("尚未連線 SKPORT（請至「通知與設定」登入）", self.skport_body)
        sb_layout.addWidget(self.skport_footer)
        layout.addWidget(self.skport_body)

        self.default_body.setVisible(self._live_mode == "")
        self.hoyolab_body.setVisible(self._live_mode == "hoyolab")
        self.skport_body.setVisible(self._live_mode == "skport")

        self.auto_pilgrimage_chk: CheckBox | None = None
        if self.game_id == "nte":
            self.auto_pilgrimage_chk = CheckBox("異象巡禮未滿時自動執行", self)
            self.auto_pilgrimage_chk.setChecked(bool(game_cfg.get("auto_pilgrimage", False)))
            self.auto_pilgrimage_chk.stateChanged.connect(self._on_auto_pilgrimage_changed)
            layout.addWidget(self.auto_pilgrimage_chk)

        # 底部操作按鈕
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.run_btn = PrimaryPushButton(FIF.PLAY, "單獨執行", self)
        self.run_btn.clicked.connect(lambda: self.run_single_clicked.emit(self.game_id))
        self.tasks_btn = PushButton(FIF.CHECKBOX, "任務清單", self)
        self.tasks_btn.clicked.connect(lambda: self.open_tasks_clicked.emit(self.game_id))
        btn_row.addWidget(self.run_btn)
        btn_row.addWidget(self.tasks_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

    def _on_switch_changed(self, checked: bool) -> None:
        if not self._updating_switch:
            self.enabled_toggled.emit(self.game_id, checked)

    def _on_auto_pilgrimage_changed(self) -> None:
        if not self._updating_switch and self.auto_pilgrimage_chk is not None:
            self.option_toggled.emit(
                self.game_id, "auto_pilgrimage", self.auto_pilgrimage_chk.isChecked()
            )

    def set_running(self, running: bool) -> None:
        self.run_btn.setEnabled(not running)
        self.enable_switch.setEnabled(not running)
        if self.auto_pilgrimage_chk is not None:
            self.auto_pilgrimage_chk.setEnabled(not running)

    def _update_hoyolab_tiles(self, hoyolab_cache: dict[str, Any] | None) -> bool | None:
        cache = hoyolab_cache or {}
        gdata = cache.get(self.game_id) if isinstance(cache, dict) else None
        updated_at = str(cache.get("updated_at") or "")
        hhmm = updated_at[11:16] if len(updated_at) >= 16 else updated_at

        if not gdata or (gdata.get("error") and len(gdata) == 1):
            for key, tile in self.tiles.items():
                if key in ("deadly_assault", "shiyu_defense", "memory_of_chaos", "pure_fiction", "apocalyptic_shadow"):
                    tile.set_data("--", hoyolab_client.get_endgame_remaining(key), None)
                else:
                    tile.set_data("--", "讀取失敗" if gdata else "未連線", 0 if tile.bar is not None else None)
            if gdata and gdata.get("error"):
                self.hoyolab_footer.setText(f"HoYoLAB：{gdata['error']}")
            else:
                err = str(cache.get("error") or "")
                self.hoyolab_footer.setText(
                    f"HoYoLAB 連線錯誤：{err[:50]}" if err else "尚未連線 HoYoLAB（請至「通知與設定」登入）"
                )
            return None

        daily_done: bool | None = None
        if self.game_id == "zzz":
            en = gdata.get("energy") or {}
            if en:
                cur, mx = int(en.get("current", 0)), max(1, int(en.get("max", 240)))
                self.tiles["energy"].set_data(
                    f"{cur} / {mx}",
                    f"恢復：{en.get('restore_text', '已滿')}",
                    round(cur * 100 / mx),
                )
            else:
                self.tiles["energy"].set_data("--", "", 0)

            eng = gdata.get("engagement") or {}
            if eng:
                cur, mx = int(eng.get("current", 0)), max(1, int(eng.get("max", 400)))
                daily_done = cur >= mx
                self.tiles["engagement"].set_data(
                    f"{cur} / {mx}",
                    "今日已達標" if daily_done else f"尚差 {mx - cur}",
                    round(cur * 100 / mx),
                )
            else:
                self.tiles["engagement"].set_data("--", "", 0)

            da = gdata.get("deadly_assault") or {}
            da_rem = hoyolab_client.get_endgame_remaining("deadly_assault", da.get("end_time"))
            da_sub = "｜".join(p for p in (str(da.get("subtext") or ""), da_rem) if p)
            self.tiles["deadly_assault"].set_data(str(da.get("text") or "--"), da_sub)

            sd = gdata.get("shiyu_defense") or {}
            sd_rem = hoyolab_client.get_endgame_remaining("shiyu_defense", sd.get("end_time"))
            sd_sub = "｜".join(p for p in (str(sd.get("subtext") or ""), sd_rem) if p)
            self.tiles["shiyu_defense"].set_data(str(sd.get("text") or "--"), sd_sub)

            bc = gdata.get("bounty_commission") or {}
            if bc and int(bc.get("max") or 0) > 0:
                cur, mx = int(bc.get("current", 0)), int(bc.get("max", 8000))
                self.tiles["bounty_commission"].set_data(
                    f"{cur} / {mx}",
                    "本週已滿" if cur >= mx else f"進度 {round(cur * 100 / mx)}%",
                    round(cur * 100 / mx),
                )
            else:
                self.tiles["bounty_commission"].set_data("--", "", 0)
        else:
            st = gdata.get("stamina") or {}
            if st:
                cur, mx = int(st.get("current", 0)), max(1, int(st.get("max", 300)))
                res = int(st.get("reserve", 0))
                sub = f"恢復：{st.get('restore_text', '已滿')}"
                if res > 0:
                    sub += f"｜後備 {res}"
                self.tiles["stamina"].set_data(f"{cur} / {mx}", sub, round(cur * 100 / mx))
            else:
                self.tiles["stamina"].set_data("--", "", 0)

            dt = gdata.get("daily_training") or {}
            if dt:
                cur, mx = int(dt.get("current", 0)), max(1, int(dt.get("max", 500)))
                daily_done = cur >= mx
                self.tiles["daily_training"].set_data(
                    f"{cur} / {mx}",
                    "今日已達標" if daily_done else f"尚差 {mx - cur}",
                    round(cur * 100 / mx),
                )
            else:
                self.tiles["daily_training"].set_data("--", "", 0)

            ew = gdata.get("echo_of_war") or {}
            if ew:
                rem, tot = int(ew.get("remaining", 0)), int(ew.get("total", 3))
                self.tiles["echo_of_war"].set_data(
                    f"剩餘 {rem} / {tot}",
                    f"本週已完成 {int(ew.get('used', max(0, tot - rem)))} 次",
                )
            else:
                self.tiles["echo_of_war"].set_data("--", "")

            rs = gdata.get("rogue_score") or {}
            if rs:
                cur, mx = int(rs.get("current", 0)), max(1, int(rs.get("max", 14000)))
                self.tiles["rogue_score"].set_data(
                    f"{cur:,} / {mx:,}",
                    "本週已滿" if cur >= mx else f"進度 {round(cur * 100 / mx)}%",
                    round(cur * 100 / mx),
                )
            else:
                self.tiles["rogue_score"].set_data("--", "", 0)

            for key in ("memory_of_chaos", "pure_fiction", "apocalyptic_shadow"):
                eg = gdata.get(key) or {}
                rem = hoyolab_client.get_endgame_remaining(key, eg.get("end_time"))
                self.tiles[key].set_data(str(eg.get("text") or "--"), rem)

        acc = (cache.get("accounts") or {}).get(self.game_id) or {}
        uid_str = f"UID {acc['uid']}｜" if acc.get("uid") else ""
        if cache.get("ok") is False and cache.get("error"):
            self.hoyolab_footer.setText(f"{uid_str}更新失敗：{str(cache['error'])[:36]}（顯示上次快取 {hhmm}）")
        elif hhmm:
            self.hoyolab_footer.setText(f"{uid_str}HoYoLAB 更新：{hhmm}")
        else:
            self.hoyolab_footer.setText(f"{uid_str}HoYoLAB 已連線")
        return daily_done

    def _update_skport_tiles(self, skport_cache: dict[str, Any] | None) -> bool | None:
        cache = skport_cache or {}
        updated_at = str(cache.get("updated_at") or "")
        hhmm = updated_at[11:16] if len(updated_at) >= 16 else updated_at

        if not cache or not cache.get("stamina"):
            for tile in self.skport_tiles.values():
                tile.set_data("--", "未連線", 0 if tile.bar is not None else None)
            err = str(cache.get("error") or "")
            self.skport_footer.setText(
                f"SKPORT 連線錯誤：{err[:50]}" if err else "尚未連線 SKPORT（請至「通知與設定」登入）"
            )
            return None

        st = cache.get("stamina") or {}
        cur, mx = int(st.get("current", 0)), max(1, int(st.get("max", 240)))
        self.skport_tiles["stamina"].set_data(
            f"{cur} / {mx}",
            f"恢復：{st.get('restore_text', '已滿')}",
            round(cur * 100 / mx),
        )

        dm = cache.get("daily_mission") or {}
        daily_done: bool | None = None
        if dm and int(dm.get("max", 0)) > 0:
            d_cur, d_mx = int(dm.get("current", 0)), max(1, int(dm.get("max", 100)))
            daily_done = d_cur >= d_mx
            self.skport_tiles["daily_mission"].set_data(
                f"{d_cur} / {d_mx}",
                "今日已達標" if daily_done else f"尚差 {d_mx - d_cur}",
                round(d_cur * 100 / d_mx),
            )
        else:
            self.skport_tiles["daily_mission"].set_data("--", "", 0)

        bp = cache.get("bp_system") or {}
        if bp and int(bp.get("max", 0)) > 0:
            b_cur, b_mx = int(bp.get("current", 0)), max(1, int(bp.get("max", 60)))
            self.skport_tiles["bp_system"].set_data(
                f"Lv.{b_cur} / {b_mx}",
                f"進度 {round(b_cur * 100 / b_mx)}%",
                round(b_cur * 100 / b_mx),
            )
        else:
            self.skport_tiles["bp_system"].set_data("--", "", 0)

        role = cache.get("role") or {}
        nick = str(role.get("nickname") or role.get("role_id") or "--")
        lvl = int(role.get("level") or 0)
        srv = str(role.get("server_name") or "")
        sub_parts = [p for p in (f"Lv.{lvl}" if lvl > 0 else "", srv) if p]
        self.skport_tiles["role"].set_data(nick, "｜".join(sub_parts))

        if cache.get("ok") is False and cache.get("error"):
            self.skport_footer.setText(f"SKPORT 更新失敗：{str(cache['error'])[:36]}（快取 {hhmm}）")
        elif hhmm:
            self.skport_footer.setText(f"SKPORT 更新：{hhmm}")
        else:
            self.skport_footer.setText("SKPORT 已連線")
        return daily_done

    def update_state(
        self,
        game_cfg: dict[str, Any],
        progress_data: dict[str, Any],
        reset_hour: int,
        hoyolab_cache: dict[str, Any] | None = None,
        skport_cache: dict[str, Any] | None = None,
    ) -> bool:
        self._updating_switch = True
        enabled = bool(game_cfg.get("enabled", True))
        self.enable_switch.setChecked(enabled)
        if self.auto_pilgrimage_chk is not None:
            self.auto_pilgrimage_chk.setChecked(bool(game_cfg.get("auto_pilgrimage", False)))
        self._updating_switch = False

        if game_cfg.get("runner") == "maa" or "maa" in game_cfg:
            hint_text = f"MaaEnd：{(game_cfg.get('maa') or {}).get('instance_name', '全套日常')}"
        elif game_cfg.get("runner") == "od" or "od" in game_cfg:
            ltype = (game_cfg.get("launch") or {}).get("type", "od")
            hint_text = "OneDragon：一條龍（Epic 啟動）" if ltype == "epic" else "OneDragon：一條龍"
        elif game_cfg.get("runner") == "m7a" or "m7a" in game_cfg:
            hint_text = f"三月七小助手：{(game_cfg.get('m7a') or {}).get('task', 'main')}"
        else:
            hint_text = f"ok 任務：{(game_cfg.get('ok') or {}).get('task', '-')}"
        self.task_hint.setText(hint_text)
        self.icon_label.setPixmap(_rounded_pixmap(game_cfg.get("icon"), 48))

        d_done, d_total, d_pct, _, w_done, w_total, w_pct, _ = (
            tracker.get_game_progress_summary(
                game_cfg, reset_hour=reset_hour, progress_data=progress_data
            )
        )
        tracker_done = d_total > 0 and d_done >= d_total

        if self._live_mode == "hoyolab":
            hoyo_done = self._update_hoyolab_tiles(hoyolab_cache)
            is_done = hoyo_done if hoyo_done is not None else tracker_done
        elif self._live_mode == "skport":
            skp_done = self._update_skport_tiles(skport_cache)
            is_done = skp_done if skp_done is not None else tracker_done
        else:
            self.daily_label.setText(f"每日任務  {d_done} / {d_total}")
            self.daily_pct_label.setText(f"{d_pct}%")
            self.daily_bar.setValue(d_pct)

            show_weekly = bool(game_cfg.get("has_weekly", True))
            self.weekly_label.setVisible(show_weekly)
            self.weekly_pct_label.setVisible(show_weekly)
            self.weekly_bar.setVisible(show_weekly)
            if show_weekly:
                self.weekly_label.setText(f"每週任務  {w_done} / {w_total}")
                self.weekly_pct_label.setText(f"{w_pct}%")
                self.weekly_bar.setValue(w_pct)
            is_done = tracker_done

        # 替換狀態徽章
        self.badge_holder.removeWidget(self.status_badge)
        self.status_badge.deleteLater()
        if not enabled:
            self.status_badge = InfoBadge.attension("已停用", self)
        elif is_done:
            self.status_badge = InfoBadge.success("今日已完成", self)
        else:
            self.status_badge = InfoBadge.warning("今日未完成", self)
        self.badge_holder.addWidget(self.status_badge)
        return enabled and is_done


class DashboardInterface(ScrollArea):
    run_all_requested = Signal()
    run_single_requested = Signal(str)
    stop_requested = Signal()
    sync_requested = Signal()
    open_tasks_requested = Signal(str)
    game_enabled_changed = Signal(str, bool)
    game_option_changed = Signal(str, str, bool)
    hoyolab_refresh_requested = Signal()
    child_mode_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dashboardInterface")
        self.setWidgetResizable(True)
        self.enableTransparentBackground()

        self.container = QWidget(self)
        self.setWidget(self.container)
        self.root_layout = QVBoxLayout(self.container)
        self.root_layout.setContentsMargins(28, 24, 28, 24)
        self.root_layout.setSpacing(16)

        # 標題區
        header_row = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        self.title_label = TitleLabel("手遊日活管家", self.container)
        self.cycle_subtitle = CaptionLabel("", self.container)
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.cycle_subtitle)
        header_row.addLayout(title_col)
        header_row.addStretch(1)

        self.run_badge_holder = QHBoxLayout()
        self.run_badge = InfoBadge.info("待機中", self.container)
        self.run_badge_holder.addWidget(self.run_badge)
        header_row.addLayout(self.run_badge_holder)
        self.root_layout.addLayout(header_row)

        # 頂部執行控制台 Card
        self.action_card = CardWidget(self.container)
        ac_layout = QVBoxLayout(self.action_card)
        ac_layout.setContentsMargins(20, 16, 20, 16)
        ac_layout.setSpacing(10)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.run_all_btn = PrimaryPushButton(FIF.PLAY, "執行 run.bat（一鍵跑全部啟用遊戲）", self.action_card)
        self.run_all_btn.clicked.connect(self.run_all_requested.emit)
        self.stop_btn = PushButton(FIF.CLOSE, "強制停止", self.action_card)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_requested.emit)
        self.sync_btn = PushButton(FIF.SYNC, "重新同步執行紀錄", self.action_card)
        self.sync_btn.clicked.connect(self.sync_requested.emit)
        self.hoyolab_btn = PushButton(FIF.GLOBE, "更新即時資訊", self.action_card)
        self.hoyolab_btn.clicked.connect(self.hoyolab_refresh_requested.emit)
        self.logs_btn = PushButton(FIF.FOLDER, "開啟 logs 資料夾", self.action_card)
        self.logs_btn.clicked.connect(self._open_logs_folder)

        self._updating_child_chk = False
        self.child_mode_chk = CheckBox("子畫面背景執行", self.action_card)
        self.child_mode_chk.stateChanged.connect(self._on_child_mode_chk)

        btn_row.addWidget(self.run_all_btn)
        btn_row.addWidget(self.stop_btn)
        btn_row.addWidget(self.sync_btn)
        btn_row.addWidget(self.hoyolab_btn)
        btn_row.addWidget(self.logs_btn)
        btn_row.addWidget(self.child_mode_chk)
        btn_row.addStretch(1)
        ac_layout.addLayout(btn_row)

        self.summary_caption = CaptionLabel("", self.action_card)
        ac_layout.addWidget(self.summary_caption)
        self.root_layout.addWidget(self.action_card)

        # 遊戲卡片列表容器（2 欄格線排版）
        self.cards_layout = QGridLayout()
        self.cards_layout.setSpacing(14)
        self.root_layout.addLayout(self.cards_layout)
        self.game_cards: dict[str, GameStatusCard] = {}

        # 即時日誌輸出
        self.console_card = HeaderCardWidget("即時執行輸出 (run.bat)", self.container)
        c_layout = QVBoxLayout()
        c_layout.setSpacing(8)
        self.console = PlainTextEdit(self.console_card)
        self.console.setReadOnly(True)
        self.console.setMinimumHeight(210)
        font = QFont("Consolas", 9)
        self.console.setFont(font)
        c_layout.addWidget(self.console)

        c_bar = QHBoxLayout()
        c_bar.addStretch(1)
        self.clear_console_btn = PushButton(FIF.DELETE, "清空畫面", self.console_card)
        self.clear_console_btn.clicked.connect(self.console.clear)
        c_bar.addWidget(self.clear_console_btn)
        c_layout.addLayout(c_bar)
        self.console_card.viewLayout.addLayout(c_layout)
        self.root_layout.addWidget(self.console_card)

        self.root_layout.addStretch(1)

    def set_child_mode(self, enabled: bool) -> None:
        self._updating_child_chk = True
        self.child_mode_chk.setChecked(bool(enabled))
        self._updating_child_chk = False

    def _on_child_mode_chk(self) -> None:
        if not self._updating_child_chk:
            self.child_mode_changed.emit(self.child_mode_chk.isChecked())

    def _open_logs_folder(self) -> None:
        log_dir = ROOT / "logs"
        log_dir.mkdir(exist_ok=True)
        os.startfile(str(log_dir))

    def append_log(self, text: str) -> None:
        cursor = self.console.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(text)
        self.console.setTextCursor(cursor)
        self.console.ensureCursorVisible()

    def set_running_state(self, running: bool) -> None:
        self.run_all_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        for card in self.game_cards.values():
            card.set_running(running)

        self.run_badge_holder.removeWidget(self.run_badge)
        self.run_badge.deleteLater()
        self.run_badge = (
            InfoBadge.warning("執行中…", self.container)
            if running
            else InfoBadge.info("待機中", self.container)
        )
        self.run_badge_holder.addWidget(self.run_badge)

    def refresh(
        self,
        cfg: dict[str, Any],
        progress_data: dict[str, Any],
        notify_cfg: dict[str, Any] | None = None,
        hoyolab_cache: dict[str, Any] | None = None,
        skport_cache: dict[str, Any] | None = None,
    ) -> None:
        notify_cfg = notify_cfg or notifier.load_notify_config()
        reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
        now = datetime.now()
        day_key = tracker.get_cycle_date(now, reset_hour)
        _, w_start, w_end = tracker.get_cycle_week(now, reset_hour)
        self.cycle_subtitle.setText(
            f"遊戲日：{day_key}（每日 {reset_hour:02d}:00 重置）｜ 本週：{w_start:%m/%d %H:%M} ~ {w_end:%m/%d %H:%M}"
        )

        games = cfg.get("games", [])
        existing_ids = list(self.game_cards.keys())
        new_ids = [g["id"] for g in games]
        if existing_ids != new_ids:
            for card in self.game_cards.values():
                self.cards_layout.removeWidget(card)
                card.deleteLater()
            self.game_cards.clear()
            for idx, g in enumerate(games):
                card = GameStatusCard(g, self.container)
                card.run_single_clicked.connect(self.run_single_requested.emit)
                card.open_tasks_clicked.connect(self.open_tasks_requested.emit)
                card.enabled_toggled.connect(self.game_enabled_changed.emit)
                card.option_toggled.connect(self.game_option_changed.emit)
                self.cards_layout.addWidget(card, idx // 2, idx % 2)
                self.game_cards[g["id"]] = card

        enabled_count = 0
        done_games = 0
        for g in games:
            card = self.game_cards[g["id"]]
            is_done = card.update_state(
                g,
                progress_data,
                reset_hour,
                hoyolab_cache=hoyolab_cache,
                skport_cache=skport_cache,
            )
            if g.get("enabled", True):
                enabled_count += 1
                if is_done:
                    done_games += 1

        notify_status = (
            f"每日 {notify_cfg.get('notify_time', '23:00')} 提醒已開啟"
            if notify_cfg.get("enabled", True)
            else "每日提醒已停用"
        )
        channels = []
        if notify_cfg.get("windows_toast", True):
            channels.append("Windows 通知")
        if notify_cfg.get("email_enabled", False):
            channels.append("Email")
        ch_str = " + ".join(channels) if channels else "無通知管道"
        self.summary_caption.setText(
            f"今日已完成 {done_games} / {enabled_count} 款啟用遊戲 ｜ {notify_status}（{ch_str}）"
        )
