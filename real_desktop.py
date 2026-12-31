"""跳出封裝 App 的隔離環境。

從封裝 App（例如 Claude 桌面版，或由它叫起來的桌寵）開出來的程式，連同提權後的子程序，寫進 HKCU 的東西都只進到那個 App
自己的副本，子畫面登入時的檔案總管看不到，自啟動保護就會無效。由桌面的檔案總管代為啟動，就會用真正的登錄檔。
"""
from __future__ import annotations

import subprocess
import uuid
import winreg

_KEY = r"Software\DailyGameRunnerProbe"
_HKEY_USERS = 0x80000003


def _read_from_outside(name: str) -> bool:
    """請 WMI 服務（在隔離環境外）看看那個機碼在不在"""
    import win32api
    import win32com.client
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
    reg = win32com.client.GetObject(r"winmgmts:{impersonationLevel=impersonate}!\\.\root\default:StdRegProv")
    args = reg.Methods_("GetStringValue").InParameters.SpawnInstance_()
    args.hDefKey, args.sSubKeyName, args.sValueName = _HKEY_USERS, f"{sid}\\{_KEY}", name
    return reg.ExecMethod_("GetStringValue", args).ReturnValue == 0


def registry_is_private() -> bool:
    """這個程式寫的 HKCU 是不是只有自己看得到。查不出來就當作不是，照原本的方式走"""
    name = uuid.uuid4().hex
    try:
        import pythoncom

        pythoncom.CoInitialize()
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, "1")
            try:
                return not _read_from_outside(name)
            finally:
                winreg.DeleteValue(key, name)
    except Exception:
        return False


def launch(exe: str, args: list[str], cwd: str, verb: str = "runas", show: int = 1) -> bool:
    """請桌面的檔案總管啟動程式。True 只代表交給它了，使用者還是可能在系統管理員確認時按否"""
    try:
        import pythoncom
        import win32com.client
        from win32com.client import VARIANT

        pythoncom.CoInitialize()
        windows = win32com.client.Dispatch("{9BA05972-F6A8-11CF-A442-00A0C90A8F39}")   # ShellWindows
        desktop = windows.FindWindowSW(VARIANT(pythoncom.VT_I4, 0), VARIANT(pythoncom.VT_EMPTY, None), 8, 0, 1)   # 8 = 桌面
        desktop.Document.Application.ShellExecute(str(exe), subprocess.list2cmdline(args), str(cwd), verb, show)
        return True
    except Exception:
        return False
