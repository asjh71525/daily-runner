# 手遊日活管家

Windows 桌面版多款手遊自動化日常總控與進度追蹤工具，基於 **PySide6 + PySide6-Fluent-Widgets** 建置。

## 主要功能

- **多遊戲自動化排程整合**：支援異環（`ok-nte`）、鳴潮（`ok-ww`）、明日方舟：終末地（`MaaEnd`）、絕區零（`OneDragon`）、崩壞：星穹鐵道（`March7thAssistant`）。
- **每日 / 每週任務追蹤**：自動解析各工具日誌與帳號即時資訊，支援換日（預設 04:00）與換週自動重置進度。
- **HoYoLAB / SKPORT 即時資訊**：內建視窗自動取得登入憑證，顯示體力／電量／開拓力／理智、活躍度、深淵剩餘天數與每週委託進度。
- **Windows 原生子畫面模式**：支援在獨立 Child Session 中背景執行腳本與遊戲，不佔用主桌面滑鼠鍵盤，並內建免 UAC 工作排程與主桌面 Epic 衝突偵測。
- **遊戲情報**：彙整五款遊戲的版本更新、活動與卡池期限、前瞻直播、兌換碼與官方公告。只讀公開公告，不登入、不代領；絕區零與星鐵的兌換碼來自玩家社群整理。
- **定時提醒**：支援每日 23:00 Windows Toast 桌面通知與 Email（SMTP）未完成提醒。
- **GitHub Releases 更新**：支援啟動自動檢查更新、一鍵手動下載更新，以及可選的自動下載更新。

## 原始碼安裝與使用

1. 安裝相依套件（建議 Python 3.10+）：
   ```powershell
   pip install -r requirements.txt
   ```
2. 複製範例設定檔並依本機環境調整：
   ```powershell
   copy config.example.yaml config.yaml
   ```
   （也可直接開啟程式後，在「腳本設定」頁面瀏覽選取各腳本與遊戲目錄。）
3. 啟動桌面介面：
   ```powershell
   python app.py
   ```

## 軟體更新機制

在左側 **「通知與設定 → 軟體更新（GitHub Releases）」** 中設定 GitHub 倉庫（例如 `owner/repo`）：

- **檢查更新**：可手動點擊「立即檢查更新」，或開啟「啟動時自動檢查更新」。
- **手動更新**：偵測到新版時點擊「下載並更新」（免安裝版會自動下載 Release ZIP 並覆蓋程式檔同時保留 `config.yaml` / `data/` / `logs/` / `calib/`；原始碼模式會執行 `git pull --ff-only`）。
- **自動更新**：開啟「發現新版本時自動下載並更新」後，啟動時若偵測到新版本且目前無任務執行中，會自動下載並套用更新。

## 打包免安裝版（PyInstaller）

```powershell
python build_release.py --bump patch
```

打包完成後會產生於 `release/手遊日活管家_免安裝版_vX.Y.Z.zip`（自動清除本機路徑與個人憑證）。
