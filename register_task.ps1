# 註冊 Windows 工作排程：每天指定時間以最高權限執行 daily.py
# 用法（以系統管理員身分開 PowerShell）：
#   .\register_task.ps1 -Time 04:30
param(
    [string]$Time = "04:30",
    [string]$TaskName = "DailyGameRunner"
)

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python).Source

$action    = New-ScheduledTaskAction -Execute $python -Argument "`"$dir\daily.py`"" -WorkingDirectory $dir
$trigger   = New-ScheduledTaskTrigger -Daily -At $Time
# 必須是「使用者已登入時執行」(Interactive)，遊戲與截圖才看得到畫面
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 4) -AllowStartIfOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
Write-Host "已註冊工作 '$TaskName'，每天 $Time 執行。"
