"""一鍵打包「手遊日活管家」成免安裝 Windows ZIP（支援版本號遞增，並自動清除所有個人隱私與本機路徑）"""
from __future__ import annotations

import argparse
import copy
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parent
APP_NAME = "手遊日活管家"
BUILD_DIR = ROOT / "build"
DIST_DIR = ROOT / "dist" / APP_NAME
RELEASE_DIR = ROOT / "release"
VERSION_FILE = ROOT / "version.py"

_VER_RE = re.compile(r'^__version__\s*=\s*["\'](\d+\.\d+\.\d+)["\']', re.MULTILINE)

README_TEMPLATE = """\
========================================
  手遊日活管家 v{version}（免安裝版）使用說明
========================================

1. 首次使用設定：
   - 解壓縮整個資料夾後，直接雙擊「手遊日活管家.exe」開啟。
   - 本工具內建完整執行環境，無需另外安裝 Python。

2. 設定遊戲與自動化腳本路徑：
   - 開啟左側「腳本設定」，依您電腦的實際安裝位置瀏覽並設定各腳本資料夾
     （例如 ok-nte、ok-ww、MaaEnd、OneDragon、March7thAssistant）。
   - 不想執行的遊戲可在「總覽與執行」卡片右上角將開關關閉。

3. 連線 HoYoLAB / SKPORT 即時資訊（選用）：
   - 開啟左側「通知與設定」→「HoYoLAB 帳號連線」或「SKPORT 帳號連線」。
   - 點擊「內建視窗登入自動取得」登入後，系統會自動抓取憑證並每 30 分鐘刷新一次。

4. 每日 23:00 未完成提醒 & Email 通知（選用）：
   - 同樣在「通知與設定」中可設定 Windows 桌面通知與 Gmail SMTP 提醒。
   - 本工具不會在背景偷開遊戲，僅在設定時間檢查未完成清單並發出提醒。
"""


def _read_version() -> str:
    if not VERSION_FILE.exists():
        return "1.0.0"
    text = VERSION_FILE.read_text(encoding="utf-8")
    m = _VER_RE.search(text)
    if not m:
        raise ValueError(f"無法從 {VERSION_FILE} 解析 __version__")
    return m.group(1)


def _write_version(ver: str) -> None:
    content = f'"""應用程式版本號"""\n\n__version__ = "{ver}"\n'
    VERSION_FILE.write_text(content, encoding="utf-8")


def _parse_semver(raw: str) -> tuple[int, int, int]:
    cleaned = raw.strip().lstrip("vV")
    parts = cleaned.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"版本號格式必須為 X.Y.Z（例如 1.2.3），收到：{raw!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _resolve_version(bump: str | None, explicit: str | None) -> tuple[str, str]:
    cur = _read_version()
    major, minor, patch = _parse_semver(cur)
    if explicit:
        nxt = ".".join(str(n) for n in _parse_semver(explicit))
    elif bump == "major":
        nxt = f"{major + 1}.0.0"
    elif bump == "minor":
        nxt = f"{major}.{minor + 1}.0"
    elif bump == "patch":
        nxt = f"{major}.{minor}.{patch + 1}"
    else:
        nxt = cur
    return cur, nxt


def _make_ico(src_jpg: Path, dst_ico: Path) -> None:
    dst_ico.parent.mkdir(parents=True, exist_ok=True)
    img = Image.open(src_jpg).convert("RGBA")
    sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(dst_ico, format="ICO", sizes=sizes)


def _scrub_path(val: str) -> str:
    if not val:
        return ""
    s = str(val).strip()
    if len(s) >= 2 and s[1] == ":":
        return ""
    return s


def _build_clean_config(src_yaml: Path, dst_yaml: Path) -> None:
    with open(src_yaml, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    clean = copy.deepcopy(raw)
    for g in clean.get("games", []):
        g["enabled"] = False
        if "icon" in g:
            g["icon"] = _scrub_path(g.get("icon", ""))
        if "launcher_dir" in g:
            g["launcher_dir"] = ""
        launch = g.get("launch")
        if isinstance(launch, dict) and "path" in launch:
            launch["path"] = ""
        for section in ("ok", "maa", "od", "m7a"):
            sec = g.get(section)
            if isinstance(sec, dict) and "dir" in sec:
                sec["dir"] = ""
    with open(dst_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump(clean, f, allow_unicode=True, sort_keys=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="打包手遊日活管家免安裝版 ZIP")
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument(
        "--bump",
        choices=("patch", "minor", "major"),
        help="自動遞增版本號（patch: +0.0.1 / minor: +0.1.0 / major: +1.0.0）",
    )
    grp.add_argument(
        "--version",
        dest="explicit_version",
        help="直接指定版本號（例如 1.2.0 或 v1.2.0）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只預覽版本號與輸出檔名，不修改 version.py 也不執行打包",
    )
    args = parser.parse_args()

    cur_ver, new_ver = _resolve_version(args.bump, args.explicit_version)
    zip_path = RELEASE_DIR / f"DailyGameRunner_v{new_ver}_full.zip"
    patch_zip_path = RELEASE_DIR / f"DailyGameRunner_v{new_ver}_patch.zip"

    if args.dry_run:
        if cur_ver != new_ver:
            print(f"[dry-run] version: {cur_ver} -> {new_ver}")
        else:
            print(f"[dry-run] version: {new_ver}")
        print(f"[dry-run] full output:  {zip_path}")
        print(f"[dry-run] patch output: {patch_zip_path}")
        return

    if cur_ver != new_ver:
        _write_version(new_ver)
        print(f"版本號已更新：{cur_ver} -> {new_ver}")
    else:
        print(f"使用目前版本號：{new_ver}")

    icon_jpg = ROOT / "icon.jpg"
    ico_path = BUILD_DIR / "app_icon.ico"
    if icon_jpg.exists():
        _make_ico(icon_jpg, ico_path)

    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        APP_NAME,
        *(["--icon", str(ico_path)] if ico_path.exists() else []),
        "--hidden-import",
        "PySide6.QtWebEngineWidgets",
        "--hidden-import",
        "PySide6.QtWebEngineCore",
        "--hidden-import",
        "genshin",
        "--hidden-import",
        "winotify",
        "--hidden-import",
        "daily",
        "--hidden-import",
        "notifier",
        "--hidden-import",
        "tracker",
        "--hidden-import",
        "hoyolab_client",
        "--hidden-import",
        "skport_client",
        "--hidden-import",
        "paths",
        "--hidden-import",
        "version",
        "--hidden-import",
        "updater",
        "--hidden-import",
        "child_session",
        "--hidden-import",
        "comtypes",
        "--hidden-import",
        "win32cred",
        "--hidden-import",
        "win32crypt",
        "--hidden-import",
        "win32com.client",
        "--hidden-import",
        "pythoncom",
        "--collect-all",
        "qfluentwidgets",
        "--collect-data",
        "winotify",
        str(ROOT / "app.py"),
    ]
    print("Running PyInstaller...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    # 補齊執行期檔案（無任何個人隱私）
    if icon_jpg.exists():
        shutil.copy2(icon_jpg, DIST_DIR / "icon.jpg")
    _build_clean_config(ROOT / "config.yaml", DIST_DIR / "config.yaml")
    (DIST_DIR / "data").mkdir(exist_ok=True)
    (DIST_DIR / "使用說明.txt").write_text(
        README_TEMPLATE.format(version=new_ver), encoding="utf-8"
    )

    # 打包完整版 ZIP + 輕量增量更新包（僅主程式與說明檔，約 8 MB）
    RELEASE_DIR.mkdir(exist_ok=True)
    for zp in (zip_path, patch_zip_path):
        if zp.exists():
            zp.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(DIST_DIR.rglob("*")):
            if file_path.is_file():
                arcname = Path(APP_NAME) / file_path.relative_to(DIST_DIR)
                zf.write(file_path, arcname.as_posix())
        zf.writestr(f"{APP_NAME}/data/", "")

    patch_files = [f"{APP_NAME}.exe", "使用說明.txt", "icon.jpg"]
    with zipfile.ZipFile(patch_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as pzf:
        for rel in patch_files:
            fp = DIST_DIR / rel
            if fp.is_file():
                pzf.write(fp, f"{APP_NAME}/{rel}")

    full_mb = zip_path.stat().st_size / (1024 * 1024)
    patch_mb = patch_zip_path.stat().st_size / (1024 * 1024)
    print(f"DONE FULL:  {zip_path} ({full_mb:.1f} MB)")
    print(f"DONE PATCH: {patch_zip_path} ({patch_mb:.1f} MB)")


if __name__ == "__main__":
    main()
