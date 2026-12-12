"""每日 23:00 未完成日程檢查、Windows 通知與 Email 寄送模組"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import smtplib
import ssl
import subprocess
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from paths import ROOT
import tracker

DATA_DIR = ROOT / "data"
NOTIFY_CONFIG_PATH = DATA_DIR / "notify_config.json"
REMINDER_TASK_NAME = "DailyGameReminder"

DEFAULT_NOTIFY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "notify_time": "23:00",
    "windows_toast": True,
    "email_enabled": False,
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_security": "starttls",
    "smtp_user": "",
    "smtp_password": "",
    "recipient_email": "",
    "weekly_alert_mode": "daily",
    "notify_when_all_done": False,
    "close_action": "ask",
    "close_to_tray": True,
    "theme": "auto",
}


def load_notify_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_NOTIFY_CONFIG)
    if NOTIFY_CONFIG_PATH.exists():
        try:
            raw = json.loads(NOTIFY_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    return cfg


def save_notify_config(notify_cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    merged = dict(DEFAULT_NOTIFY_CONFIG)
    merged.update(notify_cfg)
    tmp = DATA_DIR / f"notify_config.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, NOTIFY_CONFIG_PATH)


def _parse_notify_time(time_str: str) -> tuple[int, int]:
    try:
        parts = str(time_str).strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1])))
        return h, m
    except Exception:
        return 23, 0


def _should_include_weekly(mode: str, dt: datetime, reset_hour: int) -> bool:
    shifted = dt - timedelta(hours=reset_hour)
    wd = shifted.weekday()  # 0=Mon ... 6=Sun
    if mode == "daily":
        return True
    if mode == "weekend":
        return wd in (4, 5, 6)
    if mode == "sunday":
        return wd == 6
    return False


# ----------------------------------------------------------------- 未完成評估
def evaluate_unfinished(
    cfg: dict[str, Any] | None = None,
    notify_cfg: dict[str, Any] | None = None,
    dt: datetime | None = None,
) -> dict[str, Any]:
    cfg = cfg or tracker.load_yaml_config()
    notify_cfg = notify_cfg or load_notify_config()
    now = dt or datetime.now()
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    cycle_date = tracker.get_cycle_date(now, reset_hour)
    week_key, week_start, week_end = tracker.get_cycle_week(now, reset_hour)

    progress_data = tracker.sync_from_ok_logs(cfg, dt=now)
    weekly_mode = notify_cfg.get("weekly_alert_mode", "daily")
    weekly_included = _should_include_weekly(weekly_mode, now, reset_hour)

    games_report: list[dict[str, Any]] = []
    has_unfinished_daily = False
    has_unfinished_weekly = False

    for g in cfg.get("games", []):
        if not g.get("enabled", True):
            continue
        d_done, d_total, d_pct, d_items, w_done, w_total, w_pct, w_items = (
            tracker.get_game_progress_summary(
                g, dt=now, reset_hour=reset_hour, progress_data=progress_data
            )
        )
        has_weekly = bool(g.get("has_weekly", True)) and w_total > 0
        d_unfinished = [item for item in d_items if not item["done"]]
        w_unfinished = [item for item in w_items if not item["done"]] if has_weekly else []
        if d_unfinished:
            has_unfinished_daily = True
        if has_weekly and w_unfinished:
            has_unfinished_weekly = True

        games_report.append(
            {
                "id": g["id"],
                "name": g["name"],
                "has_weekly": has_weekly,
                "daily_done": d_done,
                "daily_total": d_total,
                "daily_pct": d_pct,
                "daily_unfinished": d_unfinished,
                "weekly_done": w_done,
                "weekly_total": w_total,
                "weekly_pct": w_pct,
                "weekly_unfinished": w_unfinished,
            }
        )

    has_alert_items = has_unfinished_daily or (weekly_included and has_unfinished_weekly)
    should_notify = has_alert_items or bool(notify_cfg.get("notify_when_all_done", False))

    if has_alert_items:
        unfinished_names = [
            gr["name"]
            for gr in games_report
            if gr["daily_unfinished"] or (weekly_included and gr["has_weekly"] and gr["weekly_unfinished"])
        ]
        title = f"【手遊日活提醒】{len(unfinished_names)} 款遊戲尚有未完成日程"
        toast_lines = []
        for gr in games_report:
            parts = []
            if gr["daily_unfinished"]:
                parts.append(f"每日 {gr['daily_done']}/{gr['daily_total']}")
            if weekly_included and gr["has_weekly"] and gr["weekly_unfinished"]:
                parts.append(f"每週 {gr['weekly_done']}/{gr['weekly_total']}")
            if parts:
                toast_lines.append(f"{gr['name']}：{'、'.join(parts)}")
        toast_body = "\n".join(toast_lines)
    else:
        title = "【手遊日活提醒】今日日程已全部完成"
        toast_body = f"遊戲日 {cycle_date} 所有已啟用遊戲的檢查項目皆已完成！"

    plain_lines = [
        f"檢查時間：{now:%Y-%m-%d %H:%M}",
        f"遊戲日：{cycle_date}（換日 {reset_hour:02d}:00）",
        f"遊戲週：{week_start:%m/%d %H:%M} ~ {week_end:%m/%d %H:%M}",
        "",
    ]
    for gr in games_report:
        plain_lines.append(f"■ {gr['name']}")
        plain_lines.append(f"  - 每日進度：{gr['daily_done']}/{gr['daily_total']} ({gr['daily_pct']}%)")
        if gr["daily_unfinished"]:
            for item in gr["daily_unfinished"]:
                plain_lines.append(f"      · [未完成] {item['name']} ({item['count']}/{item['target']})")
        else:
            plain_lines.append("      · 今日任務全部完成")
        if weekly_included and gr["has_weekly"]:
            plain_lines.append(f"  - 每週進度：{gr['weekly_done']}/{gr['weekly_total']} ({gr['weekly_pct']}%)")
            if gr["weekly_unfinished"]:
                for item in gr["weekly_unfinished"]:
                    plain_lines.append(f"      · [未完成] {item['name']} ({item['count']}/{item['target']})")
            else:
                plain_lines.append("      · 本週任務全部完成")
        elif not gr["has_weekly"]:
            plain_lines.append("  - 每週任務：無每週任務")
        plain_lines.append("")
    plain_body = "\n".join(plain_lines)

    # HTML Email 內文
    rows_html = []
    for gr in games_report:
        d_list = (
            "<br>".join(
                f"• {html.escape(i['name'])} ({i['count']}/{i['target']})"
                for i in gr["daily_unfinished"]
            )
            if gr["daily_unfinished"]
            else '<span style="color:#107C10;">✔ 全部完成</span>'
        )
        if not gr["has_weekly"]:
            w_col = "<td style='color:#888;'>無每週任務</td>"
        elif weekly_included:
            w_list = (
                "<br>".join(
                    f"• {html.escape(i['name'])} ({i['count']}/{i['target']})"
                    for i in gr["weekly_unfinished"]
                )
                if gr["weekly_unfinished"]
                else '<span style="color:#107C10;">✔ 全部完成</span>'
            )
            w_col = (
                f"<td><b>{gr['weekly_done']}/{gr['weekly_total']}</b> ({gr['weekly_pct']}%)<br>"
                f"<div style='font-size:12px;color:#555;margin-top:4px'>{w_list}</div></td>"
            )
        else:
            w_col = "<td style='color:#888;'>本次不檢查</td>"

        rows_html.append(
            "<tr>"
            f"<td style='font-weight:600;'>{html.escape(gr['name'])}</td>"
            f"<td><b>{gr['daily_done']}/{gr['daily_total']}</b> ({gr['daily_pct']}%)<br>"
            f"<div style='font-size:12px;color:#555;margin-top:4px'>{d_list}</div></td>"
            f"{w_col}"
            "</tr>"
        )

    html_body = f"""\
<html>
<body style="font-family:'Microsoft JhengHei',Segoe UI,sans-serif;color:#222;line-height:1.5;">
  <h2 style="margin-bottom:4px;">{html.escape(title)}</h2>
  <p style="color:#666;margin-top:0;">
    檢查時間：{now:%Y-%m-%d %H:%M} ｜ 遊戲日：{cycle_date} ｜ 週期：{week_start:%m/%d} ~ {week_end:%m/%d}
  </p>
  <table border="1" cellspacing="0" cellpadding="10" style="border-collapse:collapse;border-color:#ddd;width:100%;max-width:720px;">
    <thead style="background:#f3f6fa;">
      <tr>
        <th align="left">遊戲</th>
        <th align="left">每日任務（未完成項目）</th>
        <th align="left">每週任務（未完成項目）</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
  <p style="color:#888;font-size:12px;margin-top:16px;">由「手遊日活管家」自動發送</p>
</body>
</html>"""

    return {
        "cycle_date": cycle_date,
        "week_key": week_key,
        "has_unfinished_daily": has_unfinished_daily,
        "has_unfinished_weekly": has_unfinished_weekly,
        "weekly_included": weekly_included,
        "should_notify": should_notify,
        "title": title,
        "toast_body": toast_body,
        "plain_body": plain_body,
        "html_body": html_body,
        "games_report": games_report,
    }


# ----------------------------------------------------------------- 提醒時窗與發送
def is_reminder_due(
    notify_cfg: dict[str, Any],
    progress_data: dict[str, Any],
    reset_hour: int = 4,
    dt: datetime | None = None,
) -> bool:
    if not notify_cfg.get("enabled", True):
        return False
    now = dt or datetime.now()
    cycle_date = tracker.get_cycle_date(now, reset_hour)
    if progress_data.get("last_notified_cycle") == cycle_date:
        return False

    nh, nm = _parse_notify_time(notify_cfg.get("notify_time", "23:00"))
    minutes_since_reset = ((now.hour * 60 + now.minute) - reset_hour * 60) % 1440
    notify_since_reset = ((nh * 60 + nm) - reset_hour * 60) % 1440
    return minutes_since_reset >= notify_since_reset


def send_windows_toast(title: str, message: str, tray_icon: Any = None) -> tuple[bool, str]:
    try:
        from winotify import Notification

        toast = Notification(
            app_id="手遊日活管家",
            title=title,
            msg=message,
            duration="long",
        )
        toast.show()
        return True, "Windows 通知已發送"
    except Exception as exc:
        if tray_icon is not None:
            try:
                from PySide6.QtWidgets import QSystemTrayIcon

                tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Warning, 10000)
                return True, f"已改用系統匣氣泡通知（winotify 失敗：{exc}）"
            except Exception as tray_exc:
                return False, f"Windows 通知失敗：{exc}；系統匣失敗：{tray_exc}"
        return False, f"Windows 通知失敗：{exc}"


def send_email_notification(
    notify_cfg: dict[str, Any],
    subject: str,
    plain_body: str,
    html_body: str | None = None,
) -> tuple[bool, str]:
    host = str(notify_cfg.get("smtp_host", "")).strip()
    port = int(notify_cfg.get("smtp_port", 587) or 587)
    security = str(notify_cfg.get("smtp_security", "starttls")).lower()
    user = str(notify_cfg.get("smtp_user", "")).strip()
    password = str(notify_cfg.get("smtp_password", "")).strip()
    recipient = str(notify_cfg.get("recipient_email", "")).strip()

    if not all([host, user, password, recipient]):
        return False, "SMTP 設定不完整（請確認伺服器、寄件者、密碼與收件者）"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = recipient
    msg.set_content(plain_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    recipients = [r.strip() for r in recipient.replace(";", ",").split(",") if r.strip()]
    context = ssl.create_default_context()
    try:
        if security == "ssl" or port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as server:
                server.login(user, password)
                server.send_message(msg, to_addrs=recipients)
        else:
            with smtplib.SMTP(host, port, timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(user, password)
                server.send_message(msg, to_addrs=recipients)
        return True, f"Email 已發送至 {', '.join(recipients)}"
    except Exception as exc:
        return False, f"Email 發送失敗：{exc}"


def dispatch_report(
    report: dict[str, Any],
    notify_cfg: dict[str, Any],
    tray_icon: Any = None,
    force: bool = False,
) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}
    if not force and not report["should_notify"]:
        return results

    if notify_cfg.get("windows_toast", True):
        results["toast"] = send_windows_toast(
            report["title"], report["toast_body"], tray_icon=tray_icon
        )
    if notify_cfg.get("email_enabled", False):
        results["email"] = send_email_notification(
            notify_cfg, report["title"], report["plain_body"], report["html_body"]
        )
    return results


def check_and_notify_if_due(
    tray_icon: Any = None, dt: datetime | None = None
) -> dict[str, Any] | None:
    """到達設定的提醒時間（預設 23:00）且今日尚未提醒過時，發送 Windows 與 Email 通知。"""
    cfg = tracker.load_yaml_config()
    notify_cfg = load_notify_config()
    reset_hour = int(cfg.get("settings", {}).get("reset_hour", 4))
    now = dt or datetime.now()
    progress_data = tracker.load_progress()

    if not is_reminder_due(notify_cfg, progress_data, reset_hour=reset_hour, dt=now):
        return None

    report = evaluate_unfinished(cfg, notify_cfg, dt=now)
    dispatch_results = dispatch_report(report, notify_cfg, tray_icon=tray_icon, force=False)

    # 標記本遊戲日已處理，避免同日重複跳通知
    latest = tracker.load_progress()
    latest["last_notified_cycle"] = report["cycle_date"]
    tracker.save_progress(latest, reset_hour=reset_hour)
    report["dispatch_results"] = dispatch_results
    return report


# ----------------------------------------------------------------- Windows 23:00 輕量提醒排程（不啟動遊戲）
def _pythonw_executable() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pw = exe.with_name("pythonw.exe")
        if pw.exists():
            return str(pw)
    found = shutil.which("pythonw")
    return found or sys.executable


def is_reminder_task_registered() -> bool:
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", REMINDER_TASK_NAME],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0
    except Exception:
        return False


def register_reminder_task(notify_time: str = "23:00") -> tuple[bool, str]:
    h, m = _parse_notify_time(notify_time)
    hhmm = f"{h:02d}:{m:02d}"
    if getattr(sys, "frozen", False):
        tr = f'"{sys.executable}" --notify-check'
    else:
        py = _pythonw_executable()
        script = str(Path(__file__).resolve())
        tr = f'"{py}" "{script}" --check'
    cmd = ["schtasks", "/Create", "/TN", REMINDER_TASK_NAME, "/SC", "DAILY", "/ST", hhmm, "/TR", tr, "/F"]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0:
            return True, f"已註冊每日 {hhmm} 輕量提醒排程（不會自動開啟遊戲）"
        err = (res.stderr or res.stdout or "").strip()
        return False, f"註冊提醒排程失敗：{err}"
    except Exception as exc:
        return False, f"註冊提醒排程失敗：{exc}"


def unregister_reminder_task() -> tuple[bool, str]:
    try:
        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", REMINDER_TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 or not is_reminder_task_registered():
            return True, "已移除 Windows 每日提醒排程"
        err = (res.stderr or res.stdout or "").strip()
        return False, f"移除排程失敗：{err}"
    except Exception as exc:
        return False, f"移除排程失敗：{exc}"


# ----------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description="手遊日活未完成通知工具")
    ap.add_argument("--check", action="store_true", help="檢查是否到達提醒時間並發送未完成日程通知")
    ap.add_argument("--test-toast", action="store_true", help="立即測試 Windows 通知")
    ap.add_argument("--test-email", action="store_true", help="立即測試 Email 通知")
    args = ap.parse_args()

    cfg = tracker.load_yaml_config()
    notify_cfg = load_notify_config()

    if args.check:
        res = check_and_notify_if_due()
        print("Triggered:" if res else "Not due or already notified today.")
        if res:
            print(res.get("dispatch_results"))
    elif args.test_toast:
        report = evaluate_unfinished(cfg, notify_cfg)
        ok, msg = send_windows_toast(report["title"], report["toast_body"])
        print(ok, msg)
    elif args.test_email:
        report = evaluate_unfinished(cfg, notify_cfg)
        ok, msg = send_email_notification(
            notify_cfg, report["title"], report["plain_body"], report["html_body"]
        )
        print(ok, msg)
    else:
        report = evaluate_unfinished(cfg, notify_cfg)
        print(report["title"])
        print(report["plain_body"])


if __name__ == "__main__":
    main()
