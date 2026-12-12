"""每日 / 每週任務進度紀錄與 ok-script 日誌同步引擎"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from paths import ROOT

DATA_DIR = ROOT / "data"
PROGRESS_PATH = DATA_DIR / "progress.json"
LOG_DIR = ROOT / "logs"

_LOCK = threading.RLock()

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,\d+)?\s+(.*)$")
_NTE_SUCCESS_RE = re.compile(r"DailyRoutineTask:info_set success\s+(\[.*\])")
_NTE_PILGRIMAGE_RE = re.compile(r"AnomalyPilgrimage:info_set 本周剩余次数\s+(\d+)")
_DAILY_LOG_START_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})\s+\w+\s+=====\s+(.+?)\s+開始\s+=====$")
_DAILY_LOG_END_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})\s+\w+\s+=====\s+(.+?)\s+(完成|失敗)\s+=====$")


def load_yaml_config() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def save_yaml_config(cfg: dict) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    tmp = ROOT / "config.yaml.tmp"
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=False)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, ROOT / "config.yaml")


# ----------------------------------------------------------------- 週期計算
def get_cycle_date(dt: datetime | None = None, reset_hour: int = 4) -> str:
    """回傳指定時間所屬的遊戲日 key（YYYY-MM-DD），以 reset_hour（預設凌晨 4 點）換日。"""
    now = dt or datetime.now()
    shifted = now - timedelta(hours=reset_hour)
    return shifted.strftime("%Y-%m-%d")


def get_cycle_day_bounds(dt: datetime | None = None, reset_hour: int = 4) -> tuple[str, datetime, datetime]:
    """回傳 (day_key, 當日開始時間, 當日結束時間)。"""
    now = dt or datetime.now()
    shifted = now - timedelta(hours=reset_hour)
    day_start = shifted.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=reset_hour)
    day_end = day_start + timedelta(days=1)
    return shifted.strftime("%Y-%m-%d"), day_start, day_end


def get_cycle_week(dt: datetime | None = None, reset_hour: int = 4) -> tuple[str, datetime, datetime]:
    """回傳 (week_key=該週週一 YYYY-MM-DD, 週一 reset_hour:00, 下週一 reset_hour:00)。"""
    now = dt or datetime.now()
    shifted = now - timedelta(hours=reset_hour)
    monday_shifted = (shifted - timedelta(days=shifted.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start_dt = monday_shifted + timedelta(hours=reset_hour)
    end_dt = start_dt + timedelta(days=7)
    return monday_shifted.strftime("%Y-%m-%d"), start_dt, end_dt


# ----------------------------------------------------------------- 讀寫 progress.json
def _default_progress() -> dict[str, Any]:
    return {
        "daily": {},
        "weekly": {},
        "custom_tasks": {},
        "run_history": [],
        "last_notified_cycle": None,
    }


def load_progress() -> dict[str, Any]:
    with _LOCK:
        if not PROGRESS_PATH.exists():
            return _default_progress()
        try:
            data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return _default_progress()
            for k, v in _default_progress().items():
                data.setdefault(k, v if not isinstance(v, (dict, list)) else type(v)(v))
            return data
        except Exception:
            return _default_progress()


def _prune_progress(data: dict[str, Any], reset_hour: int = 4) -> None:
    now = datetime.now()
    cutoff_day = (now - timedelta(days=60)).strftime("%Y-%m-%d")
    daily = data.get("daily", {})
    for k in list(daily.keys()):
        if k < cutoff_day:
            daily.pop(k, None)

    cutoff_week = (now - timedelta(weeks=16)).strftime("%Y-%m-%d")
    weekly = data.get("weekly", {})
    for k in list(weekly.keys()):
        if k < cutoff_week:
            weekly.pop(k, None)

    history = data.get("run_history", [])
    if len(history) > 100:
        data["run_history"] = history[:100]


def save_progress(data: dict[str, Any], reset_hour: int = 4) -> None:
    with _LOCK:
        DATA_DIR.mkdir(exist_ok=True)
        _prune_progress(data, reset_hour=reset_hour)
        tmp = DATA_DIR / f"progress.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PROGRESS_PATH)


def _scope_key(scope: str, dt: datetime | None, reset_hour: int) -> str:
    if scope == "daily":
        return get_cycle_date(dt, reset_hour)
    if scope == "weekly":
        return get_cycle_week(dt, reset_hour)[0]
    raise ValueError(f"Unknown scope: {scope}")


def _ensure_game_bucket(
    data: dict[str, Any], scope: str, cycle_key: str, game_id: str
) -> dict[str, Any]:
    scope_map = data.setdefault(scope, {})
    cycle_map = scope_map.setdefault(cycle_key, {})
    bucket = cycle_map.setdefault(game_id, {"items": {}, "reset_at": None})
    bucket.setdefault("items", {})
    bucket.setdefault("reset_at", None)
    return bucket


# ----------------------------------------------------------------- 任務清單與統計
def get_merged_tasks(
    game_cfg: dict[str, Any], progress_data: dict[str, Any], scope: str
) -> list[dict[str, Any]]:
    """合併 config.yaml 的預設任務與 progress.json 的自訂任務。"""
    key = "daily_tasks" if scope == "daily" else "weekly_tasks"
    items: list[dict[str, Any]] = []
    for raw in game_cfg.get(key) or []:
        items.append(
            {
                "id": str(raw["id"]),
                "name": str(raw["name"]),
                "target": max(1, int(raw.get("target", 1))),
                "auto_keywords": list(raw.get("auto_keywords") or []),
                "od_apps": list(raw.get("od_apps") or []),
                "m7a_tasks": list(raw.get("m7a_tasks") or []),
                "custom": False,
            }
        )

    custom_map = progress_data.get("custom_tasks", {}).get(game_cfg["id"], {})
    for raw in custom_map.get(scope) or []:
        items.append(
            {
                "id": str(raw["id"]),
                "name": str(raw["name"]),
                "target": max(1, int(raw.get("target", 1))),
                "auto_keywords": [],
                "od_apps": [],
                "m7a_tasks": [],
                "custom": True,
            }
        )
    return items


def _eval_scope_items(
    game_cfg: dict[str, Any],
    progress_data: dict[str, Any],
    scope: str,
    cycle_key: str,
) -> tuple[int, int, int, list[dict[str, Any]]]:
    tasks = get_merged_tasks(game_cfg, progress_data, scope)
    bucket = (
        progress_data.get(scope, {})
        .get(cycle_key, {})
        .get(game_cfg["id"], {})
    )
    saved_items = bucket.get("items", {}) if isinstance(bucket, dict) else {}

    done = 0
    states: list[dict[str, Any]] = []
    for t in tasks:
        rec = saved_items.get(t["id"]) or {}
        target = t["target"]
        count = max(0, min(target, int(rec.get("count", 0))))
        is_done = count >= target
        if is_done:
            done += 1
        states.append(
            {
                "id": t["id"],
                "name": t["name"],
                "target": target,
                "count": count,
                "done": is_done,
                "source": rec.get("source"),
                "updated_at": rec.get("updated_at"),
                "custom": t["custom"],
                "auto_keywords": t["auto_keywords"],
            }
        )

    total = len(tasks)
    pct = int(round((done / total) * 100)) if total else 100
    return done, total, pct, states


def get_game_progress_summary(
    game_cfg: dict[str, Any],
    dt: datetime | None = None,
    reset_hour: int = 4,
    progress_data: dict[str, Any] | None = None,
) -> tuple[int, int, int, list[dict[str, Any]], int, int, int, list[dict[str, Any]]]:
    """回傳 (daily_done, daily_total, daily_pct, daily_items_state, weekly_done, weekly_total, weekly_pct, weekly_items_state)。"""
    data = progress_data if progress_data is not None else load_progress()
    day_key = get_cycle_date(dt, reset_hour)
    week_key = get_cycle_week(dt, reset_hour)[0]
    d_done, d_total, d_pct, d_items = _eval_scope_items(game_cfg, data, "daily", day_key)
    w_done, w_total, w_pct, w_items = _eval_scope_items(game_cfg, data, "weekly", week_key)
    return d_done, d_total, d_pct, d_items, w_done, w_total, w_pct, w_items


def set_task_count(
    game_id: str,
    scope: str,
    task_id: str,
    count: int,
    source: str = "manual",
    reset_hour: int = 4,
    dt: datetime | None = None,
    updated_at: str | None = None,
    target_limit: int | None = None,
) -> None:
    with _LOCK:
        data = load_progress()
        cycle_key = _scope_key(scope, dt, reset_hour)
        bucket = _ensure_game_bucket(data, scope, cycle_key, game_id)
        val = max(0, int(count))
        if target_limit is not None:
            val = min(val, int(target_limit))
        now = dt or datetime.now()
        stamp = updated_at or (now.strftime("%H:%M") if scope == "daily" else now.strftime("%m-%d %H:%M"))
        bucket["items"][task_id] = {
            "count": val,
            "updated_at": stamp,
            "source": source,
        }
        save_progress(data, reset_hour=reset_hour)


def mark_all_tasks(
    game_cfg: dict[str, Any], scope: str, reset_hour: int = 4, dt: datetime | None = None
) -> None:
    with _LOCK:
        data = load_progress()
        cycle_key = _scope_key(scope, dt, reset_hour)
        bucket = _ensure_game_bucket(data, scope, cycle_key, game_cfg["id"])
        now = dt or datetime.now()
        stamp = now.strftime("%H:%M") if scope == "daily" else now.strftime("%m-%d %H:%M")
        for t in get_merged_tasks(game_cfg, data, scope):
            bucket["items"][t["id"]] = {
                "count": t["target"],
                "updated_at": stamp,
                "source": "manual",
            }
        save_progress(data, reset_hour=reset_hour)


def reset_scope_tasks(
    game_id: str, scope: str, reset_hour: int = 4, dt: datetime | None = None
) -> None:
    with _LOCK:
        data = load_progress()
        cycle_key = _scope_key(scope, dt, reset_hour)
        bucket = _ensure_game_bucket(data, scope, cycle_key, game_id)
        bucket["items"] = {}
        bucket["reset_at"] = datetime.now().isoformat(timespec="seconds")
        save_progress(data, reset_hour=reset_hour)


def add_custom_task(game_id: str, scope: str, name: str, target: int = 1) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("任務名稱不可為空")
    with _LOCK:
        data = load_progress()
        custom = data.setdefault("custom_tasks", {})
        game_custom = custom.setdefault(game_id, {"daily": [], "weekly": []})
        scope_list = game_custom.setdefault(scope, [])
        item = {
            "id": f"custom_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "target": max(1, int(target)),
        }
        scope_list.append(item)
        save_progress(data)
        return item


def remove_custom_task(game_id: str, scope: str, task_id: str) -> None:
    with _LOCK:
        data = load_progress()
        game_custom = data.get("custom_tasks", {}).get(game_id, {})
        scope_list = game_custom.get(scope, [])
        game_custom[scope] = [x for x in scope_list if x.get("id") != task_id]
        save_progress(data)


# ----------------------------------------------------------------- 日誌自動同步
def _parse_iso_or_none(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


def _parse_utc_to_local_naive(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _sync_maa_game(
    game: dict[str, Any],
    data: dict[str, Any],
    now: datetime,
    day_end: datetime,
    daily_bucket: dict[str, Any],
    daily_cutoff: datetime,
    daily_tasks: list[dict[str, Any]],
) -> bool:
    maa_cfg = game.get("maa") or {}
    maa_dir = maa_cfg.get("dir")
    instance_id = maa_cfg.get("instance_id")
    if not maa_dir or not instance_id:
        return False
    hist_path = Path(maa_dir) / "history" / f"{instance_id}.json"
    if not hist_path.exists():
        return False
    try:
        entries = json.loads(hist_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(entries, list):
        return False

    changed = False
    history = data.setdefault("run_history", [])
    existing_keys = {(h.get("game_id"), h.get("time")) for h in history}
    cutoff_history = now - timedelta(days=14)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        end_dt = _parse_utc_to_local_naive(entry.get("endedAt") or entry.get("startedAt"))
        if end_dt is None:
            continue

        if daily_cutoff <= end_dt < day_end:
            stamp = end_dt.strftime("%H:%M")
            if entry.get("result") == "succeeded":
                for t in daily_tasks:
                    if "__MAA_SUCCEEDED__" in t["auto_keywords"]:
                        if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], stamp):
                            changed = True
            for sub in entry.get("tasks") or []:
                if sub.get("status") == "succeeded":
                    sub_name = str(sub.get("name", ""))
                    for t in daily_tasks:
                        kws = [k for k in t["auto_keywords"] if k != "__MAA_SUCCEEDED__"]
                        if kws and any(kw in sub_name for kw in kws):
                            if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], stamp):
                                changed = True

        if end_dt >= cutoff_history and entry.get("endedAt"):
            t_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            if (game["id"], t_str) not in existing_keys:
                start_dt = _parse_utc_to_local_naive(entry.get("startedAt"))
                dur = max(0, int((end_dt - start_dt).total_seconds())) if start_dt else 0
                succ_names = [
                    str(s.get("name", ""))
                    for s in (entry.get("tasks") or [])
                    if s.get("status") == "succeeded"
                ]
                history.append(
                    {
                        "time": t_str,
                        "game_id": game["id"],
                        "game_name": game["name"],
                        "duration_sec": dur,
                        "success": entry.get("result") == "succeeded",
                        "summary": "、".join(succ_names) if succ_names else "MaaEnd 執行紀錄",
                    }
                )
                existing_keys.add((game["id"], t_str))
                changed = True

    if changed:
        history.sort(key=lambda x: x.get("time", ""), reverse=True)
        data["run_history"] = history[:100]
    return changed


def _sync_od_game(
    game: dict[str, Any],
    day_end: datetime,
    week_end: datetime,
    daily_bucket: dict[str, Any],
    weekly_bucket: dict[str, Any],
    daily_cutoff: datetime,
    weekly_cutoff: datetime,
    daily_tasks: list[dict[str, Any]],
    weekly_tasks: list[dict[str, Any]],
) -> bool:
    od_cfg = game.get("od") or {}
    od_dir = od_cfg.get("dir")
    instance = str(od_cfg.get("instance", "01"))
    if not od_dir:
        return False
    rec_dir = Path(od_dir) / "config" / instance / "app_run_record"
    if not rec_dir.is_dir():
        return False

    changed = False
    daily_app_matched = False
    for yml_path in sorted(rec_dir.glob("*.yml")):
        try:
            rec = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        app_id = yml_path.stem
        if rec.get("run_status") != 1 and app_id != "charge_plan":
            continue
        ts_val = rec.get("run_time_float")
        run_dt: datetime | None = None
        if ts_val and float(ts_val) > 0:
            run_dt = datetime.fromtimestamp(float(ts_val))
        elif rec.get("dt"):
            try:
                run_dt = datetime.strptime(str(rec["dt"]), "%Y%m%d").replace(hour=12)
            except ValueError:
                run_dt = None
        if run_dt is None:
            continue

        if daily_cutoff <= run_dt < day_end:
            d_stamp = run_dt.strftime("%H:%M")
            for t in daily_tasks:
                if app_id in t.get("od_apps", []):
                    daily_app_matched = True
                    if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], d_stamp):
                        changed = True

        if weekly_cutoff <= run_dt < week_end:
            w_stamp = run_dt.strftime("%m-%d %H:%M")
            for t in weekly_tasks:
                if app_id in t.get("od_apps", []):
                    if _apply_auto_hit(weekly_bucket, t["id"], t["target"], t["target"], w_stamp):
                        changed = True

    if daily_app_matched:
        for t in daily_tasks:
            if t["id"] == "auto_daily":
                if _apply_auto_hit(daily_bucket, "auto_daily", t["target"], t["target"], datetime.now().strftime("%H:%M")):
                    changed = True
    return changed


def _sync_m7a_game(
    game: dict[str, Any],
    data: dict[str, Any],
    now: datetime,
    day_end: datetime,
    week_end: datetime,
    daily_bucket: dict[str, Any],
    weekly_bucket: dict[str, Any],
    daily_cutoff: datetime,
    weekly_cutoff: datetime,
    daily_tasks: list[dict[str, Any]],
    weekly_tasks: list[dict[str, Any]],
) -> bool:
    m7a_cfg = game.get("m7a") or {}
    m7a_dir = m7a_cfg.get("dir")
    if not m7a_dir:
        return False
    runs_dir = Path(m7a_dir) / "userdata" / "logs" / "runs"
    if not runs_dir.is_dir():
        runs_dir = Path(m7a_dir) / "logs" / "runs"
    if not runs_dir.is_dir():
        return False

    changed = False
    history = data.setdefault("run_history", [])
    existing_keys = {(h.get("game_id"), h.get("time")) for h in history}
    cutoff_history = now - timedelta(days=14)

    for jp in sorted(runs_dir.glob("*.json")):
        try:
            entry = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        end_dt = _parse_utc_to_local_naive(entry.get("ended_at") or entry.get("started_at"))
        if end_dt is None:
            continue
        task_name = str(entry.get("task") or "").strip()
        is_ok = entry.get("status") == "success"

        if is_ok and task_name:
            if daily_cutoff <= end_dt < day_end:
                d_stamp = end_dt.strftime("%H:%M")
                for t in daily_tasks:
                    if task_name in t.get("m7a_tasks", []):
                        if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], d_stamp):
                            changed = True
            if weekly_cutoff <= end_dt < week_end:
                w_stamp = end_dt.strftime("%m-%d %H:%M")
                for t in weekly_tasks:
                    if task_name in t.get("m7a_tasks", []):
                        if _apply_auto_hit(weekly_bucket, t["id"], t["target"], t["target"], w_stamp):
                            changed = True

        if end_dt >= cutoff_history and entry.get("ended_at"):
            t_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            if (game["id"], t_str) not in existing_keys:
                start_dt = _parse_utc_to_local_naive(entry.get("started_at"))
                dur = max(0, int((end_dt - start_dt).total_seconds())) if start_dt else 0
                history.append(
                    {
                        "time": t_str,
                        "game_id": game["id"],
                        "game_name": game["name"],
                        "duration_sec": dur,
                        "success": is_ok,
                        "summary": f"三月七小助手：{task_name or 'main'}",
                    }
                )
                existing_keys.add((game["id"], t_str))
                changed = True

    if changed:
        history.sort(key=lambda x: x.get("time", ""), reverse=True)
        data["run_history"] = history[:100]
    return changed


def _sync_hoyolab_cache(
    gid: str,
    day_end: datetime,
    week_end: datetime,
    daily_bucket: dict[str, Any],
    weekly_bucket: dict[str, Any],
    daily_cutoff: datetime,
    weekly_cutoff: datetime,
    daily_tasks: list[dict[str, Any]],
    weekly_tasks: list[dict[str, Any]],
) -> bool:
    cache_path = DATA_DIR / "hoyolab_cache.json"
    if not cache_path.exists():
        return False
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(cache, dict):
        return False
    upd_dt = _parse_iso_or_none(cache.get("updated_at"))
    if upd_dt is None:
        return False
    if upd_dt.tzinfo is not None:
        upd_dt = upd_dt.astimezone().replace(tzinfo=None)

    gdata = cache.get(gid)
    if not isinstance(gdata, dict):
        return False

    in_daily = daily_cutoff <= upd_dt < day_end
    in_weekly = weekly_cutoff <= upd_dt < week_end
    d_stamp = upd_dt.strftime("%H:%M")
    w_stamp = upd_dt.strftime("%m-%d %H:%M")
    changed = False

    if gid == "hsr":
        if in_weekly:
            used = int((gdata.get("echo_of_war") or {}).get("used") or 0)
            if used > 0:
                for t in weekly_tasks:
                    if t["id"] == "echo_of_war":
                        if _apply_auto_hit(weekly_bucket, "echo_of_war", min(t["target"], used), t["target"], w_stamp):
                            changed = True
            rs = gdata.get("rogue_score") or {}
            if int(rs.get("max") or 0) > 0 and int(rs.get("current") or 0) >= int(rs.get("max") or 0):
                for t in weekly_tasks:
                    if t["id"] == "weekly_rogue_or_cw":
                        if _apply_auto_hit(weekly_bucket, "weekly_rogue_or_cw", t["target"], t["target"], w_stamp):
                            changed = True
        if in_daily:
            dt = gdata.get("daily_training") or {}
            if int(dt.get("max") or 0) > 0 and int(dt.get("current") or 0) >= int(dt.get("max") or 0):
                for t in daily_tasks:
                    if t["id"] == "daily_training":
                        if _apply_auto_hit(daily_bucket, "daily_training", t["target"], t["target"], d_stamp):
                            changed = True
    elif gid == "zzz":
        if in_weekly:
            bc = gdata.get("bounty_commission") or {}
            cur = int(bc.get("current") or 0)
            if cur > 0:
                for t in weekly_tasks:
                    if t["id"] == "bounty_commission":
                        if _apply_auto_hit(weekly_bucket, "bounty_commission", min(t["target"], cur), t["target"], w_stamp):
                            changed = True
        if in_daily:
            eng = gdata.get("engagement") or {}
            if int(eng.get("max") or 0) > 0 and int(eng.get("current") or 0) >= int(eng.get("max") or 0):
                for t in daily_tasks:
                    if t["id"] == "engagement_reward":
                        if _apply_auto_hit(daily_bucket, "engagement_reward", t["target"], t["target"], d_stamp):
                            changed = True
            if gdata.get("scratch_card_completed"):
                for t in daily_tasks:
                    if t["id"] == "scratch_card":
                        if _apply_auto_hit(daily_bucket, "scratch_card", t["target"], t["target"], d_stamp):
                            changed = True
    return changed


def _collect_ok_log_files(game_cfg: dict[str, Any], since_dt: datetime) -> list[Path]:
    ok_cfg = game_cfg.get("ok") or {}
    ok_dir = ok_cfg.get("dir")
    ok_app = ok_cfg.get("app")
    if not ok_dir or not ok_app:
        return []
    log_dir = Path(ok_dir) / "data" / "apps" / ok_app / "working" / "logs"
    if not log_dir.exists():
        return []

    files: list[Path] = []
    cutoff_ts = since_dt.timestamp() - 86400  # 多保留一天緩衝，實際行時間仍會精確過濾
    for p in sorted(log_dir.glob("ok-script*.log")):
        try:
            if p.stat().st_mtime >= cutoff_ts:
                files.append(p)
        except OSError:
            pass
    return files


def _apply_auto_hit(
    bucket: dict[str, Any],
    task_id: str,
    count: int,
    target: int,
    stamp: str,
) -> bool:
    items = bucket["items"]
    existing = items.get(task_id)
    new_count = max(0, min(target, count))
    if existing:
        old_count = int(existing.get("count", 0))
        if old_count >= new_count:
            return False
    items[task_id] = {
        "count": new_count,
        "updated_at": stamp,
        "source": "auto",
    }
    return True


def _backfill_run_history_from_daily_logs(data: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """首次啟動且 run_history 為空時，從 logs/daily_YYYYMMDD.log 回填既有紀錄。"""
    if data.get("run_history") or not LOG_DIR.exists():
        return False

    name_to_id = {g["name"]: g["id"] for g in cfg.get("games", [])}
    entries: list[dict[str, Any]] = []
    for log_path in sorted(LOG_DIR.glob("daily_*.log")):
        m = re.match(r"daily_(\d{4})(\d{2})(\d{2})\.log$", log_path.name)
        if not m:
            continue
        date_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        active_starts: dict[str, datetime] = {}
        try:
            lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            sm = _DAILY_LOG_START_RE.match(line)
            if sm:
                t_str, g_name = sm.group(1), sm.group(2)
                try:
                    active_starts[g_name] = datetime.strptime(f"{date_str} {t_str}", "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    pass
                continue
            em = _DAILY_LOG_END_RE.match(line)
            if em:
                t_str, g_name, status = em.group(1), em.group(2), em.group(3)
                try:
                    end_dt = datetime.strptime(f"{date_str} {t_str}", "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                start_dt = active_starts.pop(g_name, None)
                dur = max(0, int((end_dt - start_dt).total_seconds())) if start_dt else 0
                entries.append(
                    {
                        "time": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "game_id": name_to_id.get(g_name, g_name),
                        "game_name": g_name,
                        "duration_sec": dur,
                        "success": status == "完成",
                        "summary": "歷史日誌回填",
                    }
                )
    if entries:
        entries.sort(key=lambda x: x["time"], reverse=True)
        data["run_history"] = entries[:100]
        return True
    return False


def sync_from_ok_logs(cfg: dict[str, Any] | None = None, dt: datetime | None = None) -> dict[str, Any]:
    """掃描各遊戲 ok-script.log，將本週期自動完成的每日/每週任務同步進 progress.json。"""
    cfg = cfg or load_yaml_config()
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    now = dt or datetime.now()
    day_key, day_start, day_end = get_cycle_day_bounds(now, reset_hour)
    week_key, week_start, week_end = get_cycle_week(now, reset_hour)

    with _LOCK:
        data = load_progress()
        changed = _backfill_run_history_from_daily_logs(data, cfg)

        for game in cfg.get("games", []):
            gid = game["id"]
            daily_bucket = _ensure_game_bucket(data, "daily", day_key, gid)
            weekly_bucket = _ensure_game_bucket(data, "weekly", week_key, gid)

            daily_reset_at = _parse_iso_or_none(daily_bucket.get("reset_at"))
            weekly_reset_at = _parse_iso_or_none(weekly_bucket.get("reset_at"))
            daily_cutoff = max(day_start, daily_reset_at) if daily_reset_at else day_start
            weekly_cutoff = max(week_start, weekly_reset_at) if weekly_reset_at else week_start

            daily_tasks = get_merged_tasks(game, data, "daily")
            weekly_tasks = get_merged_tasks(game, data, "weekly")

            if game.get("runner") == "maa" or "maa" in game:
                if _sync_maa_game(game, data, now, day_end, daily_bucket, daily_cutoff, daily_tasks):
                    changed = True
                continue
            if game.get("runner") == "od" or "od" in game:
                if _sync_od_game(
                    game,
                    day_end,
                    week_end,
                    daily_bucket,
                    weekly_bucket,
                    daily_cutoff,
                    weekly_cutoff,
                    daily_tasks,
                    weekly_tasks,
                ):
                    changed = True
                if _sync_hoyolab_cache(
                    gid,
                    day_end,
                    week_end,
                    daily_bucket,
                    weekly_bucket,
                    daily_cutoff,
                    weekly_cutoff,
                    daily_tasks,
                    weekly_tasks,
                ):
                    changed = True
                continue
            if game.get("runner") == "m7a" or "m7a" in game:
                if _sync_m7a_game(
                    game,
                    data,
                    now,
                    day_end,
                    week_end,
                    daily_bucket,
                    weekly_bucket,
                    daily_cutoff,
                    weekly_cutoff,
                    daily_tasks,
                    weekly_tasks,
                ):
                    changed = True
                if _sync_hoyolab_cache(
                    gid,
                    day_end,
                    week_end,
                    daily_bucket,
                    weekly_bucket,
                    daily_cutoff,
                    weekly_cutoff,
                    daily_tasks,
                    weekly_tasks,
                ):
                    changed = True
                continue

            log_files = _collect_ok_log_files(game, week_start)
            for lf in log_files:
                try:
                    with open(lf, encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            tm = _TS_RE.match(line)
                            if not tm:
                                continue
                            try:
                                line_dt = datetime.strptime(tm.group(1), "%Y-%m-%d %H:%M:%S")
                            except ValueError:
                                continue
                            if line_dt < week_start or line_dt >= week_end:
                                continue

                            msg = tm.group(2)
                            in_daily = daily_cutoff <= line_dt < day_end
                            in_weekly = weekly_cutoff <= line_dt < week_end
                            d_stamp = line_dt.strftime("%H:%M")
                            w_stamp = line_dt.strftime("%m-%d %H:%M")

                            # 1) NTE DailyRoutineTask 結算清單解析
                            if gid == "nte" and (sm := _NTE_SUCCESS_RE.search(msg)):
                                try:
                                    succ_list = ast.literal_eval(sm.group(1))
                                except Exception:
                                    succ_list = []
                                if isinstance(succ_list, list):
                                    joined = " ".join(str(x) for x in succ_list)
                                    if in_daily:
                                        for t in daily_tasks:
                                            if any(kw in joined for kw in t["auto_keywords"]):
                                                if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], d_stamp):
                                                    changed = True
                                    if in_weekly:
                                        for t in weekly_tasks:
                                            if any(kw in joined for kw in t["auto_keywords"]):
                                                if _apply_auto_hit(weekly_bucket, t["id"], t["target"], t["target"], w_stamp):
                                                    changed = True

                            # 2) NTE 異象巡禮每週剩餘次數解析
                            if gid == "nte" and in_weekly and (pm := _NTE_PILGRIMAGE_RE.search(msg)):
                                remaining = max(0, min(3, int(pm.group(1))))
                                done_cnt = 3 - remaining
                                if done_cnt > 0:
                                    for t in weekly_tasks:
                                        if t["id"] == "pilgrimage":
                                            if _apply_auto_hit(weekly_bucket, "pilgrimage", done_cnt, t["target"], w_stamp):
                                                changed = True

                            # 3) 通用關鍵字匹配
                            if in_daily:
                                for t in daily_tasks:
                                    kws = t["auto_keywords"]
                                    if kws and any(kw in msg for kw in kws):
                                        if _apply_auto_hit(daily_bucket, t["id"], t["target"], t["target"], d_stamp):
                                            changed = True
                            if in_weekly:
                                for t in weekly_tasks:
                                    kws = t["auto_keywords"]
                                    if kws and any(kw in msg for kw in kws):
                                        if _apply_auto_hit(weekly_bucket, t["id"], t["target"], t["target"], w_stamp):
                                            changed = True
                except OSError:
                    continue

        if changed:
            save_progress(data, reset_hour=reset_hour)
        return data


def record_run_result(
    cfg: dict[str, Any],
    game_cfg: dict[str, Any],
    success: bool,
    duration_sec: int,
) -> None:
    """由 daily.py 在每次跑完一款遊戲後呼叫，寫入執行紀錄並同步 ok 日誌。"""
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    now = datetime.now()

    with _LOCK:
        if success:
            set_task_count(
                game_cfg["id"],
                "daily",
                "auto_daily",
                1,
                source="auto",
                reset_hour=reset_hour,
                dt=now,
                target_limit=1,
            )

        data = sync_from_ok_logs(cfg, dt=now)
        _, _, _, d_items, _, _, _, _ = get_game_progress_summary(
            game_cfg, dt=now, reset_hour=reset_hour, progress_data=data
        )
        done_names = [item["name"] for item in d_items if item["done"] and item["id"] != "auto_daily"]
        if success:
            summary = "、".join(done_names) if done_names else "日常總流程完成"
        else:
            summary = "執行失敗或未偵測到成功訊息"

        history = data.setdefault("run_history", [])
        history.insert(
            0,
            {
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "game_id": game_cfg["id"],
                "game_name": game_cfg["name"],
                "duration_sec": max(0, int(duration_sec)),
                "success": bool(success),
                "summary": summary,
            },
        )
        save_progress(data, reset_hour=reset_hour)
