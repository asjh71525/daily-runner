"""遊戲情報：版本更新、活動和卡池期限、前瞻直播、兌換碼。

只讀各遊戲官方的公開公告，不登入、不代領。管家的「遊戲情報」頁和桌寵共用 data/game_news_cache.json。
米哈遊的兌換碼官方沒有整理成清單，改用玩家社群維護的 hoyo-codes.seria.moe。
"""
from __future__ import annotations

import ctypes
import gzip
import html
import json
import os
import re
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from paths import ROOT

DATA_DIR = ROOT / "data"
CACHE_PATH = DATA_DIR / "game_news_cache.json"
CLAIMED_PATH = DATA_DIR / "game_news_claimed.json"
LOCK_PATH = DATA_DIR / "game_news.lock"
MAX_AGE = 3 * 3600
MAX_BYTES = 8 * 1024 * 1024
TZ = timezone(timedelta(hours=8))   # 五款的亞洲服都用 UTC+8
DAY = 86400

REDEEM_URL = {
    "hsr": "https://hsr.hoyoverse.com/gift?code={}",
    "zzz": "https://zenless.hoyoverse.com/redemption?code={}",
}
HOME_URL = {
    "nte": "https://nte.perfectworld.com/cn/article/news/index.html",
    "ww": "https://wutheringwaves.kurogames.com/zh-tw/main/news",
    "ef": "https://endfield.gryphline.com/zh-tw/news",
    "zzz": "https://zenless.hoyoverse.com/zh-tw/news",
    "hsr": "https://hsr.hoyoverse.com/zh-tw/news",
}


# ---------------------------------------------------------------- 讀取
def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "x-rpc-language": "zh-tw", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("回應太大")
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        for _ in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:   # 另一邊剛好在讀
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def to_traditional(text: str) -> str:
    """簡體逐字轉繁體（Windows 內建），異環官網只有簡體"""
    try:
        fn = ctypes.windll.kernel32.LCMapStringEx
        buf = ctypes.create_unicode_buffer(len(text) * 2 + 1)
        n = fn("zh-TW", 0x04000000, text, len(text), buf, len(buf), None, None, 0)
        return buf[:n] if n else text
    except (AttributeError, OSError):
        return text


def text_lines(source: str) -> list[str]:
    source = re.sub(r"<(script|style)\b.*?</\1>", "", source, flags=re.S | re.I)
    source = re.sub(r"<(?:br|/p|/div|/li|/h\d|/tr|/td)\b[^>]*>", "\n", source, flags=re.I)
    source = re.sub(r"<[^>]+>", "", source)
    return [s for s in (re.sub(r"\s+", " ", html.unescape(x)).strip() for x in source.split("\n")) if s]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", html.unescape(text or "")))).strip()


# ---------------------------------------------------------------- 從公告內文找時間
_DATE = r"(?:(20\d\d)\s*[年/.-]\s*)?(\d{1,2})\s*[月/.-]\s*(\d{1,2})\s*日?"
_TIME = r"\s*(\d{1,2})[:：](\d{2})(?:[:：]\d{2})?"
_WHEN = re.compile(_DATE + _TIME)
_RANGE = re.compile(r"(?P<left>[^~～]{2,60}?)\s*[~～–—-]+\s*(?P<right>" + _DATE + _TIME + r"|[^~～]{0,8}版本更新維護前)")
_LABEL = re.compile(r"^[\s✦●■·•◆※▼▌/【]*(?:活動|開放|開啟|預約|領取|喚取|尋訪|躍遷|投稿)[^：:，。更]{0,8}時間")
_SKIP_LABEL = re.compile(r"折扣|在售|維護|補償|公示|評選|發獎")
_NUMBER = r"^[\s✦●■·•◆○]*(?:(?:\d{1,2}\s*[.、](?!\d)|[一二三四五六七八九十]+、)\s*)?"
_HEAD = re.compile(r"^[\s✦●■·•◆○]*(?:\d+\s*[.、]\s*|[一二三四五六七八九十]+、)?(?=.*[「\[<《]).{2,60}$")
_GACHA = re.compile(r"喚取|尋訪|申領|躍遷|頻道|弧盤|棋盤|研募|返場|城募|[SＳ5５]\s*[級星]角色|限定角色")
_SHOP = re.compile(r"商城|商店|充值|儲值|禮包|時裝|掉寶|徵集|投稿|創作|問卷")
_LIVE = re.compile(r"前瞻|特別節目|版本直播|開發組通訊")
_CODE = re.compile(r"兌換碼\s*[：:】]?\s*[「【\[]?\s*([A-Z0-9]{6,20})(?![A-Za-z0-9])")


def _stamp(m: re.Match, near: float, offset: int = 1) -> float | None:
    """月日沒寫年份時，取最接近公告日期的那一年"""
    y, mo, d, h, mi = m.groups()[offset - 1:offset + 4]
    h, plus = (0, 1) if int(h) == 24 else (int(h), 0)
    base = datetime.fromtimestamp(near, TZ)
    found = []
    for year in ([int(y)] if y else [base.year - 1, base.year, base.year + 1]):
        try:
            found.append((datetime(year, int(mo), int(d), h, int(mi), tzinfo=TZ) + timedelta(days=plus)).timestamp())
        except ValueError:
            pass
    return min(found, key=lambda t: abs(t - near)) if found else None


def first_time(text: str, near: float) -> float | None:
    m = _WHEN.search(text)
    return _stamp(m, near) if m else None


def _first_day(text: str, published: float) -> float:
    """「12月23日版本更新後」只有日期，當成那天中午；連日期都沒有就用公告的時間"""
    m = None if re.search(r"\d\.\d+\s*版本", text) else re.search(_DATE, text)   # 「3.4版本更新後」不是 3 月 4 日
    return (_stamp(re.match(_WHEN, m[0].rstrip() + " 12:00"), published) if m else None) or published


def _is_heading(line: str) -> bool:
    bare = re.sub(r"「.*」|『.*』|\[.*?\]|<.*?>|《.*?》", "", line)   # 名稱裡可以有「！」「：」
    return bool(_HEAD.match(line)) and not re.search(r"[：:。！]|期間", bare) and not _LABEL.match(line)


def _ranges(lines: list[str], i: int) -> list[re.Match]:
    """第 i 行是「活動時間」：時間可能在同一行、下一行，或分伺服器列好幾行（只取亞洲服那幾行）"""
    body = lines[i].split("：", 1)[1] if "：" in lines[i] else ""
    if m := _RANGE.search(body):
        return [m]
    found = []
    for line in lines[i + 1:i + 6]:
        if m := _RANGE.search(line):
            found.append(m)
        elif found or not re.search(r"亞洲|Asia|伺服器", line):
            break
    return found


def extract_events(lines: list[str], title: str, published: float, url: str) -> list[dict]:
    """內文裡「活動時間：開始 ~ 結束」的各個活動。結束只寫「版本更新維護前」的，end 是 None"""
    out = []
    heads = [j for j, line in enumerate(lines) if _is_heading(line)]
    for i, line in enumerate(lines):
        if not _LABEL.match(line) or _SKIP_LABEL.search(line[:16]):
            continue
        top = max((j for j in heads if i - 8 < j < i), default=None)
        name = re.sub(_NUMBER, "", lines[top]) if top is not None else title
        if _SHOP.search(name) or re.search(r"版本更新(?:說明)?$|版本內容說明", name):
            continue
        # 卡池用限定角色、武器的名字，只在這個活動自己的段落裡找
        below = min((j for j in heads if j > i), default=len(lines))
        around = " ".join(lines[(i - 4 if top is None else top):min(below, i + 4)] if i >= 4 or top is not None else lines[:min(below, i + 4)])
        kind = "gacha" if _GACHA.search(name) else "event"
        if kind == "gacha":
            star = re.search(r"[65]星\s*(?:幹員|角色|武器|弧盤)\s*[「【]([^」】]+)", around) or re.search(r"[「\[]([^」\]]+)", name)
            name = star[1] if star else name
        for m in _ranges(lines, i):
            w = _WHEN.search(m["right"])
            out.append({"kind": kind, "title": _tidy(name), "start": first_time(m["left"], published) or _first_day(m["left"], published),
                        "end": _stamp(w, published) if w else None, "url": url})
    return out


def _tidy(name: str) -> str:
    name = re.sub(r"說明$|(?<=」)更新$|^活動預告\s*[|｜]\s*|即將開啟！?$", "", name.strip()).strip()
    return name[:60]


def _maintenance(lines: list[str], published: float) -> tuple[float, float] | None:
    """版本更新維護的開始和結束。只看寫了維護時間的那幾行，補償領取條件裡的時間不算"""
    for i, s in enumerate(lines):
        if not re.search(r"維護|停服", s) or "補償" in s:
            continue
        text = s + " " + (lines[i + 1] if i + 1 < len(lines) else "")
        if start := _WHEN.search(text):
            a = _stamp(start, published)
            tail = re.match(r"[^\d~～–—-]{0,8}[~～–—-]+\s*(?:" + _DATE + r")?" + _TIME, text[start.end():])
            if a and tail:
                h, mi = int(tail[4]), int(tail[5])
                day = datetime.fromtimestamp(a, TZ)
                b = day.replace(hour=h % 24, minute=mi).timestamp()
                return a, b if b > a else b + DAY
    return None


def _live_from(title: str, text: str, published: float, url: str) -> dict | None:
    if _LIVE.search(title) and re.search(r"預告|即將|直播|開播|節目", title + text[:300]) and (at := first_time(text, published)) and at >= published - 3600:
        return {"title": title[:60], "start": at, "url": url}
    return None


# ---------------------------------------------------------------- 各遊戲
def _blank() -> dict:
    return {"items": [], "live": None, "version": {}, "codes": [], "news": []}


def _ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()


_HOYO = {
    "hsr": ("https://sg-hkrpg-api.hoyoverse.com/common/hkrpg_global/announcement/api/{}?game=hkrpg&game_biz=hkrpg_global&lang=zh-tw"
            "&region=prod_official_asia&platform=pc&bundle_id=hkrpg_global&level=70&uid=800000000&channel_id=1", 6, "hkrpg"),
    "zzz": ("https://sg-announcement-static.hoyoverse.com/common/nap_global/announcement/api/{}?game=nap&game_biz=nap_global&lang=zh-tw"
            "&region=prod_gf_jp&platform=pc&bundle_id=nap_global&level=60&uid=1300000000&channel_id=1", 8, "nap"),
}
_HOYO_SKIP = re.compile(r"公平營運|改善|已知問題|FAQ|社群媒體|相關問題|攻略|OST|專題展示|加入邀請|任務說明|新劇情|回歸")


def _announcements(url: str) -> tuple[dict, dict[int, tuple[float, float]]]:
    """公告清單和各公告的起訖。伺服器偶爾把部分時間用歐美時區回傳（標示仍是 +8），會早好幾個小時，所以讀三次取最晚的"""
    times: dict[int, tuple[float, float]] = {}
    listing: dict = {}
    for i in range(3):
        try:
            listing = json.loads(_get(url))["data"]
        except (OSError, ValueError, KeyError):
            if not listing and i == 2:
                raise
            continue
        for a in _all_ann(listing):
            old = times.get(a["ann_id"], (0, 0))
            times[a["ann_id"]] = max(old[0], _ts(a["start_time"])), max(old[1], _ts(a["end_time"]))
    return listing, times


def _all_ann(listing: dict) -> list[dict]:
    groups = listing["list"] + [t for p in listing.get("pic_list") or [] for t in p.get("type_list") or []]
    return [a for g in groups for a in g["list"]]


def _checked_end(end: float, text: str) -> float:
    """三次都拿到歐美時區時的保險：內文寫了晚 1 到 14 小時的時間，就是內文那個才對"""
    written = [t for m in _WHEN.finditer(text) if (t := _stamp(m, end))]
    later = [t for t in written if 3600 <= t - end <= 14 * 3600]
    return min(later) if later and end not in written else end


def fetch_hoyo(gid: str, now: float) -> dict:
    base, forum, code_game = _HOYO[gid]
    out = _blank()
    listing, times = _announcements(base.format("getAnnList"))
    content = json.loads(_get(base.format("getAnnContent")))["data"]
    body = {a["ann_id"]: text_lines(html.unescape(a.get("content") or "")) for a in content["list"] + (content.get("pic_list") or [])}
    posts = []
    for kind in (1, 3):
        try:
            posts += [x["post"] for x in json.loads(_get(
                f"https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids={forum}&page_size=20&type={kind}"))["data"]["list"]]
        except (OSError, ValueError, KeyError, TypeError):
            pass   # 論壇只用來補連結和近期消息
    link = {_clean(p["subject"]): f"https://www.hoyolab.com/article/{int(p['post_id'])}" for p in posts}
    for a in _all_ann(listing):
        title = _clean(a["title"])
        if not title:
            continue
        (start, end), lines = times[a["ann_id"]], body.get(a["ann_id"], [])
        url, text = link.get(title, HOME_URL[gid]), " ".join(lines)
        end = _checked_end(end, text)
        if live := _live_from(title, text, start, url):
            out["live"] = live
        elif m := re.match(r"(\d+\.\d+)版本(「[^」]+」)(?:版本)?更新(?:說明|公告)", title):
            kept = re.search(r"持續時間[^。]{0,40}?-\s*" + _DATE + _TIME, text)
            out["version"] = {"name": f"{m[1]} {m[2]}", "until": _stamp(kept, start) if kept else end}
        elif end - now < 60 * DAY and not _HOYO_SKIP.search(title) and not _SHOP.search(title):
            # 公告比活動早貼出來，內文有寫時間就用內文的
            real = next((e for e in extract_events(lines, title, start, url) if e["end"] and abs(e["end"] - end) < 2 * DAY), None)
            out["items"].append({"kind": "gacha" if _GACHA.search(title) else "event", "title": _tidy(title),
                                 "start": max(start, real["start"]) if real else start, "end": end, "url": url})
    for p in posts:
        title, at = _clean(p["subject"]), float(p["created_at"])
        out["live"] = out["live"] or _live_from(title, _clean(p.get("content") or ""), at, link[title])
        out["news"].append({"title": title, "ts": at, "url": link[title]})
    try:
        codes = json.loads(_get(f"https://hoyo-codes.seria.moe/codes?game={code_game}"))["codes"]
        out["codes"] = [{"code": c["code"], "note": _clean(c.get("rewards") or "").replace("*", "×").replace(";", "、")[:80], "order": int(c["id"])}
                        for c in codes if c.get("status") == "OK" and re.fullmatch(r"[A-Za-z0-9]{4,24}", str(c.get("code")))]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        out["code_error"] = str(exc)[:120]
    return out


def _from_articles(out: dict, articles: list[dict], now: float) -> dict:
    """articles：title、ts、url、lines，新的在前。鳴潮、異環、終末地共用"""
    for a in articles:
        title, at, lines = a["title"], a["ts"], a["lines"]
        text = " ".join(lines)
        name = re.search(r"(\d+\.\d+)版本", title) or re.search(r"(\d+\.\d+)版本", text[:200])
        quoted = re.search(r"「([^」]+)」", title)
        if quoted and re.search(r"版本(?:內容|更新)?(?:說明|公告)|更新公告|維護預告", title):
            label = " ".join(x for x in (name[1] if name else "", f"「{quoted[1]}」") if x)
            when = _maintenance(lines, at)
            if when and when[1] > now:
                out["version"].setdefault("next_name", label)
                out["version"].setdefault("until", when[0])
            elif "name" not in out["version"]:
                out["version"]["name"] = label
        out["live"] = out["live"] or _live_from(title, text, at, a["url"])
        out["items"] += extract_events(lines, title, at, a["url"])
        out["codes"] += [{"code": c, "note": title[:60], "order": int(at)} for c in _CODE.findall(text)]
    return out


def _fetch_many(build, wanted: list) -> list[dict]:
    def one(x):
        try:
            return build(x)
        except (OSError, ValueError, KeyError, TypeError):
            return None   # 一篇讀不到不影響其他篇
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(one, wanted))
    if wanted and not any(got):
        raise ValueError("公告內文都讀不到")
    return [g for g in got if g]


def fetch_ww(_gid: str, now: float) -> dict:
    base = "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/"
    menu = [a for a in json.loads(_get(base + "ArticleMenu.json")) if _ts(a["startTime"]) <= now]
    menu.sort(key=lambda a: a["startTime"], reverse=True)
    out = _blank()
    row = lambda a: {"title": _clean(a["articleTitle"]), "ts": _ts(a["startTime"]),
                     "url": f"https://wutheringwaves.kurogames.com/zh-tw/main/news/detail/{int(a['articleId'])}"}
    out["news"] = [row(a) for a in menu[:40]]
    want = [a for a in menu if now - _ts(a["startTime"]) < 50 * DAY
            and re.search(r"內容說明|喚取|活動|週期|維護|前瞻|直播|兌換碼", a["articleTitle"]) and not re.search(r"獲獎|徵集|Mycard", a["articleTitle"])][:16]
    build = lambda a: {**row(a), "lines": text_lines(json.loads(_get(f"{base}article/{int(a['articleId'])}.json"))["articleContent"])}
    return _from_articles(out, _fetch_many(build, want), now)


def fetch_nte(_gid: str, now: float) -> dict:
    host = "https://nte.perfectworld.com"
    rows: dict[str, dict] = {}
    for page in ("index", "gamenews/index", "gamebroad/index", "gameevent/index"):
        for path, inner in re.findall(r'href="(/cn/article/news/\w+/\d{8}/\d+\.html)"[^>]*>(.*?)</a>', _get(f"{host}/cn/article/news/{page}.html"), re.S):
            title, date = re.search(r'class="title">(.*?)</h2>', inner, re.S), re.search(r'class="date">([\d-]+)', inner)
            if title and date:
                rows[path] = {"title": to_traditional(_clean(title[1])), "ts": _ts(date[1] + " 00:00:00"), "url": host + path}
    news = sorted((r for r in rows.values() if "處罰公示" not in r["title"]), key=lambda r: r["ts"], reverse=True)
    if not news:
        raise ValueError("官網改版了，找不到公告")
    out = _blank()
    out["news"] = news
    want = [r for r in news if now - r["ts"] < 50 * DAY and not re.search(r"創作|徵集|預下載", r["title"])][:12]
    return _from_articles(out, _fetch_many(lambda r: {**r, "lines": text_lines(to_traditional(_get(r["url"])))}, want), now)


def fetch_ef(_gid: str, now: float) -> dict:
    page = _get(HOME_URL["ef"])
    data = "".join(json.loads(f'"{x}"') for x in re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, re.S))
    at = data.find('"bulletins":')
    if at < 0:
        raise ValueError("官網改版了，找不到公告")
    rows = [{"title": _clean(b["title"]), "ts": float(b["displayTime"]), "url": f"{HOME_URL['ef']}/{int(b['cid']):04d}"}
            for b in json.JSONDecoder().raw_decode(data[at + 12:])[0]]
    rows.sort(key=lambda r: r["ts"], reverse=True)
    out = _blank()
    out["news"] = rows
    want = [r for r in rows if now - r["ts"] < 50 * DAY and not re.search(r"創作分享|工具", r["title"])]
    return _from_articles(out, _fetch_many(lambda r: {**r, "lines": text_lines(_get(r["url"]))}, want), now)


FETCHERS = {"nte": fetch_nte, "ww": fetch_ww, "ef": fetch_ef, "zzz": fetch_hoyo, "hsr": fetch_hoyo}


# ---------------------------------------------------------------- 整理和快取
def _finish(new: dict, old: dict, now: float) -> dict:
    items, seen, pools = [], set(), {}
    for e in new["items"]:
        if e["end"] is not None and (e["end"] <= now or e["end"] - now > 90 * DAY):
            continue
        if e["end"] is None and now - e["start"] > 45 * DAY:
            continue
        key = re.sub(r"\W", "", e["title"])
        if key in seen:
            continue
        seen.add(key)
        if e["kind"] == "gacha" and len(e["title"]) <= 14:   # 同時結束的卡池合成一行
            if pool := pools.get((e["start"], e["end"])):
                pool["title"] += "、" + e["title"]
                continue
            pools[(e["start"], e["end"])] = e
        items.append(e)
    new["items"] = sorted(items, key=lambda e: (e["end"] is None, e["end"] or 0))
    if new["live"] and now - new["live"]["start"] > 6 * 3600:
        new["live"] = None
    if (new["version"].get("until") or now + 1) <= now:
        new["version"].pop("until", None)
        new["version"].pop("next_name", None)
    first = {c["code"]: c.get("seen", now) for c in old.get("codes", [])}
    known = bool(old)   # 第一次讀到的碼不算「新的」
    codes = {c["code"]: {**c, "seen": first.get(c["code"], now if known else 0)} for c in new["codes"]}
    new["codes"] = sorted(codes.values(), key=lambda c: c["order"], reverse=True)[:12]
    dedup = {n["url"]: n for n in new["news"]}
    new["news"] = sorted(dedup.values(), key=lambda n: n["ts"], reverse=True)[:12]
    return {**new, "updated": now, "error": None}


def load_cache() -> dict:
    data = _read_json(CACHE_PATH, {})
    return data if isinstance(data.get("games"), dict) else {"updated": 0, "games": {}}


def is_stale(cache: dict, max_age: float = MAX_AGE) -> bool:
    return not 0 <= time.time() - float(cache.get("updated") or 0) < max_age


def _take_lock() -> bool:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - LOCK_PATH.stat().st_mtime > 120:
            LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        os.close(os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except OSError:
        return False


def refresh(force: bool = False) -> dict:
    """讀一次全部遊戲並寫進快取。某一款讀不到就留著舊的，error 寫原因。另一個程式正在讀時直接回傳目前的快取"""
    cache = load_cache()
    if not force and not is_stale(cache) or not _take_lock():
        return cache
    try:
        now, old = time.time(), cache["games"]

        def one(gid: str) -> dict:
            try:
                return _finish(FETCHERS[gid](gid, now), old.get(gid) or {}, now)
            except Exception as exc:   # 對方改版時什麼錯都可能，不能拖垮其他遊戲
                return {**_blank(), **(old.get(gid) or {}), "error": f"{type(exc).__name__}: {exc}"[:160]}

        with ThreadPoolExecutor(len(FETCHERS)) as pool:
            games = dict(zip(FETCHERS, pool.map(one, FETCHERS)))
        failed = all(g["error"] for g in games.values())
        cache = {"updated": now - MAX_AGE + 900 if failed else now, "games": games}   # 全部讀不到（多半是沒網路）：15 分鐘後再試
        _write_json(CACHE_PATH, cache)
        return cache
    finally:
        LOCK_PATH.unlink(missing_ok=True)


def load_claimed() -> set[str]:
    return {str(x) for x in _read_json(CLAIMED_PATH, [])}


def set_claimed(gid: str, code: str, on: bool) -> None:
    codes = load_claimed()
    (codes.add if on else codes.discard)(f"{gid}:{code}")
    _write_json(CLAIMED_PATH, sorted(codes))


# ---------------------------------------------------------------- 顯示用的文字
_WEEK = "一二三四五六日"


def when_text(ts: float, now: float) -> str:
    t, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now).date()
    days = (t.date() - today).days
    day = {0: "今天", 1: "明天"}.get(days) or f"{t.month}/{t.day}（{_WEEK[t.weekday()]}）"
    return f"{day} {t:%H:%M}"


def left_text(ts: float, now: float) -> str:
    sec = max(0, ts - now)
    if sec >= 2 * DAY:
        return f"剩 {int(sec // DAY)} 天"
    return f"剩 {int(sec // 3600)} 小時" if sec >= 3600 else f"剩 {int(sec // 60) + 1} 分鐘"


def new_codes(gid: str, game: dict, claimed: set[str]) -> list[dict]:
    return [c for c in game.get("codes", []) if f"{gid}:{c['code']}" not in claimed]


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    result, clock = refresh(force=True), time.time()
    for g, d in result["games"].items():
        print(f"\n== {g} {d['version']} error={d['error']} live={d['live']}")
        for e in d["items"]:
            print("  ", e["kind"], e["title"], "|", when_text(e["start"], clock), "→", when_text(e["end"], clock) if e["end"] else "版本更新前")
        print("   codes", [c["code"] for c in d["codes"]], "news", len(d["news"]))
