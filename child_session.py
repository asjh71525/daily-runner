"""Windows 原生子會話（Child Session）管理、Startup Agent 與本機 TCP 遠端執行客戶端"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import json
import os
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import winreg
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

import psutil

from paths import ROOT

DATA_DIR = ROOT / "data"
CONFIG_PATH = DATA_DIR / "child_session.json"
ENDPOINT_PATH = DATA_DIR / "child_agent_endpoint.json"
LAUNCH_ARM_PATH = DATA_DIR / "child_launch_arm.json"
LAUNCH_ARM_TTL_SECONDS = 120.0
CRED_FALLBACK_PATH = DATA_DIR / "child_cred.bin"
CRED_TARGET = "DailyGameRunner_ChildSession"
SHORTCUT_NAME = "DailyGameRunner-ChildAgent.lnk"
TASK_NAME = "DailyGameRunner-ChildAgent"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "width": 1920,
    "height": 1080,
    "view_only": True,
    "auto_logoff_on_exit": True,
    "auto_close_host_epic": True,
    "close_all_startup_apps": True,
    "startup_guard_sec": 60,
}

EPIC_PROCESS_NAMES = ("epicgameslauncher.exe", "epicwebhelper.exe")

NO_SESSION = 0xFFFFFFFF
_WTS_CLIENT_NAME = 10
_WTS_CONNECT_STATE = 14
_WTS_IS_REMOTE_SESSION = 29
_BS = chr(92)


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


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    _atomic_write_json(CONFIG_PATH, merged)


def arm_child_launch() -> None:
    _atomic_write_json(LAUNCH_ARM_PATH, {"ts": time.time(), "host_pid": os.getpid()})


def is_child_launch_armed(max_age: float = LAUNCH_ARM_TTL_SECONDS) -> bool:
    if not LAUNCH_ARM_PATH.exists():
        return False
    try:
        data = json.loads(LAUNCH_ARM_PATH.read_text(encoding="utf-8"))
        age = time.time() - float(data.get("ts", 0))
        return 0.0 <= age <= max_age
    except Exception:
        return False


def clear_child_launch_arm() -> None:
    try:
        LAUNCH_ARM_PATH.unlink(missing_ok=True)
    except OSError:
        pass


# ----------------------------------------------------------------- Windows Session APIs
def _wts():
    return ctypes.WinDLL("wtsapi32", use_last_error=True)


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def is_child_session_enabled() -> bool:
    enabled = wintypes.BOOL()
    return bool(_wts().WTSIsChildSessionsEnabled(ctypes.byref(enabled)) and enabled.value)


def enable_child_session(enabled: bool = True) -> bool:
    return bool(_wts().WTSEnableChildSessions(bool(enabled)))


def current_session_id() -> int:
    session = wintypes.DWORD()
    k32 = _kernel32()
    k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(session))
    return int(session.value)


def process_session_id(pid: int) -> int | None:
    session = wintypes.DWORD()
    if _kernel32().ProcessIdToSessionId(int(pid), ctypes.byref(session)):
        return int(session.value)
    return None


def child_session_id() -> int | None:
    session = wintypes.ULONG()
    if _wts().WTSGetChildSessionId(ctypes.byref(session)) and session.value != NO_SESSION:
        return int(session.value)
    return None


def _session_info(session: int, info_class: int) -> bytes | None:
    wts = _wts()
    buf = ctypes.c_void_p()
    size = wintypes.DWORD()
    if not wts.WTSQuerySessionInformationW(None, session, info_class, ctypes.byref(buf), ctypes.byref(size)):
        return None
    try:
        return ctypes.string_at(buf, size.value)
    finally:
        wts.WTSFreeMemory(buf)


def in_child_session() -> tuple[bool, str]:
    cur = current_session_id()
    if cur == _kernel32().WTSGetActiveConsoleSessionId():
        return False, "console session"
    remote = _session_info(cur, _WTS_IS_REMOTE_SESSION)
    client = _session_info(cur, _WTS_CLIENT_NAME)
    client_name = client.decode("utf-16-le", errors="ignore").rstrip("\0") if client else ""
    is_remote = bool(remote and remote[0])
    same_computer = client_name.lower() == os.environ.get("COMPUTERNAME", "").lower()
    return is_remote and same_computer, f"remote={is_remote} client={client_name!r}"


def logoff_child_session(wait: bool = False) -> bool:
    sid = child_session_id()
    if sid is None:
        return False
    return bool(_wts().WTSLogoffSession(None, sid, bool(wait)))


def find_host_epic_procs() -> list[psutil.Process]:
    host_sid = current_session_id()
    matched: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in EPIC_PROCESS_NAMES and process_session_id(proc.pid) == host_sid:
                matched.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return matched


def close_host_epic(wait_timeout: float = 4.0) -> int:
    procs = find_host_epic_procs()
    if not procs:
        return 0
    for proc in procs:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(procs, timeout=wait_timeout)
    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return len(procs)


class _USER_INFO_24(ctypes.Structure):
    _fields_ = [
        ("internet_identity", wintypes.BOOL),
        ("flags", wintypes.DWORD),
        ("internet_provider_name", wintypes.LPWSTR),
        ("internet_principal_name", wintypes.LPWSTR),
        ("user_sid", ctypes.c_void_p),
    ]


def sign_in_name() -> str:
    user = os.environ.get("USERNAME", "")
    netapi = ctypes.WinDLL("netapi32")
    buf = ctypes.c_void_p()
    if netapi.NetUserGetInfo(None, user, 24, ctypes.byref(buf)) == 0 and buf:
        try:
            info = ctypes.cast(buf, ctypes.POINTER(_USER_INFO_24)).contents
            if info.internet_identity and info.internet_principal_name:
                return f"{info.internet_provider_name}{_BS}{info.internet_principal_name}"
        finally:
            netapi.NetApiBufferFree(buf)
    return f"{os.environ.get('COMPUTERNAME', '.')}{_BS}{user}"


# ----------------------------------------------------------------- Windows 認證管理員 + DPAPI（純 ctypes，不依賴 pywin32）
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _advapi32_cred():
    lib = ctypes.WinDLL("advapi32", use_last_error=True)
    lib.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    lib.CredWriteW.restype = wintypes.BOOL
    lib.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    lib.CredReadW.restype = wintypes.BOOL
    lib.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    lib.CredDeleteW.restype = wintypes.BOOL
    lib.CredFree.argtypes = [ctypes.c_void_p]
    lib.CredFree.restype = None
    return lib


def _crypt32():
    lib = ctypes.WinDLL("crypt32", use_last_error=True)
    lib.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    lib.CryptProtectData.restype = wintypes.BOOL
    lib.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    lib.CryptUnprotectData.restype = wintypes.BOOL
    return lib


def _local_free(ptr: Any) -> None:
    if ptr:
        k32 = _kernel32()
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p
        k32.LocalFree(ptr)


def _save_password_dpapi(username: str, password: str) -> None:
    raw = json.dumps({"u": username, "p": password}, ensure_ascii=False).encode("utf-8")
    buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()
    if not _crypt32().CryptProtectData(
        ctypes.byref(in_blob), CRED_TARGET, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _local_free(out_blob.pbData)

    CRED_FALLBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cred_", suffix=".tmp", dir=str(CRED_FALLBACK_PATH.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encrypted)
        os.replace(tmp_name, CRED_FALLBACK_PATH)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _load_password_dpapi() -> tuple[str, str]:
    if not CRED_FALLBACK_PATH.exists():
        return "", ""
    try:
        encrypted = CRED_FALLBACK_PATH.read_bytes()
        if not encrypted:
            return "", ""
        buf = (ctypes.c_byte * len(encrypted)).from_buffer_copy(encrypted)
        in_blob = _DATA_BLOB(len(encrypted), buf)
        out_blob = _DATA_BLOB()
        if not _crypt32().CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        ):
            return "", ""
        try:
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _local_free(out_blob.pbData)
        data = json.loads(raw.decode("utf-8"))
        return str(data.get("u") or ""), str(data.get("p") or "")
    except Exception:
        return "", ""


def _delete_password_dpapi() -> None:
    try:
        CRED_FALLBACK_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def save_password(username: str, password: str) -> None:
    try:
        pwd_bytes = str(password).encode("utf-16-le")
        buf = (ctypes.c_byte * len(pwd_bytes)).from_buffer_copy(pwd_bytes) if pwd_bytes else None
        cred = _CREDENTIALW(
            Flags=0,
            Type=_CRED_TYPE_GENERIC,
            TargetName=CRED_TARGET,
            Comment="手遊日活管家子畫面登入憑證",
            CredentialBlobSize=len(pwd_bytes),
            CredentialBlob=buf,
            Persist=_CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=username,
        )
        if not _advapi32_cred().CredWriteW(ctypes.byref(cred), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        _delete_password_dpapi()
    except Exception:
        _save_password_dpapi(username, password)


def load_password() -> tuple[str, str]:
    try:
        adv = _advapi32_cred()
        p_cred = ctypes.POINTER(_CREDENTIALW)()
        if adv.CredReadW(CRED_TARGET, _CRED_TYPE_GENERIC, 0, ctypes.byref(p_cred)) and p_cred:
            try:
                c = p_cred.contents
                user = str(c.UserName or "")
                pwd = ""
                if c.CredentialBlob and c.CredentialBlobSize > 0:
                    raw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
                    pwd = raw.decode("utf-16-le", errors="ignore").rstrip("\0")
                if pwd:
                    return user, pwd
            finally:
                adv.CredFree(p_cred)
    except Exception:
        pass
    return _load_password_dpapi()


def delete_password() -> None:
    try:
        _advapi32_cred().CredDeleteW(CRED_TARGET, _CRED_TYPE_GENERIC, 0)
    except Exception:
        pass
    _delete_password_dpapi()


# ----------------------------------------------------------------- Startup 捷徑管理
def _pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pw = exe.with_name("pythonw.exe")
        if pw.exists():
            return str(pw)
    return shutil.which("pythonw") or sys.executable


def _startup_folder() -> Path:
    from win32com.shell import shell, shellcon

    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, None, 0))


def shortcut_path() -> Path:
    return _startup_folder() / SHORTCUT_NAME


def _target_and_args(elevated: bool = False) -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        return sys.executable, "--child-agent --elevated" if elevated else "--child-agent"
    suffix = " --elevated" if elevated else ""
    return _pythonw(), f'"{Path(__file__).resolve()}" --agent{suffix}'


def is_autostart_installed() -> bool:
    p = shortcut_path()
    if not p.exists():
        return False
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        link = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(p))
        tgt, args = _target_and_args()
        return (
            os.path.normcase(link.TargetPath) == os.path.normcase(tgt)
            and (link.Arguments or "").strip() == args.strip()
        )
    except Exception:
        return False


def install_autostart() -> None:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    p = shortcut_path()
    tgt, args = _target_and_args()
    link = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(p))
    link.TargetPath = tgt
    link.Arguments = args
    link.WorkingDirectory = str(ROOT)
    link.Description = "手遊日活管家子畫面代理（僅在子會話內執行）"
    link.Save()


def remove_autostart() -> bool:
    try:
        shortcut_path().unlink(missing_ok=True)
        return True
    except OSError:
        return False


_EXPLORER_POLICIES_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"


class StartupAppsLogonGuard:
    """在子會話登入期間暫時停用 HKCU/HKLM Run 自啟動程式，逾時、手動釋放或結束時自動還原。"""

    def __init__(self, timeout: float = 60.0):
        self._lock = threading.Lock()
        self._saved: list[tuple[int, str, int | None]] = []
        self._restored = False
        self._timer: threading.Timer | None = None
        self._apply(winreg.HKEY_CURRENT_USER, "DisableCurrentUserRun")
        self._apply(winreg.HKEY_LOCAL_MACHINE, "DisableLocalMachineRun")
        atexit.register(self.restore)
        if timeout > 0:
            self._timer = threading.Timer(timeout, self.restore)
            self._timer.daemon = True
            self._timer.start()

    def _apply(self, root: int, value_name: str) -> None:
        try:
            with winreg.CreateKeyEx(
                root, _EXPLORER_POLICIES_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
            ) as key:
                try:
                    prev, _ = winreg.QueryValueEx(key, value_name)
                    previous: int | None = int(prev)
                except FileNotFoundError:
                    previous = None
                self._saved.append((root, value_name, previous))
                winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, 1)
        except OSError:
            pass

    def restore(self) -> None:
        with self._lock:
            if self._restored:
                return
            self._restored = True
            timer = self._timer
            self._timer = None
            saved = list(self._saved)
            self._saved.clear()
        if timer is not None:
            timer.cancel()
        try:
            atexit.unregister(self.restore)
        except Exception:
            pass
        for root, value_name, previous in saved:
            try:
                with winreg.OpenKey(root, _EXPLORER_POLICIES_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    if previous is None:
                        try:
                            winreg.DeleteValue(key, value_name)
                        except FileNotFoundError:
                            pass
                    else:
                        winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, int(previous))
            except OSError:
                pass


# ----------------------------------------------------------------- Windows 工作排程器（免 UAC 提權）
def _current_user_sid() -> str:
    import win32api
    import win32security

    tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(tok, win32security.TokenUser)[0]
        return win32security.ConvertSidToStringSid(sid)
    finally:
        win32api.CloseHandle(tok)


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _build_elevated_task_xml() -> str:
    from xml.sax.saxutils import escape

    sid = escape(_current_user_sid())
    cmd, args = _target_and_args(elevated=True)
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        f"      <UserId>{sid}</UserId>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{sid}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>HighestAvailable</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{escape(cmd)}</Command>\n"
        f"      <Arguments>{escape(args)}</Arguments>\n"
        f"      <WorkingDirectory>{escape(str(ROOT))}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def is_elevated_task_installed() -> bool:
    res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.returncode == 0


def install_elevated_task() -> tuple[bool, str]:
    xml_text = _build_elevated_task_xml()
    fd, tmp_path = tempfile.mkstemp(prefix="child_agent_task_", suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml_text)
        res = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", tmp_path, "/F"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0:
            remove_autostart()
            return True, ""
        err = (res.stderr or res.stdout or f"schtasks exit={res.returncode}").strip()
        return False, err
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def remove_elevated_task() -> bool:
    res = subprocess.run(
        ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.returncode == 0


def ensure_autostart() -> tuple[str, str]:
    ok, err = install_elevated_task()
    if ok:
        return "task", ""
    install_autostart()
    return "shortcut", err


# ----------------------------------------------------------------- 子會話 Agent
def _kill_tree_in_session(procs: list[psutil.Process], sid: int) -> None:
    targets: list[psutil.Process] = []
    for p in procs:
        try:
            if process_session_id(p.pid) != sid:
                continue
            for c in p.children(recursive=True):
                if process_session_id(c.pid) == sid:
                    targets.append(c)
            targets.append(p)
        except psutil.Error:
            pass
    for p in targets:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(targets, timeout=5)


class _AgentServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _AgentHandler(socketserver.StreamRequestHandler):
    def _send(self, obj: dict[str, Any]) -> None:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.wfile.write(raw)
        self.wfile.flush()

    def handle(self) -> None:
        line = self.rfile.readline()
        if not line:
            return
        try:
            req = json.loads(line.decode("utf-8"))
        except Exception:
            self._send({"ok": False, "error": "invalid json"})
            return

        srv: _AgentServer = self.server  # type: ignore[assignment]
        if req.get("token") != srv.auth_token:  # type: ignore[attr-defined]
            self._send({"ok": False, "error": "unauthorized"})
            return

        cmd = req.get("cmd")
        if cmd == "ping":
            with srv.run_lock:  # type: ignore[attr-defined]
                running = srv.active_proc is not None and srv.active_proc.poll() is None  # type: ignore[attr-defined]
            self._send(
                {
                    "ok": True,
                    "running": running,
                    "pid": os.getpid(),
                    "session_id": current_session_id(),
                }
            )
            return

        if cmd == "shutdown":
            self._send({"ok": True})
            threading.Thread(target=srv.shutdown, daemon=True).start()
            return

        if cmd == "stop":
            my_sid = current_session_id()
            with srv.run_lock:  # type: ignore[attr-defined]
                proc = srv.active_proc  # type: ignore[attr-defined]
            if proc is not None and proc.poll() is None:
                try:
                    _kill_tree_in_session([psutil.Process(proc.pid)], my_sid)
                except psutil.Error:
                    pass
            self._send({"ok": True})
            return

        if cmd == "run":
            game_ids = [str(x) for x in (req.get("game_ids") or []) if str(x).strip()]
            with srv.run_lock:  # type: ignore[attr-defined]
                if srv.active_proc is not None and srv.active_proc.poll() is None:  # type: ignore[attr-defined]
                    self._send({"type": "done", "exit_code": 1, "error": "already running"})
                    return

                if getattr(sys, "frozen", False):
                    cmd_args = [sys.executable, "--daily-cli"]
                else:
                    cmd_args = [sys.executable, str(ROOT / "daily.py")]
                if game_ids:
                    cmd_args.append("run")
                    cmd_args.extend(game_ids)

                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"

                proc = subprocess.Popen(
                    cmd_args,
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                srv.active_proc = proc  # type: ignore[attr-defined]

            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, b""):
                    text = raw_line.decode("utf-8", errors="replace")
                    if text:
                        self._send({"type": "log", "text": text})
                rc = proc.wait()
            except Exception as exc:
                rc = 1
                try:
                    self._send({"type": "log", "text": f"[Agent 錯誤] {exc}\n"})
                except Exception:
                    pass
            finally:
                with srv.run_lock:  # type: ignore[attr-defined]
                    if srv.active_proc is proc:  # type: ignore[attr-defined]
                        srv.active_proc = None  # type: ignore[attr-defined]
            try:
                self._send({"type": "done", "exit_code": int(rc)})
            except Exception:
                pass
            return

        self._send({"ok": False, "error": f"unknown cmd: {cmd}"})


def run_agent(any_session: bool = False, elevated_relaunch: bool = False) -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    is_child, _ = in_child_session()
    if not is_child and not any_session:
        return 0
    if is_child and not any_session and not is_child_launch_armed():
        return 0

    is_admin = False
    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        pass

    if not is_admin and not elevated_relaunch and not any_session:
        if getattr(sys, "frozen", False):
            params = subprocess.list2cmdline(["--child-agent", "--elevated"])
        else:
            params = subprocess.list2cmdline([str(Path(__file__).resolve()), "--agent", "--elevated"])
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(ROOT), 1)
        return 0 if ret > 32 else 1

    if is_child:
        clear_child_launch_arm()

    # 保持子會話喚醒，防止閒置鎖屏導致模擬輸入失效
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
    except Exception:
        pass

    token = secrets.token_hex(16)
    srv = _AgentServer(("127.0.0.1", 0), _AgentHandler)
    srv.auth_token = token  # type: ignore[attr-defined]
    srv.run_lock = threading.Lock()  # type: ignore[attr-defined]
    srv.active_proc = None  # type: ignore[attr-defined]

    port = int(srv.server_address[1])
    _atomic_write_json(
        ENDPOINT_PATH,
        {
            "port": port,
            "token": token,
            "pid": os.getpid(),
            "session_id": current_session_id(),
        },
    )

    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        try:
            ENDPOINT_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


# ----------------------------------------------------------------- 主會話 Client
def load_endpoint() -> dict[str, Any] | None:
    if not ENDPOINT_PATH.exists():
        return None
    try:
        data = json.loads(ENDPOINT_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            return data
    except Exception:
        pass
    return None


def _rpc(cmd: str, payload: dict[str, Any] | None = None, timeout: float = 1.5) -> dict[str, Any] | None:
    ep = load_endpoint()
    if not ep:
        return None
    req = {"cmd": cmd, "token": ep["token"], **(payload or {})}
    try:
        with socket.create_connection(("127.0.0.1", int(ep["port"])), timeout=timeout) as sock:
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return None
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    except Exception:
        return None


def ping_agent(timeout: float = 1.0) -> dict[str, Any] | None:
    res = _rpc("ping", timeout=timeout)
    if res and res.get("ok"):
        return res
    return None


def stop_agent_run() -> bool:
    res = _rpc("stop", timeout=3.0)
    return bool(res and res.get("ok"))


def shutdown_agent() -> bool:
    res = _rpc("shutdown", timeout=2.0)
    return bool(res and res.get("ok"))


def stream_agent_run(game_ids: list[str] | None, on_log: Callable[[str], None]) -> int:
    ep = load_endpoint()
    if not ep:
        on_log("[錯誤] 找不到子會話 Agent，請先連接子畫面並確認 Agent 就緒。\n")
        return 1
    req = {"cmd": "run", "token": ep["token"], "game_ids": list(game_ids or [])}
    exit_code = 1
    try:
        with socket.create_connection(("127.0.0.1", int(ep["port"])), timeout=5.0) as sock:
            sock.settimeout(None)
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "log":
                    on_log(str(msg.get("text") or ""))
                elif mtype == "done":
                    exit_code = int(msg.get("exit_code", 1))
                    if msg.get("error"):
                        on_log(f"[Agent] {msg['error']}\n")
                    break
    except Exception as exc:
        on_log(f"\n[子會話連線中斷] {exc}\n")
        return 1
    return exit_code


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="手遊日活管家子會話代理")
    ap.add_argument("--agent", action="store_true")
    ap.add_argument("--elevated", action="store_true")
    ap.add_argument("--any-session", action="store_true")
    ns = ap.parse_args()
    if ns.agent:
        sys.exit(run_agent(any_session=ns.any_session, elevated_relaunch=ns.elevated))
