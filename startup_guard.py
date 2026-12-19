"""Windows 子畫面登入自啟動保護（HKCU StartupApproved / 啟動資料夾 / 封裝 App / 可選 HKLM）

移植自 StartupGuard（C#），並擴充支援：
1. 原子落盤還原日誌（data/startup_guard_restore.json），避免斷電或強制結束造成永久停用。
2. 獨立監看子行程（--watch-startup-guard），主程式異常退出時自動還原登錄檔。
3. Named Mutex 跨實例互斥與並發修改保護（僅還原仍等於暫存值的項目）。
4. 動態掃描 AppModel\\SystemAppData 所有已啟用之封裝 App 啟動工作。
5. 管理員權限下可選疊加 HKLM DisableLocalMachineRun。
"""
from __future__ import annotations

import atexit
import base64
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg

from paths import ROOT

JOURNAL_PATH = ROOT / "data" / "startup_guard_restore.json"

RESTORE_MUTEX_NAME = r"Local\DailyGameRunner.StartupGuard.Restore.1"
LEASE_MUTEX_NAME = r"Local\DailyGameRunner.StartupGuard.Lease.1"
WATCH_EVENT_PREFIX = r"Local\DailyGameRunner-StartupWatch-"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN32_KEY = r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"
APPROVAL_BASE = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"
APPMODEL_BASE = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\SystemAppData"
EXPLORER_POLICIES_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"

HKCU_ROOT = winreg.HKEY_CURRENT_USER
HKLM_ROOT = winreg.HKEY_LOCAL_MACHINE

EXCLUDED_STARTUP_FILES = {
    "desktop.ini",
    "dailygamerunner-childagent.lnk",
}

_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_SYNCHRONIZE = 0x00100000
_EVENT_MODIFY_STATE = 0x0002
_CSIDL_STARTUP = 0x0007
_MAX_PATH = 260


def _k32():
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    lib.CreateMutexW.restype = wintypes.HANDLE
    lib.ReleaseMutex.argtypes = [wintypes.HANDLE]
    lib.ReleaseMutex.restype = wintypes.BOOL
    lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    lib.WaitForSingleObject.restype = wintypes.DWORD
    lib.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    lib.CreateEventW.restype = wintypes.HANDLE
    lib.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    lib.OpenEventW.restype = wintypes.HANDLE
    lib.SetEvent.argtypes = [wintypes.HANDLE]
    lib.SetEvent.restype = wintypes.BOOL
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.CloseHandle.restype = wintypes.BOOL
    lib.WTSGetActiveConsoleSessionId.argtypes = []
    lib.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    return lib


def wts_active_console_session_id() -> int:
    return int(_k32().WTSGetActiveConsoleSessionId())


def _startup_folder_path() -> Path | None:
    try:
        sh = ctypes.WinDLL("shell32", use_last_error=True)
        sh.SHGetFolderPathW.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
        ]
        sh.SHGetFolderPathW.restype = ctypes.c_long
        buf = ctypes.create_unicode_buffer(_MAX_PATH)
        if sh.SHGetFolderPathW(None, _CSIDL_STARTUP, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return None


def _win_filetime_now() -> int:
    return int((time.time() + 11644473600.0) * 10_000_000)


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


class _NamedMutex:
    """Win32 Named Mutex 封裝，支援逾時等待與非阻塞取得。"""

    def __init__(self, name: str, wait_ms: int = 5000, timeout_msg: str = "等待啟動偏好鎖逾時"):
        self._name = name
        self._wait_ms = int(wait_ms)
        self._timeout_msg = timeout_msg
        self._handle: int | None = None
        self._held = False

    def acquire(self) -> None:
        k32 = _k32()
        handle = k32.CreateMutexW(None, False, self._name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = int(handle)
        res = k32.WaitForSingleObject(handle, self._wait_ms)
        if res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            self._held = True
            return
        err = ctypes.get_last_error()
        k32.CloseHandle(handle)
        self._handle = None
        if res == _WAIT_TIMEOUT:
            raise TimeoutError(self._timeout_msg)
        raise ctypes.WinError(err)

    def release(self) -> None:
        handle = self._handle
        if not handle:
            return
        k32 = _k32()
        if self._held:
            try:
                k32.ReleaseMutex(wintypes.HANDLE(handle))
            except Exception:
                pass
            self._held = False
        try:
            k32.CloseHandle(wintypes.HANDLE(handle))
        except Exception:
            pass
        self._handle = None

    def __enter__(self) -> "_NamedMutex":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


@dataclass
class GuardEntry:
    group: str
    name: str
    before: str | None
    temporary: str | None

    def _reg_root_and_key(self) -> tuple[int, str, str]:
        if self.group in ("Run", "Run32", "StartupFolder"):
            return HKCU_ROOT, f"{APPROVAL_BASE}\\{self.group}", self.name
        if self.group == "App":
            if "\\" not in self.name or "\0" in self.name:
                raise ValueError(f"無效的 App 啟動項目名稱: {self.name}")
            return HKCU_ROOT, f"{APPMODEL_BASE}\\{self.name}", "State"
        if self.group == "HklmPolicy":
            if self.name != "DisableLocalMachineRun":
                raise ValueError(f"不支援的 HklmPolicy 項目: {self.name}")
            return HKLM_ROOT, EXPLORER_POLICIES_KEY, self.name
        raise ValueError(f"啟動設定備份的欄位不符: {self.group}")

    def get_value(self) -> str | None:
        root, key_path, val_name = self._reg_root_and_key()
        try:
            with winreg.OpenKey(root, key_path, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, val_name)
        except FileNotFoundError:
            return None
        if self.group in ("App", "HklmPolicy"):
            return str(int(val))
        if isinstance(val, (bytes, bytearray)):
            return base64.b64encode(bytes(val)).decode("ascii")
        return None

    def write_value(self, value: str | None) -> None:
        root, key_path, val_name = self._reg_root_and_key()
        if self.group == "App":
            if value not in ("1", "2"):
                raise ValueError(f"不支援的封裝 App 啟動狀態: {value}")
            with winreg.OpenKey(root, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, val_name, 0, winreg.REG_DWORD, int(value))
                winreg.FlushKey(k)
        elif self.group == "HklmPolicy":
            with winreg.CreateKeyEx(root, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                if value is None:
                    try:
                        winreg.DeleteValue(k, val_name)
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(k, val_name, 0, winreg.REG_DWORD, int(value))
                winreg.FlushKey(k)
        else:
            with winreg.CreateKeyEx(root, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                if value is None:
                    try:
                        winreg.DeleteValue(k, val_name)
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(k, val_name, 0, winreg.REG_BINARY, base64.b64decode(value))
                winreg.FlushKey(k)

        if self.get_value() != value:
            raise OSError(f"寫入啟動設定後比對失敗: {self.group}/{self.name}")


def _maybe_add_approval_entry(entries: list[GuardEntry], group: str, name: str) -> None:
    if not name or "\0" in name or name.lower() in EXCLUDED_STARTUP_FILES:
        return
    item = GuardEntry(group=group, name=name, before=None, temporary=None)
    item.before = item.get_value()
    if item.before is not None:
        try:
            raw = base64.b64decode(item.before)
        except Exception:
            return
        if not raw or raw[0] not in (2, 6):
            return
    marker = b"\x03\x00\x00\x00" + struct.pack("<Q", _win_filetime_now())
    item.temporary = base64.b64encode(marker).decode("ascii")
    entries.append(item)


def _scan_packaged_apps(entries: list[GuardEntry]) -> None:
    try:
        with winreg.OpenKey(HKCU_ROOT, APPMODEL_BASE, 0, winreg.KEY_READ) as base_key:
            pkg_count, _, _ = winreg.QueryInfoKey(base_key)
            for i in range(pkg_count):
                try:
                    pkg_name = winreg.EnumKey(base_key, i)
                except OSError:
                    continue
                try:
                    with winreg.OpenKey(base_key, pkg_name, 0, winreg.KEY_READ) as pkg_key:
                        task_count, _, _ = winreg.QueryInfoKey(pkg_key)
                        for j in range(task_count):
                            try:
                                task_name = winreg.EnumKey(pkg_key, j)
                                with winreg.OpenKey(pkg_key, task_name, 0, winreg.KEY_READ) as task_key:
                                    state, reg_type = winreg.QueryValueEx(task_key, "State")
                                    if reg_type == winreg.REG_DWORD and int(state) == 2:
                                        entries.append(
                                            GuardEntry(
                                                group="App",
                                                name=f"{pkg_name}\\{task_name}",
                                                before="2",
                                                temporary="1",
                                            )
                                        )
                            except OSError:
                                continue
                except OSError:
                    continue
    except FileNotFoundError:
        return
    except OSError:
        return


def _scan_hklm_policy(entries: list[GuardEntry]) -> None:
    try:
        with winreg.CreateKeyEx(
            HKLM_ROOT, EXPLORER_POLICIES_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
        ) as key:
            try:
                prev, _ = winreg.QueryValueEx(key, "DisableLocalMachineRun")
                before: str | None = str(int(prev))
            except FileNotFoundError:
                before = None
            if before != "1":
                entries.append(
                    GuardEntry(
                        group="HklmPolicy",
                        name="DisableLocalMachineRun",
                        before=before,
                        temporary="1",
                    )
                )
    except OSError:
        pass


def plan_entries(include_hklm: bool = True) -> list[GuardEntry]:
    entries: list[GuardEntry] = []

    for group, run_path in (("Run", RUN_KEY), ("Run32", RUN32_KEY)):
        try:
            with winreg.OpenKey(HKCU_ROOT, run_path, 0, winreg.KEY_READ) as k:
                _, val_count, _ = winreg.QueryInfoKey(k)
                for idx in range(val_count):
                    try:
                        val_name, _, _ = winreg.EnumValue(k, idx)
                        _maybe_add_approval_entry(entries, group, str(val_name))
                    except OSError:
                        continue
        except FileNotFoundError:
            pass
        except OSError:
            pass

    folder = _startup_folder_path()
    if folder and folder.is_dir():
        try:
            for item in folder.iterdir():
                if item.is_file():
                    _maybe_add_approval_entry(entries, "StartupFolder", item.name)
        except OSError:
            pass

    _scan_packaged_apps(entries)
    if include_hklm:
        _scan_hklm_policy(entries)
    return entries


def recover(journal_path: Path | None = None) -> tuple[bool, str]:
    jpath = journal_path or JOURNAL_PATH
    with _NamedMutex(RESTORE_MUTEX_NAME, 5000, "等待啟動偏好還原逾時。"):
        if not jpath.exists():
            return True, "未變更"
        raw_list = json.loads(jpath.read_text(encoding="utf-8"))
        entries = [GuardEntry(**item) for item in raw_list]
        failed = 0
        for e in entries:
            try:
                cur = e.get_value()
                if cur == e.temporary:
                    e.write_value(e.before)
                if e.get_value() != e.before:
                    failed += 1
            except Exception:
                failed += 1
        total = len(entries)
        if failed != 0:
            return False, f"啟動設定已核對 {total - failed}/{total}，有其他變動，已保留備份並停止自動覆寫。"
        jpath.unlink(missing_ok=True)
        return True, f"已還原 {total}/{total} 個啟動項"


def _watcher_cmd(pid: int, watch_id: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--watch-startup-guard", str(pid), watch_id]
    return [sys.executable, str(ROOT / "app.py"), "--watch-startup-guard", str(pid), watch_id]


def watch_main(
    pid_str: str,
    watch_id: str,
    journal_path: Path | None = None,
    max_watch_sec: float = 480.0,
) -> int:
    try:
        pid = int(pid_str)
        if pid <= 0 or len(watch_id) != 32:
            return 2
        uuid.UUID(hex=watch_id)
    except Exception:
        return 2

    jpath = journal_path or JOURNAL_PATH
    k32 = _k32()
    h_proc = k32.OpenProcess(_SYNCHRONIZE, False, pid)
    if not h_proc:
        return 3
    h_event = k32.OpenEventW(_EVENT_MODIFY_STATE | _SYNCHRONIZE, False, WATCH_EVENT_PREFIX + watch_id)
    if not h_event:
        k32.CloseHandle(h_proc)
        return 3

    k32.SetEvent(h_event)
    k32.CloseHandle(h_event)

    start = time.monotonic()
    seen = False
    try:
        while True:
            wait_res = k32.WaitForSingleObject(h_proc, 500)
            if wait_res == _WAIT_OBJECT_0:
                break
            if wait_res != _WAIT_TIMEOUT:
                break
            if jpath.exists():
                seen = True
            elif seen or (time.monotonic() - start > 15.0):
                return 0
            if time.monotonic() - start > max_watch_sec:
                break
    finally:
        k32.CloseHandle(h_proc)

    try:
        recover(jpath)
    except Exception:
        pass
    return 0


class StartupAppsLogonGuard:
    """在子會話登入期間暫停 HKCU 啟動項、啟動資料夾、封裝 App 與可選 HKLM 政策。

    建立時先啟動獨立監看子行程並原子落盤備份，隨後才套用暫存值。
    子畫面就緒後呼叫 mark_logged_in() 才開始倒數 post-login 秒數，避免輸入密碼吃掉時間。
    """

    def __init__(
        self,
        timeout: float = 100.0,
        pre_login_timeout: float = 360.0,
        include_hklm: bool = True,
        journal_path: Path | None = None,
        watcher_cmd_builder=None,
    ):
        self._lock = threading.Lock()
        self._post_login_timeout = max(0.0, float(timeout))
        self._pre_login_timeout = max(0.0, float(pre_login_timeout))
        self._journal_path = journal_path or JOURNAL_PATH
        self._entries: list[GuardEntry] = []
        self._timer: threading.Timer | None = None
        self._logged_in = False
        self._restored = False
        self._restore_result: tuple[bool, str] = (True, "未變更")
        self.count = 0
        self.state = "未變更"

        self._lease = _NamedMutex(
            LEASE_MUTEX_NAME,
            wait_ms=0,
            timeout_msg="另一個專案或視窗正在執行子畫面登入保護。",
        )
        try:
            self._lease.acquire()
        except TimeoutError as exc:
            raise RuntimeError(str(exc)) from exc

        try:
            ok, msg = recover(self._journal_path)
            if not ok:
                raise RuntimeError(msg)

            entries = plan_entries(include_hklm=include_hklm)
            if not entries:
                self.state = "沒有需要暫停的啟動項"
                self._restored = True
                self._lease.release()
                return

            watch_id = uuid.uuid4().hex
            k32 = _k32()
            h_event = k32.CreateEventW(None, True, False, WATCH_EVENT_PREFIX + watch_id)
            if not h_event:
                raise ctypes.WinError(ctypes.get_last_error())

            watcher: subprocess.Popen[bytes] | None = None
            try:
                cmd = (
                    watcher_cmd_builder(os.getpid(), watch_id)
                    if watcher_cmd_builder is not None
                    else _watcher_cmd(os.getpid(), watch_id)
                )
                watcher = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                ev_res = k32.WaitForSingleObject(h_event, 5000)
                if ev_res != _WAIT_OBJECT_0 or watcher.poll() is not None:
                    raise RuntimeError("啟動還原監看程序未就緒，已取消登入保護。")
            finally:
                k32.CloseHandle(h_event)

            try:
                with _NamedMutex(RESTORE_MUTEX_NAME, 5000, "等待啟動偏好寫入鎖逾時。"):
                    _atomic_write_json(self._journal_path, [asdict(e) for e in entries])
                    for item in entries:
                        if item.get_value() != item.before:
                            raise RuntimeError(f"啟動項已變更（{item.group}/{item.name}），已取消登入。")
                        item.write_value(item.temporary)
                    for item in entries:
                        if item.get_value() != item.temporary:
                            raise RuntimeError(f"保護檢查失敗（{item.group}/{item.name}），已取消登入。")
            except Exception:
                try:
                    recover(self._journal_path)
                except Exception:
                    pass
                raise

            self._entries = entries
            self.count = len(entries)
            self.state = f"已暫停 {self.count} 個啟動項"
            atexit.register(self.restore)
            if self._pre_login_timeout > 0:
                self._start_timer_locked(self._pre_login_timeout)
        except Exception:
            self._restored = True
            self._lease.release()
            raise

    def _start_timer_locked(self, delay: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        t = threading.Timer(delay, self.restore)
        t.daemon = True
        t.start()
        self._timer = t

    def mark_logged_in(self) -> None:
        with self._lock:
            if self._restored or self._logged_in or not self._entries:
                return
            self._logged_in = True
            if self._post_login_timeout > 0:
                self._start_timer_locked(self._post_login_timeout)

    def restore(self) -> tuple[bool, str]:
        with self._lock:
            if self._restored:
                return self._restore_result
            self._restored = True
            timer = self._timer
            self._timer = None
            has_entries = bool(self._entries)
        if timer is not None:
            timer.cancel()
        try:
            atexit.unregister(self.restore)
        except Exception:
            pass
        try:
            if has_entries:
                res = recover(self._journal_path)
            else:
                res = (True, "未變更")
        except Exception as exc:
            res = (False, str(exc))
        finally:
            self._lease.release()
        self._restore_result = res
        return res
