"""GitHub Releases 檢查更新、手動下載更新與自動更新模組"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

import requests

from paths import ROOT
from version import __version__

DEFAULT_GITHUB_REPO = "asjh71525/daily-runner"
CONFIG_PATH = ROOT / "data" / "update_config.json"
DEFAULT_UPDATE_CONFIG: dict[str, Any] = {
    "repo": DEFAULT_GITHUB_REPO,
    "check_on_startup": True,
    "auto_update": False,
}

_GH_URL_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s#?]+)", re.IGNORECASE)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def normalize_repo(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _GH_URL_RE.search(s)
    if m:
        owner, repo = m.group(1), m.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        s = f"{owner}/{repo}"
    if s.endswith(".git"):
        s = s[:-4]
    s = s.strip("/")
    return s if _REPO_RE.match(s) else ""


def load_update_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_UPDATE_CONFIG)
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    if not str(cfg.get("repo", "")).strip() and DEFAULT_GITHUB_REPO:
        cfg["repo"] = DEFAULT_GITHUB_REPO
    return cfg


def save_update_config(cfg: dict[str, Any]) -> None:
    merged = dict(DEFAULT_UPDATE_CONFIG)
    merged.update(cfg)
    merged["repo"] = normalize_repo(str(merged.get("repo", ""))) or str(merged.get("repo", "")).strip()
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".update_cfg_", suffix=".tmp", dir=str(CONFIG_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        os.replace(tmp_name, CONFIG_PATH)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def parse_version(ver: str) -> tuple[int, ...]:
    cleaned = str(ver or "").strip().lstrip("vV")
    nums: list[int] = []
    for part in cleaned.split("."):
        m = re.match(r"^(\d+)", part.strip())
        if not m:
            break
        nums.append(int(m.group(1)))
    return tuple(nums) if nums else (0,)


def is_newer(remote_ver: str, local_ver: str = __version__) -> bool:
    r = parse_version(remote_ver)
    l = parse_version(local_ver)
    length = max(len(r), len(l))
    r_pad = r + (0,) * (length - len(r))
    l_pad = l + (0,) * (length - len(l))
    return r_pad > l_pad


def check_for_updates(repo: str | None = None, timeout: float = 12.0) -> dict[str, Any]:
    cfg = load_update_config()
    target_repo = normalize_repo(repo if repo is not None else str(cfg.get("repo", "")))
    is_frozen = bool(getattr(sys, "frozen", False))
    base_res: dict[str, Any] = {
        "ok": False,
        "error": "",
        "repo": target_repo,
        "current_version": __version__,
        "latest_version": "",
        "has_update": False,
        "release_url": "",
        "release_notes": "",
        "asset_name": "",
        "download_url": "",
        "asset_size": 0,
        "is_frozen": is_frozen,
    }
    if not target_repo:
        base_res["error"] = "尚未設定有效的 GitHub 倉庫（格式：owner/repo）"
        return base_res

    url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"DailyGameRunner/{__version__}",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 404:
            base_res["error"] = "找不到已發布的 Release（請確認倉庫名稱與是否已有 Release）"
            return base_res
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        base_res["error"] = f"檢查更新失敗：{exc}"
        return base_res

    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    latest = tag.lstrip("vV")
    asset_name = ""
    download_url = ""
    asset_size = 0
    for asset in data.get("assets") or []:
        name = str(asset.get("name") or "")
        if name.lower().endswith(".zip") and asset.get("browser_download_url"):
            asset_name = name
            download_url = str(asset["browser_download_url"])
            asset_size = int(asset.get("size") or 0)
            break

    base_res.update(
        {
            "ok": True,
            "latest_version": latest,
            "has_update": bool(latest) and is_newer(latest, __version__),
            "release_url": str(data.get("html_url") or f"https://github.com/{target_repo}/releases"),
            "release_notes": str(data.get("body") or "").strip(),
            "asset_name": asset_name,
            "download_url": download_url,
            "asset_size": asset_size,
        }
    )
    return base_res


def download_and_prepare_zip_update(
    download_url: str,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    tmp_dir = Path(tempfile.mkdtemp(prefix="dgr_update_"))
    zip_path = tmp_dir / "release.zip"
    extract_dir = tmp_dir / "extracted"

    with requests.get(
        download_url,
        headers={"User-Agent": f"DailyGameRunner/{__version__}"},
        stream=True,
        timeout=30,
    ) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        with open(zip_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)
                if on_progress is not None:
                    on_progress(downloaded, total)

    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(extract_dir)

    children = [p for p in extract_dir.iterdir()]
    if len(children) == 1 and children[0].is_dir():
        src_dir = children[0]
    else:
        src_dir = extract_dir

    bat_path = tmp_dir / "apply_update.bat"
    pid = os.getpid()
    bat_lines = [
        "@echo off",
        "chcp 65001 >nul",
        "setlocal",
        f'set "PID={pid}"',
        "set /a TRIES=0",
        ":wait_loop",
        'tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul',
        "if not errorlevel 1 (",
        "    set /a TRIES+=1",
        "    if %TRIES% GEQ 30 goto do_copy",
        "    timeout /t 1 /nobreak >nul",
        "    goto wait_loop",
        ")",
        ":do_copy",
        f'robocopy "{src_dir}" "{ROOT}" /E /R:3 /W:1 /XF config.yaml /XD data logs calib >nul',
        f'start "" "{sys.executable}"',
        f'rmdir /s /q "{tmp_dir}" >nul 2>&1',
    ]
    bat_path.write_text("\r\n".join(bat_lines) + "\r\n", encoding="utf-8")
    return bat_path


def launch_update_script(bat_path: Path) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(["cmd", "/c", str(bat_path)], creationflags=flags)


def apply_git_update() -> tuple[bool, str]:
    if not (ROOT / ".git").exists():
        return False, "目前目錄不是 Git 倉庫，請改用 Release 頁面下載。"
    res = subprocess.run(
        ["git", "pull", "--ff-only"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (res.stdout or res.stderr or "").strip()
    return res.returncode == 0, out or ("更新完成" if res.returncode == 0 else f"git pull exit={res.returncode}")
