"""手遊日活自動排程器

用法：
  python daily.py                 依 config.yaml 依序跑所有 enabled 的遊戲
  python daily.py run ww nte      只跑指定 id（依給定順序）
  python daily.py calibrate ww    校準某款遊戲啟動器的「開始遊戲」按鈕位置

流程（每款遊戲）：
  1. 透過 Epic URI 或啟動器 exe 開啟遊戲啟動器
  2. 在啟動器視窗中找到「開始遊戲」按鈕並點擊（圖片比對，失敗則用校準座標）
  3. 等遊戲視窗出現 → 啟動 ok-xxx 執行指定任務並在完成後自動退出（-t TASK -e）
  4. 等 ok 結束（或超時強制結束）→ 清理遊戲/啟動器程序 → 下一款
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import shlex
import subprocess
import sys
import time
import winreg
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import psutil
import yaml
from PIL import ImageGrab

from paths import ROOT
import tracker

CALIB_DIR = ROOT / "calib"
LOG_DIR = ROOT / "logs"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

try:  # 讓座標與截圖都使用實體像素
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    user32.SetProcessDPIAware()

log = logging.getLogger("daily")


# ----------------------------------------------------------------- 基本工具
def setup_logging() -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"daily_{datetime.now():%Y%m%d}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    log.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)
    return path


def ensure_admin() -> None:
    """ok-script 與遊戲啟動器需要系統管理員權限才能操作；不是的話以 UAC 重新啟動自己。"""
    if ctypes.windll.shell32.IsUserAnAdmin():
        return
    if getattr(sys, "frozen", False):
        params = subprocess.list2cmdline(["--daily-cli", *sys.argv[1:]])
    else:
        params = subprocess.list2cmdline([str(Path(__file__).resolve()), *sys.argv[1:]])
    ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(ROOT), 1)
    if ret <= 32:
        print("需要系統管理員權限，請以系統管理員身分執行。")
        sys.exit(1)
    sys.exit(0)


def keep_awake(on: bool) -> None:
    ES_CONTINUOUS, ES_SYSTEM, ES_DISPLAY = 0x80000000, 0x00000001, 0x00000002
    kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM | ES_DISPLAY if on else 0))


def load_config() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ----------------------------------------------------------------- 程序
def _norm(p: str | None) -> str:
    return os.path.normcase(os.path.abspath(p)) if p else ""


def _current_session_id() -> int:
    sid = wintypes.DWORD()
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid))
    return int(sid.value)


def _process_session_id(pid: int) -> int | None:
    sid = wintypes.DWORD()
    if kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
        return int(sid.value)
    return None


def _has_proc_in_session(name_lower: str, sid: int) -> bool:
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info.get("name") or "").lower() == name_lower and _process_session_id(p.pid) == sid:
                return True
        except (psutil.Error, OSError):
            pass
    return False


def _find_epic_launcher_exe() -> Path | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"com.epicgames.launcher\shell\open\command") as k:
            cmd, _ = winreg.QueryValueEx(k, "")
        parts = shlex.split(str(cmd), posix=False)
        if parts:
            p = Path(parts[0].strip('"'))
            if p.exists():
                return p
    except OSError:
        pass
    fallback = Path(r"C:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe")
    return fallback if fallback.exists() else None


def _ensure_epic_running_in_session(wait_sec: float = 15.0) -> None:
    sid = _current_session_id()
    if _has_proc_in_session("epicgameslauncher.exe", sid):
        return
    epic_exe = _find_epic_launcher_exe()
    if epic_exe is None:
        log.warning("找不到 EpicGamesLauncher.exe，略過預先啟動 Epic")
        return
    log.info(f"預先啟動 Epic Games Launcher（管理員權限）：{epic_exe}")
    subprocess.Popen([str(epic_exe), "-silent"], cwd=str(epic_exe.parent))
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        if _has_proc_in_session("epicwebhelper.exe", sid):
            time.sleep(3.0)
            return
        time.sleep(1.0)


def find_procs(names, under_dir: str | None = None) -> list[psutil.Process]:
    names = {n.lower() for n in names}
    base = _norm(under_dir)
    result = []
    for p in psutil.process_iter(["name", "exe"]):
        try:
            if (p.info["name"] or "").lower() not in names:
                continue
            if base and not _norm(p.info["exe"]).startswith(base):
                continue
            result.append(p)
        except (psutil.Error, OSError):
            pass
    return result


def kill_tree(procs) -> None:
    targets = []
    for p in procs:
        try:
            targets += p.children(recursive=True)
            targets.append(p)
        except psutil.Error:
            pass
    for p in targets:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(targets, timeout=10)


# ----------------------------------------------------------------- 視窗
EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def window_pid(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_rect(hwnd) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def window_title(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def largest_window(pids: set[int], min_w=300, min_h=200):
    """回傳屬於這些 pid 的最大可見頂層視窗。"""
    best, best_area = None, 0

    def cb(hwnd, _):
        nonlocal best, best_area
        if user32.IsWindowVisible(hwnd) and window_pid(hwnd) in pids:
            l, t, r, b = window_rect(hwnd)
            w, h = r - l, b - t
            if w >= min_w and h >= min_h and w * h > best_area:
                best, best_area = hwnd, w * h
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return best


def activate(hwnd) -> None:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.keybd_event(0x12, 0, 0, 0)  # 按一下 Alt，解除前景鎖定
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.5)


def click(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.08)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP


def grab(rect) -> np.ndarray:
    img = ImageGrab.grab(bbox=rect, all_screens=True)
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


# ----------------------------------------------------------------- 啟動器
class Launcher:
    def __init__(self, game: dict):
        self.g = game
        self.calib_file = CALIB_DIR / f"{game['id']}.json"
        self.template_file = CALIB_DIR / f"{game['id']}.png"

    def open(self) -> None:
        launch = self.g["launch"]
        if launch["type"] == "epic":
            log.info("透過 Epic 開啟啟動器")
            os.startfile(launch["uri"])
        else:
            log.info(f"開啟啟動器 {launch['path']}")
            os.startfile(launch["path"])

    def window(self):
        procs = find_procs(self.g["launcher_processes"], self.g.get("launcher_dir"))
        return largest_window({p.pid for p in procs}) if procs else None

    def game_window(self):
        procs = find_procs(self.g["game_processes"])
        return largest_window({p.pid for p in procs}, 640, 360) if procs else None

    def calib(self) -> dict | None:
        if self.calib_file.exists():
            return json.loads(self.calib_file.read_text(encoding="utf-8"))
        return None

    def find_button(self, hwnd) -> tuple[int, int] | None:
        """用模板比對在啟動器視窗中找開始按鈕，回傳螢幕座標。"""
        if not self.template_file.exists():
            return None
        rect = window_rect(hwnd)
        shot = grab(rect)
        tpl = cv2.imdecode(np.fromfile(self.template_file, np.uint8), cv2.IMREAD_COLOR)
        if tpl is None or shot.shape[0] < tpl.shape[0] or shot.shape[1] < tpl.shape[1]:
            return None
        res = cv2.matchTemplate(shot, tpl, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        log.info(f"  按鈕比對分數 {score:.2f}")
        if score < self.g.get("match_threshold", 0.8):
            return None
        return rect[0] + loc[0] + tpl.shape[1] // 2, rect[1] + loc[1] + tpl.shape[0] // 2

    def ratio_point(self, hwnd) -> tuple[int, int] | None:
        c = self.calib()
        if not c:
            return None
        l, t, r, b = window_rect(hwnd)
        return l + int((r - l) * c["rx"]), t + int((b - t) * c["ry"])

    def start_game(self) -> bool:
        """開啟啟動器並點開始，直到遊戲視窗出現。"""
        if self.g["launch"]["type"] == "ok":
            log.info("由 ok 自行啟動遊戲")
            return True
        if self.g["launch"]["type"] == "maa":
            log.info("由 MaaEnd 自行啟動遊戲")
            return True
        if self.g["launch"]["type"] == "od":
            log.info("由 OneDragon 自行啟動遊戲")
            return True
        if self.g["launch"]["type"] == "m7a":
            log.info("由三月七小助手自行啟動遊戲")
            return True
        if self.game_window():
            log.info("遊戲已在執行，略過啟動器")
            return True
        if not self.calib() and not self.template_file.exists():
            log.error(f"尚未校準按鈕，請先執行：python daily.py calibrate {self.g['id']}")
            return False

        self.open()
        deadline = time.time() + self.g.get("launch_timeout_min", 10) * 60
        first_seen = None
        last_click = 0.0
        while time.time() < deadline:
            if self.game_window():
                log.info("偵測到遊戲視窗")
                return True
            hwnd = self.window()
            if not hwnd:
                time.sleep(2)
                continue
            first_seen = first_seen or time.time()
            if time.time() - last_click < 30:  # 點過後給遊戲一點時間啟動
                time.sleep(2)
                continue
            time.sleep(3)  # 讓啟動器畫面載入完成
            activate(hwnd)
            pt = self.find_button(hwnd)
            how = "圖片比對"
            # 圖片比對 60 秒都找不到（例如按鈕文字是「更新」）才用校準座標硬點
            if not pt and time.time() - first_seen > 60:
                pt, how = self.ratio_point(hwnd), "校準座標"
            if pt:
                log.info(f"  點擊開始按鈕（{how}）於 {pt}")
                click(*pt)
                last_click = time.time()
            else:
                time.sleep(3)
        log.error("等待遊戲啟動逾時")
        return False

    def calibrate(self) -> None:
        if not self.window():
            self.open()
            print("正在開啟啟動器，請等它完全載入…")
            for _ in range(120):
                if self.window():
                    break
                time.sleep(1)
        input("\n請確認啟動器已顯示「開始遊戲」按鈕，然後按 Enter。\n"
              "按下後你有 5 秒鐘把滑鼠移到按鈕正中央（不要點擊）…")
        for i in range(5, 0, -1):
            print(f"  {i}…")
            time.sleep(1)
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        hwnd = user32.GetAncestor(user32.WindowFromPoint(pt), 2)  # GA_ROOT
        l, t, r, b = window_rect(hwnd)
        try:
            proc = psutil.Process(window_pid(hwnd))
            pname, pexe = proc.name(), proc.exe()
        except psutil.Error:
            pname, pexe = "?", "?"
        rx, ry = (pt.x - l) / (r - l), (pt.y - t) / (b - t)

        CALIB_DIR.mkdir(exist_ok=True)
        tw, th = 160, 56
        x0, y0 = max(l, pt.x - tw // 2), max(t, pt.y - th // 2)
        tpl = grab((x0, y0, min(r, x0 + tw), min(b, y0 + th)))
        cv2.imencode(".png", tpl)[1].tofile(str(self.template_file))
        self.calib_file.write_text(json.dumps(
            {"process": pname, "title": window_title(hwnd), "rx": rx, "ry": ry,
             "window_size": [r - l, b - t]}, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"\n已儲存：{self.calib_file.name}、{self.template_file.name}")
        print(f"  視窗程序：{pname}  標題：{window_title(hwnd)!r}  大小：{r - l}x{b - t}")
        print(f"  程序路徑：{pexe}")
        print(f"  按鈕相對位置：({rx:.3f}, {ry:.3f})")
        if pname.lower() not in {n.lower() for n in self.g["launcher_processes"]}:
            print(f"  ⚠ {pname} 不在 config.yaml 的 launcher_processes 裡，請把它加進去！")
        if self.g.get("launcher_dir") and not _norm(pexe).startswith(_norm(self.g["launcher_dir"])):
            print(f"  ⚠ 程序路徑不在 launcher_dir（{self.g['launcher_dir']}）底下，請修改 launcher_dir！")


# ----------------------------------------------------------------- ok-script
class OkRunner:
    UPDATE_RESTART_KEYWORDS = (
        "Game update completed",
        "游戏更新完成",
        "遊戲更新完成",
    )

    def __init__(self, cfg: dict):
        self.dir = Path(cfg["dir"])
        base = self.dir / "data" / "apps" / cfg["app"]
        self.python = base / "python" / "pythonw.exe"
        self.work = base / "working"
        self.task = str(cfg["task"])
        self.timeout = cfg.get("timeout_min", 40) * 60
        self.log_file = self.work / "logs" / "ok-script.log"
        self.last_timed_out = False

    def running(self) -> list[psutil.Process]:
        base = _norm(str(self.dir))
        out = []
        for p in psutil.process_iter(["exe"]):
            try:
                if _norm(p.info["exe"]).startswith(base):
                    out.append(p)
            except (psutil.Error, OSError):
                pass
        return out

    def run(
        self,
        kill_existing: bool,
        task_override: str | None = None,
        watch_game_processes: list[str] | None = None,
        game_gone_sec: int = 25,
    ) -> bool:
        self.last_timed_out = False
        if not self.python.exists():
            log.error(f"找不到 {self.python}，請確認 ok 安裝路徑")
            return False
        if existing := self.running():
            if not kill_existing:
                log.error("ok 已在執行中，請先關閉")
                return False
            log.info("關閉已在執行的 ok")
            kill_tree(existing)
            time.sleep(2)

        offset = self.log_file.stat().st_size if self.log_file.exists() else 0
        env = os.environ.copy()
        for k in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "PYTHONSTARTUP"):
            env.pop(k, None)
        env.update(PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")

        task_name = task_override or self.task
        cmd = [str(self.python), str(self.work / "main.py"), "-t", task_name, "-e"]
        log.info(f"啟動 ok：{' '.join(cmd[2:])}")
        proc = subprocess.Popen(cmd, cwd=self.work, env=env)

        deadline = time.time() + self.timeout
        sid = _current_session_id()
        watch_names = {n.lower() for n in (watch_game_processes or []) if n}
        game_seen = False
        game_gone_since: float | None = None

        while proc.poll() is None:
            now = time.time()
            if now >= deadline:
                self.last_timed_out = True
                log.error(f"ok 執行超過 {self.timeout // 60} 分鐘，強制結束")
                kill_tree([psutil.Process(proc.pid)])
                if rem := self.running():
                    kill_tree(rem)
                return False

            if watch_names:
                game_alive = any(_has_proc_in_session(n, sid) for n in watch_names)
                if game_alive:
                    game_seen = True
                    game_gone_since = None
                elif game_seen:
                    game_gone_since = game_gone_since or now
                    recent_log = self._read_log_since(offset)
                    if "Successfully Executed Task" not in recent_log:
                        saw_update = any(k in recent_log for k in self.UPDATE_RESTART_KEYWORDS)
                        threshold = 10 if saw_update else max(10, int(game_gone_sec))
                        if now - game_gone_since >= threshold:
                            reason = (
                                "ok-ww 偵測到遊戲更新且遊戲已關閉"
                                if saw_update
                                else f"遊戲程序已關閉超過 {threshold} 秒且任務未完成"
                            )
                            log.info(f"{reason}，終止目前 ok 程序以觸發重啟")
                            kill_tree([psutil.Process(proc.pid)])
                            if rem := self.running():
                                kill_tree(rem)
                            return False
            time.sleep(3)

        ok = self._log_says_success(offset)
        log.info(f"ok 已結束（exit={proc.returncode}），{'任務成功' if ok else '未偵測到成功訊息'}")
        return ok

    def _read_log_since(self, offset: int) -> str:
        if not self.log_file.exists():
            return ""
        with open(self.log_file, "rb") as f:
            if f.seek(0, 2) >= offset:
                f.seek(offset)
            else:  # 日誌已輪替
                f.seek(0)
            return f.read().decode("utf-8", "ignore")

    def _log_says_success(self, offset: int) -> bool:
        return "Successfully Executed Task" in self._read_log_since(offset)


# ----------------------------------------------------------------- MaaEnd
class MaaRunner:
    def __init__(self, cfg: dict):
        self.dir = Path(cfg["dir"])
        self.exe = self.dir / cfg.get("exe", "MaaEnd.exe")
        self.config_file = self.dir / "config" / "mxu-MaaEnd.json"
        self.instance_id = str(cfg["instance_id"])
        self.history_file = self.dir / "history" / f"{self.instance_id}.json"
        self.timeout = cfg.get("timeout_min", 40) * 60

    def running(self) -> list[psutil.Process]:
        base = _norm(str(self.dir))
        out = []
        for p in psutil.process_iter(["exe"]):
            try:
                if _norm(p.info["exe"]).startswith(base):
                    out.append(p)
            except (psutil.Error, OSError):
                pass
        return out

    def _latest_history_entry(self) -> dict | None:
        if not self.history_file.exists():
            return None
        try:
            items = json.loads(self.history_file.read_text(encoding="utf-8"))
            if isinstance(items, list) and items and isinstance(items[-1], dict):
                return items[-1]
        except Exception:
            pass
        return None

    def _patch_auto_run(self, enable: bool, prev_state: dict | None = None) -> dict | None:
        data = json.loads(self.config_file.read_text(encoding="utf-8"))
        settings = data.setdefault("settings", {})
        if enable:
            saved = {
                "has_id": "autoStartInstanceId" in settings,
                "autoStartInstanceId": settings.get("autoStartInstanceId"),
                "has_run": "autoRunOnLaunch" in settings,
                "autoRunOnLaunch": settings.get("autoRunOnLaunch", False),
            }
            settings["autoStartInstanceId"] = self.instance_id
            settings["autoRunOnLaunch"] = True
            result = saved
        else:
            if prev_state is None:
                return None
            if prev_state.get("has_id"):
                settings["autoStartInstanceId"] = prev_state["autoStartInstanceId"]
            else:
                settings.pop("autoStartInstanceId", None)
            if prev_state.get("has_run"):
                settings["autoRunOnLaunch"] = prev_state["autoRunOnLaunch"]
            else:
                settings.pop("autoRunOnLaunch", None)
            result = None

        tmp = self.config_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_file)
        return result

    def _uses_epic_mode(self) -> bool:
        try:
            data = json.loads(self.config_file.read_text(encoding="utf-8"))
            for inst in data.get("instances") or []:
                if inst.get("id") != self.instance_id:
                    continue
                for task in inst.get("tasks") or []:
                    if task.get("taskName") == "__MXU_PRETASK__LaunchGamePC":
                        ov = task.get("optionValues") or {}
                        return (ov.get("LaunchGamePCRegion") or {}).get("caseName") == "Epic"
        except Exception:
            pass
        return False

    def run(self, kill_existing: bool) -> bool:
        if not self.exe.exists() or not self.config_file.exists():
            log.error(f"找不到 {self.exe} 或 {self.config_file}，請確認 MaaEnd 安裝路徑")
            return False
        if existing := self.running():
            if not kill_existing:
                log.error("MaaEnd 已在執行中，請先關閉")
                return False
            log.info("關閉已在執行的 MaaEnd")
            kill_tree(existing)
            time.sleep(2)

        if self._uses_epic_mode():
            _ensure_epic_running_in_session()

        prev_entry_id = (self._latest_history_entry() or {}).get("id")
        start_wall = time.time()
        prev_state = self._patch_auto_run(True)
        success = False
        proc = subprocess.Popen([str(self.exe)], cwd=self.dir)
        log.info(f"啟動 MaaEnd（實例 {self.instance_id}）")
        try:
            while time.time() - start_wall < self.timeout:
                latest = self._latest_history_entry()
                if latest and latest.get("id") != prev_entry_id and latest.get("endedAt"):
                    time.sleep(5)
                    success = latest.get("result") == "succeeded"
                    log.info(f"MaaEnd 任務結束（result={latest.get('result')}）")
                    break
                if proc.poll() is not None:
                    latest = self._latest_history_entry()
                    if latest and latest.get("id") != prev_entry_id and latest.get("endedAt"):
                        success = latest.get("result") == "succeeded"
                    log.info(f"MaaEnd 已退出（exit={proc.returncode}，{'任務成功' if success else '未完成'}）")
                    break
                time.sleep(3)
            else:
                log.error(f"MaaEnd 執行超過 {self.timeout // 60} 分鐘，強制結束")
        finally:
            if rem := self.running():
                kill_tree(rem)
                time.sleep(2)
            self._patch_auto_run(False, prev_state)
        return success


# ----------------------------------------------------------------- OneDragon (zzz-od)
class OneDragonRunner:
    def __init__(self, cfg: dict):
        self.dir = Path(cfg["dir"])
        self.exe = self.dir / cfg.get("exe", "OneDragon-RuntimeLauncher.exe")
        self.args = [str(a) for a in (cfg.get("args") or ["-o", "-c"])]
        self.timeout = cfg.get("timeout_min", 45) * 60
        self.log_file = self.dir / ".log" / "log.txt"

    def running(self) -> list[psutil.Process]:
        base = _norm(str(self.dir))
        out = []
        for p in psutil.process_iter(["exe"]):
            try:
                if _norm(p.info["exe"]).startswith(base):
                    out.append(p)
            except (psutil.Error, OSError):
                pass
        return out

    def run(self, kill_existing: bool) -> bool:
        if not self.exe.exists():
            log.error(f"找不到 {self.exe}，請確認 OneDragon 安裝路徑")
            return False
        if existing := self.running():
            if not kill_existing:
                log.error("OneDragon 已在執行中，請先關閉")
                return False
            log.info("關閉已在執行的 OneDragon")
            kill_tree(existing)
            time.sleep(2)

        offset = self.log_file.stat().st_size if self.log_file.exists() else 0
        cmd = [str(self.exe), *self.args]
        log.info(f"啟動 OneDragon：{' '.join([self.exe.name, *self.args])}")
        proc = subprocess.Popen(cmd, cwd=self.dir)
        try:
            proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            log.error(f"OneDragon 執行超過 {self.timeout // 60} 分鐘，強制結束")
            kill_tree([psutil.Process(proc.pid)])
            if rem := self.running():
                kill_tree(rem)
            return False

        failed = False
        if self.log_file.exists():
            with open(self.log_file, "rb") as f:
                if f.seek(0, 2) >= offset:
                    f.seek(offset)
                else:
                    f.seek(0)
                text = f.read().decode("utf-8", "ignore")
                if "指令[ 一条龙 ] 执行失败" in text:
                    failed = True
        ok = (proc.returncode == 0) and not failed
        log.info(f"OneDragon 已結束（exit={proc.returncode}），{'任務成功' if ok else '執行失敗或未完成'}")
        return ok


# ----------------------------------------------------------------- March7thAssistant (m7a)
class March7thRunner:
    def __init__(self, cfg: dict):
        self.dir = Path(cfg["dir"])
        self.exe = self.dir / cfg.get("exe", "m7a.exe")
        self.task = str(cfg.get("task", "main")).strip() or "main"
        self.timeout = cfg.get("timeout_min", 45) * 60

    def running(self) -> list[psutil.Process]:
        base = _norm(str(self.dir))
        names = {"m7a.exe", "march7th assistant.exe"}
        out = []
        for p in psutil.process_iter(["name", "exe"]):
            try:
                if (p.info["name"] or "").lower() in names and _norm(p.info["exe"]).startswith(base):
                    out.append(p)
            except (psutil.Error, OSError):
                pass
        return out

    def run(self, kill_existing: bool) -> bool:
        if not self.exe.exists():
            log.error(f"找不到 {self.exe}，請確認三月七小助手安裝路徑")
            return False
        if existing := self.running():
            if not kill_existing:
                log.error("三月七小助手已在執行中，請先關閉")
                return False
            log.info("關閉已在執行的三月七小助手")
            kill_tree(existing)
            time.sleep(2)

        cmd = [str(self.exe), self.task, "--non-interactive", "--after-finish", "None"]
        log.info(f"啟動三月七小助手：{' '.join([self.exe.name, *cmd[1:]])}")
        proc = subprocess.Popen(cmd, cwd=self.dir)
        try:
            proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            log.error(f"三月七小助手執行超過 {self.timeout // 60} 分鐘，強制結束")
            kill_tree([psutil.Process(proc.pid)])
            if rem := self.running():
                kill_tree(rem)
            return False

        ok = proc.returncode == 0
        log.info(f"三月七小助手已結束（exit={proc.returncode}），{'任務成功' if ok else '執行失敗或未完成'}")
        return ok


# ----------------------------------------------------------------- 主流程
def _should_run_nte_pilgrimage(game: dict, cfg: dict) -> tuple[bool, int, int]:
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    prog = tracker.sync_from_ok_logs(cfg)
    week_key, _, _ = tracker.get_cycle_week(reset_hour=reset_hour)
    entry = (
        prog.get("weekly", {})
        .get(week_key, {})
        .get(game["id"], {})
        .get("pilgrimage", {})
    )
    target = 3
    for t in game.get("weekly_tasks") or []:
        if t.get("id") == "pilgrimage":
            target = int(t.get("target", 3))
            break
    cur = int(entry.get("count", 0) or 0)
    return cur < target, cur, target


def _is_daily_target_completed(game: dict, cfg: dict) -> bool:
    prog = tracker.sync_from_ok_logs(cfg)
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    day_key = tracker.get_cycle_date(reset_hour=reset_hour)
    return bool(
        prog.get("daily", {})
        .get(day_key, {})
        .get(game["id"], {})
        .get("auto_daily", {})
        .get("done", False)
    )


def run_game(game: dict, settings: dict) -> bool:
    log.info(f"===== {game['name']} 開始 =====")
    launcher = Launcher(game)
    success = False
    start_ts = time.time()
    try:
        if launcher.start_game():
            wait = (
                0
                if game["launch"]["type"] in ("ok", "maa", "od", "m7a")
                else game.get("game_ready_wait_sec", 30)
            )
            if wait:
                log.info(f"等待遊戲載入 {wait} 秒")
                time.sleep(wait)
            if game.get("runner") == "maa" or "maa" in game:
                success = MaaRunner(game["maa"]).run(settings.get("kill_existing_ok", True))
            elif game.get("runner") == "od" or "od" in game:
                success = OneDragonRunner(game["od"]).run(settings.get("kill_existing_ok", True))
            elif game.get("runner") == "m7a" or "m7a" in game:
                success = March7thRunner(game["m7a"]).run(settings.get("kill_existing_ok", True))
            else:
                ok_cfg = game["ok"]
                runner = OkRunner(ok_cfg)
                watch_procs = game.get("game_processes") if ok_cfg.get("restart_on_game_close") else None
                gone_sec = int(ok_cfg.get("game_gone_sec", 25))
                success = runner.run(
                    settings.get("kill_existing_ok", True),
                    watch_game_processes=watch_procs,
                    game_gone_sec=gone_sec,
                )
                max_retries = max(0, int(ok_cfg.get("max_retries", 0)))
                retry_delay = max(3, int(ok_cfg.get("retry_delay_sec", 15)))
                attempt = 0
                while not success and not runner.last_timed_out and attempt < max_retries:
                    if _is_daily_target_completed(game, load_config()):
                        success = True
                        break
                    attempt += 1
                    log.info(
                        f"{game['name']} 目標尚未完成（可能因遊戲更新關閉），"
                        f"{retry_delay} 秒後重啟 {ok_cfg.get('app', 'ok')}（第 {attempt}/{max_retries} 次重試）"
                    )
                    time.sleep(retry_delay)
                    success = runner.run(
                        True,
                        watch_game_processes=watch_procs,
                        game_gone_sec=gone_sec,
                    )
                if game.get("id") == "nte" and game.get("auto_pilgrimage", False):
                    need, cur, target = _should_run_nte_pilgrimage(game, load_config())
                    if need:
                        p_task = str((game.get("ok") or {}).get("pilgrimage_task") or "AnomalyPilgrimage")
                        log.info(f"異象巡禮本週進度 {cur}/{target} 未滿，自動執行 ok-nte 異象巡禮（{p_task}）")
                        p_ok = runner.run(
                            settings.get("kill_existing_ok", True),
                            task_override=p_task,
                        )
                        success = success and p_ok
                    else:
                        log.info(f"異象巡禮本週已滿（{cur}/{target}），略過異象巡禮")
    except Exception:
        log.exception("執行時發生例外")
    finally:
        cleanup = game.get("cleanup", {})
        if cleanup.get("kill_game", True):
            kill_tree(find_procs(game["game_processes"]))
        if cleanup.get("kill_launcher", True):
            kill_tree(find_procs(game["launcher_processes"], game.get("launcher_dir")))
        try:
            tracker.record_run_result(load_config(), game, success, int(time.time() - start_ts))
        except Exception:
            log.exception("寫入任務進度紀錄失敗")
        time.sleep(3)
    log.info(f"===== {game['name']} {'完成' if success else '失敗'} =====")
    return success


def main() -> None:
    ap = argparse.ArgumentParser(description="手遊日活自動排程器")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="執行（預設）")
    r.add_argument("ids", nargs="*", help="只執行這些遊戲 id")
    c = sub.add_parser("calibrate", help="校準啟動器開始按鈕")
    c.add_argument("id")
    args = ap.parse_args()

    ensure_admin()
    cfg = load_config()
    games = {g["id"]: g for g in cfg["games"]}
    settings = cfg.get("settings", {})

    if args.cmd == "calibrate":
        if args.id not in games:
            sys.exit(f"config.yaml 裡沒有 id={args.id}")
        Launcher(games[args.id]).calibrate()
        input("\n按 Enter 關閉…")
        return

    log_path = setup_logging()
    ids = getattr(args, "ids", None)
    todo = [games[i] for i in ids] if ids else [g for g in cfg["games"] if g.get("enabled", True)]
    results = {}
    keep_awake(True)
    try:
        for g in todo:
            results[g["name"]] = run_game(g, settings)
            if not results[g["name"]] and settings.get("stop_on_failure"):
                log.warning("stop_on_failure=true，中止後續遊戲")
                break
    finally:
        keep_awake(False)
    log.info("總結：" + "、".join(f"{k} {'✔' if v else '✘'}" for k, v in results.items()))
    log.info(f"日誌：{log_path}")


if __name__ == "__main__":
    main()
