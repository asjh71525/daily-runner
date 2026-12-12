"""HoYoLAB 即時帳號資訊客戶端（絕區零 ZZZ / 崩壞：星穹鐵道 HSR）"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import genshin

from paths import ROOT

DATA_DIR = ROOT / "data"
HOYOLAB_CONFIG_PATH = DATA_DIR / "hoyolab_config.json"
HOYOLAB_CACHE_PATH = DATA_DIR / "hoyolab_cache.json"

DEFAULT_HOYOLAB_CONFIG: dict[str, Any] = {
    "enabled": True,
    "cookie": "",
    "zzz_uid": 0,
    "hsr_uid": 0,
    "refresh_interval_minutes": 30,
    "auto_refresh": True,
}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def load_hoyolab_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_HOYOLAB_CONFIG)
    if HOYOLAB_CONFIG_PATH.exists():
        try:
            with open(HOYOLAB_CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    try:
        cfg["refresh_interval_minutes"] = max(5, min(180, int(cfg.get("refresh_interval_minutes", 30))))
    except Exception:
        cfg["refresh_interval_minutes"] = 30
    return cfg


def save_hoyolab_config(cfg: dict[str, Any]) -> None:
    merged = dict(DEFAULT_HOYOLAB_CONFIG)
    merged.update(cfg)
    try:
        merged["refresh_interval_minutes"] = max(5, min(180, int(merged.get("refresh_interval_minutes", 30))))
    except Exception:
        merged["refresh_interval_minutes"] = 30
    _atomic_write_json(HOYOLAB_CONFIG_PATH, merged)


def load_hoyolab_cache() -> dict[str, Any]:
    if HOYOLAB_CACHE_PATH.exists():
        try:
            with open(HOYOLAB_CACHE_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def save_hoyolab_cache(cache: dict[str, Any]) -> None:
    _atomic_write_json(HOYOLAB_CACHE_PATH, cache)


def parse_cookie_string(raw: str) -> dict[str, str]:
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        text = text[1:-1].strip()
    cookies: dict[str, str] = {}
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def format_duration(seconds: int | float) -> str:
    sec = int(max(0, seconds))
    if sec <= 0:
        return "已滿"
    mins = (sec + 59) // 60
    hours, rem_mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}時{rem_mins:02d}分"
    return f"{rem_mins}分"


TZ_CST = timezone(timedelta(hours=8))

ENDGAME_SCHEDULES: dict[str, tuple[datetime, int]] = {
    "shiyu_defense": (datetime(2026, 12, 11, 4, 0, tzinfo=TZ_CST), 14),
    "deadly_assault": (datetime(2026, 12, 18, 4, 0, tzinfo=TZ_CST), 14),
    "memory_of_chaos": (datetime(2026, 12, 14, 4, 0, tzinfo=TZ_CST), 42),
    "apocalyptic_shadow": (datetime(2026, 12, 28, 4, 0, tzinfo=TZ_CST), 42),
    "pure_fiction": (datetime(2027, 1, 11, 4, 0, tzinfo=TZ_CST), 42),
}


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=TZ_CST)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=TZ_CST)
        except ValueError:
            return None
    # genshin.py TimeDelta/DateTime objects with year/month/day/hour/minute
    if all(hasattr(value, attr) for attr in ("year", "month", "day", "hour", "minute")):
        try:
            return datetime(
                int(value.year),
                int(value.month),
                int(value.day),
                int(value.hour),
                int(value.minute),
                int(getattr(value, "second", 0) or 0),
                tzinfo=TZ_CST,
            )
        except Exception:
            return None
    return None


def compute_remaining_text(
    end_time: Any,
    schedule_key: str,
    now: datetime | None = None,
) -> tuple[str, str]:
    cur = now or datetime.now(TZ_CST)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=TZ_CST)

    target = _coerce_datetime(end_time)
    if target is None or target <= cur:
        anchor, period_days = ENDGAME_SCHEDULES[schedule_key]
        period = timedelta(days=period_days)
        target = anchor
        while target <= cur:
            target += period
        while target - period > cur:
            target -= period

    delta_sec = max(0, int((target - cur).total_seconds()))
    days, rem = divmod(delta_sec, 86400)
    hours, rem_sec = divmod(rem, 3600)
    mins = rem_sec // 60
    if days > 0:
        short = f"剩 {days}天{hours}時"
    else:
        short = f"剩 {hours}時{mins}分"
    return short, target.astimezone(TZ_CST).isoformat(timespec="seconds")


def get_endgame_remaining(schedule_key: str, end_time_iso: str | None = None) -> str:
    short, _ = compute_remaining_text(end_time_iso, schedule_key)
    return short


def _summarize_shiyu(shiyu: Any) -> dict[str, Any]:
    rem_text, end_iso = compute_remaining_text(getattr(shiyu, "end_time", None) if shiyu is not None else None, "shiyu_defense")
    if shiyu is None:
        return {"text": "尚未取得", "subtext": "", "end_time": end_iso, "remaining_text": rem_text}

    # ShiyuDefenseV2
    if hasattr(shiyu, "brief_info"):
        brief = getattr(shiyu, "brief_info", None)
        if brief is not None:
            rating = str(getattr(brief, "rating", "") or "").strip()
            score = int(getattr(brief, "score", 0) or 0)
            max_score = int(getattr(brief, "max_score", 0) or 0)
            passed5 = bool(getattr(shiyu, "passed_fifth_floor", False))
            head = f"評級 {rating}" if rating else ("已通關第5層" if passed5 else "挑戰中")
            sub = f"{score:,} / {max_score:,}" if max_score > 0 else (f"{score:,} 分" if score > 0 else "本期資料")
            return {"text": head, "subtext": sub, "end_time": end_iso, "remaining_text": rem_text}
        passed5 = bool(getattr(shiyu, "passed_fifth_floor", False))
        return {"text": "已通關第5層" if passed5 else "本期未挑戰", "subtext": "", "end_time": end_iso, "remaining_text": rem_text}

    # ShiyuDefenseV1
    if not getattr(shiyu, "has_data", False):
        return {"text": "本期未挑戰", "subtext": "", "end_time": end_iso, "remaining_text": rem_text}
    max_floor = int(getattr(shiyu, "max_floor", 0) or 0)
    ratings = getattr(shiyu, "ratings", None) or {}
    s_count = 0
    if isinstance(ratings, dict):
        s_count = int(ratings.get("S", 0) or ratings.get("s", 0) or 0)
    text = f"第 {max_floor} 層" if max_floor > 0 else "已參與"
    sub = f"S 評價 {s_count} 層" if s_count > 0 else ""
    return {"text": text, "subtext": sub, "end_time": end_iso, "remaining_text": rem_text}


def _summarize_deadly_assault(da: Any) -> dict[str, Any]:
    rem_text, end_iso = compute_remaining_text(getattr(da, "end_time", None) if da is not None else None, "deadly_assault")
    if da is None:
        return {"total_star": 0, "max_star": 9, "total_score": 0, "text": "尚未取得", "subtext": "", "end_time": end_iso, "remaining_text": rem_text}
    if not getattr(da, "has_data", False):
        return {"total_star": 0, "max_star": 9, "total_score": 0, "text": "本期未挑戰", "subtext": "0 / 9 ★", "end_time": end_iso, "remaining_text": rem_text}
    total_star = int(getattr(da, "total_star", 0) or 0)
    challenges = getattr(da, "challenges", None) or []
    max_star = max(9, len(challenges) * 3) if challenges else 9
    total_score = int(getattr(da, "total_score", 0) or 0)
    return {
        "total_star": total_star,
        "max_star": max_star,
        "total_score": total_score,
        "text": f"{total_star} / {max_star} ★",
        "subtext": f"總分 {total_score:,}" if total_score > 0 else "",
        "end_time": end_iso,
        "remaining_text": rem_text,
    }


def _summarize_hsr_endgame(obj: Any, schedule_key: str, max_stars: int) -> dict[str, Any]:
    raw_end = getattr(obj, "end_time", None) if obj is not None else None
    if raw_end is None and obj is not None:
        seasons = getattr(obj, "seasons", None) or []
        if seasons:
            raw_end = getattr(seasons[0], "end_time", None)
    rem_text, end_iso = compute_remaining_text(raw_end, schedule_key)
    if obj is None or not getattr(obj, "has_data", False):
        return {
            "total_stars": 0,
            "max_stars": max_stars,
            "text": "尚未挑戰",
            "end_time": end_iso,
            "remaining_text": rem_text,
        }
    stars = int(getattr(obj, "total_stars", 0) or 0)
    return {
        "total_stars": stars,
        "max_stars": max_stars,
        "text": f"{stars} / {max_stars} ★",
        "end_time": end_iso,
        "remaining_text": rem_text,
    }


async def _fetch_all_async(cfg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    cookies = parse_cookie_string(str(cfg.get("cookie", "")))
    if not cookies:
        raise ValueError("尚未設定 HoYoLAB Cookie")

    client = genshin.Client(cookies, lang="zh-tw")
    accounts_raw = await client.get_game_accounts()

    accounts: dict[str, dict[str, Any]] = {}
    zzz_uid = int(cfg.get("zzz_uid") or 0)
    hsr_uid = int(cfg.get("hsr_uid") or 0)

    for acc in accounts_raw:
        biz = str(getattr(acc, "game_biz", "") or "").lower()
        info = {
            "uid": int(acc.uid),
            "nickname": str(acc.nickname or ""),
            "level": int(acc.level or 0),
            "server": str(acc.server or ""),
            "server_name": str(acc.server_name or ""),
            "game_biz": str(acc.game_biz or ""),
        }
        if biz.startswith("nap"):
            accounts["zzz"] = info
            if not zzz_uid:
                zzz_uid = int(acc.uid)
        elif biz.startswith("hkrpg"):
            accounts["hsr"] = info
            if not hsr_uid:
                hsr_uid = int(acc.uid)

    updated_cfg = dict(cfg)
    updated_cfg["zzz_uid"] = zzz_uid
    updated_cfg["hsr_uid"] = hsr_uid

    zzz_data: dict[str, Any] = {}
    if zzz_uid:
        try:
            notes = await client.get_zzz_notes(zzz_uid)
            bc = notes.battery_charge
            eng = notes.engagement
            zzz_data["energy"] = {
                "current": int(bc.current),
                "max": int(bc.max),
                "restore_seconds": int(bc.seconds_till_full),
                "restore_text": format_duration(bc.seconds_till_full),
            }
            zzz_data["engagement"] = {
                "current": int(eng.current),
                "max": int(eng.max),
            }
            zzz_data["scratch_card_completed"] = bool(getattr(notes, "scratch_card_completed", False))
            bounty = getattr(getattr(notes, "hollow_zero", None), "bounty_commission", None)
            if bounty is not None:
                zzz_data["bounty_commission"] = {
                    "current": int(bounty.cur_completed),
                    "max": int(bounty.total),
                }
        except Exception as exc:
            zzz_data["error"] = str(exc)

        try:
            da = await client.get_deadly_assault(zzz_uid)
            zzz_data["deadly_assault"] = _summarize_deadly_assault(da)
        except Exception as exc:
            zzz_data["deadly_assault"] = {"text": "讀取失敗", "subtext": str(exc)[:40]}

        try:
            shiyu = await client.get_shiyu_defense(zzz_uid)
            zzz_data["shiyu_defense"] = _summarize_shiyu(shiyu)
        except Exception as exc:
            zzz_data["shiyu_defense"] = {"text": "讀取失敗", "subtext": str(exc)[:40]}
    else:
        zzz_data["error"] = "此帳號下未找到絕區零角色"

    hsr_data: dict[str, Any] = {}
    if hsr_uid:
        try:
            notes = await client.get_starrail_notes(hsr_uid)
            rec_sec = int(notes.stamina_recover_time.total_seconds())
            rem_weekly = int(notes.remaining_weekly_discounts)
            max_weekly = int(notes.max_weekly_discounts)
            hsr_data["stamina"] = {
                "current": int(notes.current_stamina),
                "max": int(notes.max_stamina),
                "reserve": int(notes.current_reserve_stamina),
                "restore_seconds": rec_sec,
                "restore_text": format_duration(rec_sec),
            }
            hsr_data["daily_training"] = {
                "current": int(notes.current_train_score),
                "max": int(notes.max_train_score),
            }
            hsr_data["echo_of_war"] = {
                "remaining": rem_weekly,
                "total": max_weekly,
                "used": max(0, max_weekly - rem_weekly),
            }
            hsr_data["rogue_score"] = {
                "current": int(notes.current_rogue_score),
                "max": int(notes.max_rogue_score),
            }
        except Exception as exc:
            hsr_data["error"] = str(exc)

        for key, method_name, max_stars in (
            ("memory_of_chaos", "get_starrail_challenge", 36),
            ("pure_fiction", "get_starrail_pure_fiction", 12),
            ("apocalyptic_shadow", "get_starrail_apc_shadow", 12),
        ):
            try:
                res = await getattr(client, method_name)(hsr_uid)
                hsr_data[key] = _summarize_hsr_endgame(res, key, max_stars)
            except Exception:
                rem_text, end_iso = compute_remaining_text(None, key)
                hsr_data[key] = {
                    "total_stars": 0,
                    "max_stars": max_stars,
                    "text": "讀取失敗",
                    "end_time": end_iso,
                    "remaining_text": rem_text,
                }
    else:
        hsr_data["error"] = "此帳號下未找到星穹鐵道角色"

    cache = {
        "ok": True,
        "error": "",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "accounts": accounts,
        "zzz": zzz_data,
        "hsr": hsr_data,
    }
    return cache, updated_cfg


def fetch_all(cfg: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    cfg_in = dict(cfg) if cfg is not None else load_hoyolab_config()
    try:
        cache, updated_cfg = asyncio.run(_fetch_all_async(cfg_in))
        save_hoyolab_config(updated_cfg)
        save_hoyolab_cache(cache)
        acc = cache.get("accounts", {})
        parts = []
        if "zzz" in acc:
            parts.append(f"ZZZ UID {acc['zzz']['uid']}")
        if "hsr" in acc:
            parts.append(f"HSR UID {acc['hsr']['uid']}")
        msg = "HoYoLAB 連線成功" + (f"（{' / '.join(parts)}）" if parts else "")
        return True, msg, cache
    except Exception as exc:
        err_msg = str(exc)
        old = load_hoyolab_cache()
        old["ok"] = False
        old["error"] = err_msg
        old["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
        save_hoyolab_cache(old)
        return False, f"HoYoLAB 取得失敗：{err_msg}", old
