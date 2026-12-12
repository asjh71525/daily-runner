"""SKPORT 即時帳號資訊客戶端（明日方舟：終末地 Arknights: Endfield）"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from paths import ROOT

DATA_DIR = ROOT / "data"
SKPORT_CONFIG_PATH = DATA_DIR / "skport_config.json"
SKPORT_CACHE_PATH = DATA_DIR / "skport_cache.json"

APP_CODE_ENDFIELD = "6eb76d4e13aa36e6"
SKPORT_PLATFORM = "3"
SKPORT_VNAME = "1.0.0"

DEFAULT_SKPORT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "account_token": "",
    "cred": "",
    "role_id": "",
    "server_id": "",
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


def load_skport_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_SKPORT_CONFIG)
    if SKPORT_CONFIG_PATH.exists():
        try:
            with open(SKPORT_CONFIG_PATH, "r", encoding="utf-8") as f:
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


def save_skport_config(cfg: dict[str, Any]) -> None:
    merged = dict(DEFAULT_SKPORT_CONFIG)
    merged.update(cfg)
    try:
        merged["refresh_interval_minutes"] = max(5, min(180, int(merged.get("refresh_interval_minutes", 30))))
    except Exception:
        merged["refresh_interval_minutes"] = 30
    _atomic_write_json(SKPORT_CONFIG_PATH, merged)


def load_skport_cache() -> dict[str, Any]:
    if SKPORT_CACHE_PATH.exists():
        try:
            with open(SKPORT_CACHE_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def save_skport_cache(cache: dict[str, Any]) -> None:
    _atomic_write_json(SKPORT_CACHE_PATH, cache)


def parse_skport_credential(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        text = text[1:-1].strip()
    if not text:
        return "", ""

    if "=" not in text and ";" not in text:
        return urllib.parse.unquote(text), ""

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

    account_token = urllib.parse.unquote(
        cookies.get("ACCOUNT_TOKEN")
        or cookies.get("account_token")
        or ""
    )
    cred = urllib.parse.unquote(
        cookies.get("SK_OAUTH_CRED_KEY")
        or cookies.get("cred")
        or ""
    )
    return account_token, cred


def format_duration(seconds: int | float) -> str:
    sec = int(max(0, seconds))
    if sec <= 0:
        return "已滿"
    mins = (sec + 59) // 60
    hours, rem_mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}時{rem_mins:02d}分"
    return f"{rem_mins}分"


def _generate_sign(
    path: str,
    query_or_body: str,
    timestamp: str,
    sign_token: str,
    platform: str = SKPORT_PLATFORM,
    v_name: str = SKPORT_VNAME,
) -> str:
    header_json = json.dumps(
        {
            "platform": platform,
            "timestamp": timestamp,
            "dId": "",
            "vName": v_name,
        },
        separators=(",", ":"),
    )
    data_to_sign = f"{path}{query_or_body}{timestamp}{header_json}"
    key = (sign_token or "").encode("utf-8")
    hmac_hex = hmac.new(key, data_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return hashlib.md5(hmac_hex.encode("utf-8")).hexdigest()


def _signed_headers(
    cred: str,
    sign_token: str,
    path: str,
    query_or_body: str = "",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    ts = str(int(time.time()))
    sign = _generate_sign(path, query_or_body, ts, sign_token)
    headers = {
        "cred": cred,
        "platform": SKPORT_PLATFORM,
        "timestamp": ts,
        "vName": SKPORT_VNAME,
        "sign": sign,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://game.skport.com/",
        "Origin": "https://game.skport.com",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if extra:
        headers.update(extra)
    return headers


def _exchange_token_for_cred(sess: requests.Session, account_token: str) -> tuple[str, str]:
    r1 = sess.post(
        "https://as.gryphline.com/user/oauth2/v2/grant",
        json={"token": account_token, "appCode": APP_CODE_ENDFIELD, "type": 0},
        timeout=15,
    )
    r1.raise_for_status()
    j1 = r1.json()
    if j1.get("status", 0) != 0 and j1.get("code", 0) != 0:
        raise RuntimeError(j1.get("msg") or j1.get("message") or f"OAuth grant 失敗：{j1}")
    oauth_code = (j1.get("data") or {}).get("code") or ""
    if not oauth_code:
        raise RuntimeError("OAuth grant 未取得 code，請重新登入取得 ACCOUNT_TOKEN")

    r2 = sess.post(
        "https://zonai.skport.com/web/v1/user/auth/generate_cred_by_code",
        json={"kind": 1, "code": oauth_code},
        timeout=15,
    )
    r2.raise_for_status()
    j2 = r2.json()
    if j2.get("code", 0) != 0:
        raise RuntimeError(j2.get("message") or f"產生 cred 失敗：{j2}")
    d2 = j2.get("data") or {}
    cred = str(d2.get("cred") or "")
    token = str(d2.get("token") or "")
    if not cred:
        raise RuntimeError("SKPORT 未回傳 cred")
    return cred, token


def _refresh_sign_token(sess: requests.Session, cred: str) -> str:
    r = sess.get(
        "https://zonai.skport.com/web/v1/auth/refresh",
        headers={
            "cred": cred,
            "platform": SKPORT_PLATFORM,
            "vName": SKPORT_VNAME,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://game.skport.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        timeout=15,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("code", 0) != 0:
        raise RuntimeError(j.get("message") or f"刷新簽名憑證失敗：{j}")
    return str((j.get("data") or {}).get("token") or "")


def fetch_all(cfg: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    cfg_in = dict(cfg) if cfg is not None else load_skport_config()
    raw_token = str(cfg_in.get("account_token") or "").strip()
    cred = str(cfg_in.get("cred") or "").strip()
    parsed_token, parsed_cred = parse_skport_credential(raw_token)
    account_token = urllib.parse.unquote(
        parsed_token or (raw_token if "=" not in raw_token and ";" not in raw_token else "")
    )
    if parsed_cred and not cred:
        cred = parsed_cred
    cred = urllib.parse.unquote(cred)

    if not account_token and not cred:
        return False, "尚未設定 SKPORT Token / Cookie", load_skport_cache()

    sess = requests.Session()
    try:
        sign_token = ""
        if account_token:
            cred, sign_token = _exchange_token_for_cred(sess, account_token)
        try:
            refreshed = _refresh_sign_token(sess, cred)
            if refreshed:
                sign_token = refreshed
        except Exception:
            if not sign_token:
                raise

        # 取得終末地綁定角色
        bind_path = "/api/v1/game/player/binding"
        r_bind = sess.get(
            f"https://zonai.skport.com{bind_path}",
            headers=_signed_headers(cred, sign_token, bind_path, ""),
            timeout=15,
        )
        r_bind.raise_for_status()
        j_bind = r_bind.json()
        if j_bind.get("code", 0) != 0:
            raise RuntimeError(j_bind.get("message") or f"取得角色綁定失敗：{j_bind}")

        bindings = (j_bind.get("data") or {}).get("list") or []
        role_id = str(cfg_in.get("role_id") or "").strip()
        server_id = str(cfg_in.get("server_id") or "").strip()
        role_info: dict[str, Any] = {}

        chosen_app = None
        for app_item in bindings:
            app_code = str(app_item.get("appCode") or "").lower()
            if "endfield" in app_code:
                chosen_app = app_item
                break
        if chosen_app is None and bindings:
            chosen_app = bindings[0]

        if chosen_app:
            binding_list = chosen_app.get("bindingList") or []
            roles: list[dict[str, Any]] = []
            for b in binding_list:
                nested = b.get("roles")
                if isinstance(nested, list) and nested:
                    roles.extend(nested)
                else:
                    roles.append(b)
            if not roles:
                roles = chosen_app.get("roles") or []
            default_role = None
            for r in roles:
                if r.get("isDefault"):
                    default_role = r
                    break
            if default_role is None and roles:
                default_role = roles[0]
            if default_role:
                if not role_id:
                    role_id = str(default_role.get("roleId") or default_role.get("uid") or "")
                if not server_id:
                    server_id = str(default_role.get("serverId") or default_role.get("channelMasterId") or "1")
                role_info = {
                    "role_id": role_id,
                    "server_id": server_id,
                    "nickname": str(default_role.get("nickName") or default_role.get("nickname") or ""),
                    "level": int(default_role.get("level") or 0),
                    "server_name": str(default_role.get("serverName") or ""),
                }

        if not role_id:
            raise RuntimeError("此 SKPORT 帳號尚未綁定終末地角色")
        if not server_id:
            server_id = "1"

        # 取得終末地即時名片資訊
        card_path = "/api/v1/game/endfield/card/detail"
        query_str = f"roleId={role_id}&serverId={server_id}"
        headers = _signed_headers(
            cred,
            sign_token,
            card_path,
            query_str,
            extra={"sk-game-role": f"3_{role_id}_{server_id}"},
        )
        r_card = sess.get(
            f"https://zonai.skport.com{card_path}?{query_str}",
            headers=headers,
            timeout=15,
        )
        r_card.raise_for_status()
        j_card = r_card.json()
        if j_card.get("code", 0) != 0:
            raise RuntimeError(j_card.get("message") or f"取得終末地資料失敗：{j_card}")

        raw_data = j_card.get("data") or {}
        detail = raw_data.get("detail") if isinstance(raw_data.get("detail"), dict) else raw_data

        dungeon = detail.get("dungeon") or {}
        cur_stamina = int(dungeon.get("curStamina") or 0)
        max_stamina = int(dungeon.get("maxStamina") or 0)
        max_ts = int(dungeon.get("maxTs") or 0)
        rem_sec = max(0, max_ts - int(time.time())) if max_ts > 0 else 0

        daily_m = detail.get("dailyMission") or {}
        cur_daily = int(daily_m.get("dailyActivation") or 0)
        max_daily = int(daily_m.get("maxDailyActivation") or 0)

        bp = detail.get("bpSystem") or {}
        cur_bp = int(bp.get("curLevel") or 0)
        max_bp = int(bp.get("maxLevel") or 0)

        base = detail.get("base") or {}
        if base:
            role_info["nickname"] = str(base.get("name") or role_info.get("nickname") or "")
            role_info["level"] = int(base.get("level") or role_info.get("level") or 0)
            role_info["server_name"] = str(base.get("serverName") or role_info.get("server_name") or "")

        cache: dict[str, Any] = {
            "ok": True,
            "error": "",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "role": role_info,
            "stamina": {
                "current": cur_stamina,
                "max": max_stamina,
                "restore_seconds": rem_sec,
                "restore_text": format_duration(rem_sec),
            },
            "daily_mission": {
                "current": cur_daily,
                "max": max_daily,
            },
            "bp_system": {
                "current": cur_bp,
                "max": max_bp,
            },
        }

        cfg_in["cred"] = cred
        cfg_in["role_id"] = role_id
        cfg_in["server_id"] = server_id
        save_skport_config(cfg_in)
        save_skport_cache(cache)

        nick = role_info.get("nickname") or role_id
        return True, f"SKPORT 連線成功（{nick}）", cache
    except Exception as exc:
        err = str(exc)
        old = load_skport_cache()
        old["ok"] = False
        old["error"] = err
        old["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
        save_skport_cache(old)
        return False, f"SKPORT 取得失敗：{err}", old
