<div align="center">

<img src="docs/images/icon.png" width="96" height="96" alt="Music Toolbox">

# Music Toolbox

Windows 桌面音樂下載與全標籤內嵌工具 — 一次輸出單一完整音訊檔案，直接內嵌 **歌名、歌手、專輯、曲號／年份、高解析封面與原文歌詞**（支援純單檔無側載，亦可選擇同步產生 `.lrc`）。

[![CI](https://github.com/Y0Y0XLai/Music-Toolbox/actions/workflows/ci.yml/badge.svg)](https://github.com/Y0Y0XLai/Music-Toolbox/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Y0Y0XLai/Music-Toolbox?style=flat-square&label=Release)](https://github.com/Y0Y0XLai/Music-Toolbox/releases/latest)
![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20x64-0078D4?style=flat-square&logo=windows)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![UI](https://img.shields.io/badge/UI-PySide6--Essentials-41CD52?style=flat-square&logo=qt&logoColor=white)
![License](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)

</div>

---

## 介面預覽

| 淺色主題 · 線上搜尋與封面動態點綴色 | OLED 純黑主題 · 本地補全與寫入前後標籤差異 |
| :---: | :---: |
| ![淺色主題預覽](docs/images/preview-light.png) | ![OLED 深色主題預覽](docs/images/preview-dark.png) |

---

## 核心功能

1. **線上搜尋下載、專輯／歌單／JSON 匯入、多圖床封面與 5 檔音質選擇**
   - 適配 GD 音樂台（`music.gdstudio.xyz`）2026-12-12 公開 API 規範：支援 `智慧擇優`、`JOOX`、`網易雲` 三種音源模式，內建雙視窗滑動節流（10 秒突發與 1 分鐘總量 `API x/9`）、**15 分鐘記憶體快取**、**單曲 / 專輯 / 網易雲歌單** 模式切換（歌單載入與匯入佇列後亦會套用所選音源進行單曲跨源擇優下載）與 **GD 網頁版／Solara JSON 一鍵／拖放匯入**。
   - 支援 GD API 全 **5 檔音質**（`24-bit 無損` / `16-bit 無損` / `320K MP3` / `192K MP3` / `128K MP3`）與可自訂的 **探測策略**（預設「智慧擇優」命中即不重複打 API，亦可改為「全源比對」或「所選音源」，右側音質選單支援隨時按需探測同曲其他音源）；同規格依 `Qobuz > Tidal > JOOX / QQ > Apple > NetEase` 優先擇優。
   - **免額度多源高解析封面與切換**：優先並行查詢公開圖床（**網易雲優先、iTunes 次之**，皆不消耗 GD API 額度），兩者皆失敗時才回退至 GD `types=pic` 並升級原圖；封面區支援 `<` / `>` 左右切換候選封面並於頂部標示來源（拖入圖片標示 `自訂`），輸出與下載佇列皆以目前所選封面為準。
   - 透過背景輕量索引於搜尋列表即時標示 **`已擁有`** / **`已在佇列`** 防重複徽章，單曲直出與佇列下載皆支援暫停、過期連結自動換鏈、跨重啟 `.part` **HTTP Range 斷點續傳**與 429/502/503/504 退避重試。
2. **本地音檔、資料夾批次補全與無阻斷下載佇列**
   - **本地補全**：與線上搜尋各自維護獨立工作區狀態；拖放或選取本地音訊檔，自動依目前音源設定以「有效內嵌標籤優先、無效再退回檔名」搜尋匹配資料、高解析封面與歌詞，並顯示寫入前後欄位差異（Before → After）與進階標籤（曲號、年份、專輯歌手）；若 GD 暫時無法連線，仍會自動保留內嵌封面並改由其他來源載入歌詞。
   - **批次補全**：載入或拖放資料夾（切換「子資料夾」亦保留已匹配進度），單首失敗不影響其餘曲目，未匹配項目亦可直接於右側詳情欄手動編輯並輸出；中途取消完整保留進度並可隨時「繼續匹配」、「重試失敗」或右鍵「自訂關鍵字重搜」。
   - **無阻斷下載佇列與多階段 ETA**：切換至「下載佇列」分頁不中斷背景搜尋、試聽與既有操作，並保留前一頁右側詳情欄（於詳情欄修改後的標籤、歌詞與所選封面點擊「加入佇列」亦會完整帶入並持久化）；下載中可自由追加曲目或移除待載項目，自動複用 5 首試聽快取避免重複下載，即時顯示「探測音質 → 下載速度／剩餘時間 ETA → 封面／歌詞封裝」多階段進度與原生 Windows 工作列進度條，並原子持久化至 `tasks.json`（含 `schema_version` 遷移與異常復原）。
   - **彈性輸出規則**：預設採用純 **`{title}`（歌名）** 輸出檔名，亦支援切換或自訂檔名與子資料夾範本（如 `{artist} - {title}`、`{artist}/{album}/{track} - {title}`）、同名檔案處理策略（`覆寫原檔`／`跳過同名`／`自動編號`）、選用外掛 `.lrc` 同步輸出，以及零多餘磁碟拷貝的統一原子化寫檔保護。
3. **雙模式逐字歌詞、LRCLIB 交叉對齊、`*` 髒話還原與無歌詞模式**
   - 並行查詢 QQ 音樂（QRC）、酷狗（KRC）、網易雲（YRC）與 LRCLIB（延遲載入不拖慢冷啟動，內建逾時保護與 SQLite 快取損毀自癒）；支援將 LRCLIB 乾淨歌詞與逐字來源交叉對齊，自動產出 **`[逐字] LRCLIB（對齊…）`** 增強逐字 LRC 候選。
   - 預設採用 `標準逐行 LRC` 且嚴格**僅保留原文歌詞**，亦可於「設定 → 歌詞 → 附帶譯文」選用開啟翻譯對照，或選擇 **`無歌詞`** 跳過歌詞抓取與內嵌。
   - 偵測到 `*` 遮蔽字元時自動對齊乾淨參考源（優先 LRCLIB）還原原字並保留逐字毫秒時間軸；皆查無時自動以 GD 原文歌詞備援。
   - 歌詞檢視區預設提供「預覽」模式（隱藏時間標記、試聽高亮對拍、手動捲動後暫停跟隨 3 秒再自動恢復、點擊或 `↑ / ↓` 跳句），一鍵無損切換「編輯」模式自由捲動修改，並提供重抓／另存／一鍵清除歌詞（輸出不內嵌）與 ±0.1 秒延遲微調。
4. **Windows 原生超輕量試聽、5 首 LRU 快取、效能優化與系統匣深度休眠**
   - 直接呼叫 Windows 內建 `mfplay.dll`（無須 FFmpeg）實作全局單一播放器；內建 **5 首 LRU 本機試聽快取**（拖曳、單曲／列表循環零重複請求，串流中斷自動無縫續播，單曲輸出與下載佇列直接複用快取，結束時零殘留清空）；精簡圖示播放列支援兩位小數頭尾時間顯示、無回彈拖曳、精準 ±10 秒快轉／倒轉、隨機／循環、**單曲／專輯／歌單／批次清單連播與雙擊即播**，並於底部狀態列提供極簡循環跑馬燈歌名＋迷你播放／暫停與循環鍵。
   - 純 Qt 圖片引擎（零 Pillow 依賴）依 `devicePixelRatioF()` 實體像素渲染封面；採用可收合側邊欄、視窗級快取 QSS 靜動態點綴色引擎與背景延遲預熱（大幅加速冷啟動與主題切換）、狀態列分隔項與即時 API 額度／異常重測膠囊（`API x/9`，含閒置自動遞減歸零、即時釋放倒數、429 冷卻倒數與點擊重測）、原生 Windows 10/11 標題列深淺色同步、循環錯誤日誌（`logs/app.log`）與 **系統匣深度休眠**（縮入系統匣閒置後自動釋放封面與曲目快取、閒置試聽緩衝並修剪 Windows 工作集記憶體，還原仍毫秒級瞬開）。
   - 支援單一實例防重複開啟、分類式可搜尋「設定」視窗與 **GitHub Releases 啟動自動檢查更新（內建 ETag `304` 零額度條件請求、30 分鐘啟動冷卻快取、API 限流自動 302 網頁備援檢查與 SHA-256 校驗一鍵套用重啟）**。

---

## 免安裝版下載與使用（Windows）

1. 前往本專案的 [**GitHub Releases**](https://github.com/Y0Y0XLai/Music-Toolbox/releases/latest) 頁面，下載最新的 `MusicToolbox-v*-win64-portable.zip`（純 Qt 零 Pillow 封裝，壓縮包約 **29 MiB**，解壓後約 **70 MiB**）。
2. 將 `.zip` **完整解壓縮**至任意可寫入的資料夾（請勿直接在壓縮檔預覽內啟動，且搬移時請整個 `MusicToolbox\` 資料夾一起搬移）。
3. 雙擊 `MusicToolbox\MusicToolbox.exe` 即可使用，**無需安裝** Python、Git 或 `uv`，也不會寫入系統登錄檔。
4. 設定檔 `settings.json`、任務佇列 `tasks.json`、診斷日誌 `logs\`、所有本體與 LDDC 歌詞快取 `cache\` 與預設輸出目錄 `output\` 皆儲存在 `MusicToolbox.exe` 同層資料夾（**不寫入註冊表，也不在 `AppData` 殘留檔案**）；若維持預設輸出目錄，日後整個資料夾搬移至其他磁碟或路徑仍可正常啟動並自動對應至新位置下的 `output\`。

> [!NOTE]
> - **架構相容性**：發行包為 Windows 64-bit（`win64 / x64`）單一版本；Windows 11 ARM64 裝置可透過系統內建 x64 模擬器直接執行。
> - **Windows SmartScreen 提示**：本開源可攜執行檔尚未經過商業憑證數位簽章，首次啟動若出現「Windows 已保護您的電腦」，點選 **「其他資訊」→「仍要執行」** 即可。
> - **SHA-256 校驗（選用）**：每個釋出版本皆附帶 `.sha256` 校驗檔，可在 PowerShell 執行 `(Get-FileHash .\MusicToolbox-v*-win64-portable.zip -Algorithm SHA256).Hash` 比對完整性。
> - **軟體自動更新**：在可攜執行檔模式下，預設於啟動時自動檢查更新（內建 ETag 條件請求與 30 分鐘啟動冷卻快取，遇 GitHub API 匿名限流時會自動改走網頁備援通道，仍可檢查版本、驗證 SHA-256 並一鍵自動替換重啟，保留 `settings.json`、`tasks.json`、`logs\`、`cache\` 與 `output\`；更新瞬間的系統暫存中繼腳本於重啟完成後自動刪除）。
> - **完整移除（零殘留）**：無需反安裝程式，**直接刪除 `MusicToolbox` 資料夾即可完全清乾淨**；若從舊版升級，新版啟動後也會自動於背景清理過往殘留在 `%TEMP%` 與 `AppData\*\LDDC` 的舊快取（獨立安裝的 LDDC GUI 不受影響）。

---

## 快捷鍵與操作技巧

| 操作 / 快捷鍵 | 說明 |
| --- | --- |
| `Ctrl + F` | 快速聚焦目前頁面的搜尋框 |
| `Ctrl + B` | 展開／收合左側導覽側邊欄 |
| `Ctrl + 1 / 2 / 3 / 4` | 切換「線上搜尋／本地補全／批次補全／下載佇列」 |
| `Ctrl + ,` | 開啟設定視窗 |
| `Ctrl + Enter` | 執行目前頁面的主要輸出／下載動作 |
| `Space` | 在非文字輸入焦點下快速切換試聽播放或暫停 |
| `← / →` | 在非文字輸入焦點下精準倒轉／快轉試聽進度 10 秒 |
| **拖放至視窗** | 拖放單一音檔切換「本地補全」、拖放資料夾切換「批次補全」、拖放圖片更換封面、拖放 `.json` 匯入 GD／Solara 歌單 |
| **封面與歌詞互動** | 點擊專輯封面開啟大圖燈箱、按封面兩側 `<` / `>` 切換來源封面；於歌詞預覽點選或按 `↑ / ↓` 可直接跳轉試聽進度 |

---

## 歌詞格式相容度與常見問題（FAQ）

### 1. 4 種輸出歌詞格式差異

| 介面顯示選項 | 輸出格式範例 | 相容度標示 | 適用播放器 |
| --- | --- | --- | --- |
| **增強逐字 LRC** | `[00:01.200]<00:01.200>詞<00:01.600>彙` | 相容度：中 | 支援 Enhanced LRC 的逐字歌詞播放器 |
| **標準逐行 LRC** | `[00:01.200]整行歌詞` | 相容度：高 | 絕大多數支援同步歌詞的音樂播放器 |
| **純文字 LRC** | `整行歌詞` | 相容度：最高 | 三星音樂、Apple Music 等僅支援純文字／內建極簡播放器 |
| **無歌詞** | *(不內嵌歌詞)* | — | 僅需封面與標籤、不需要歌詞的使用情境 |

### 2. 支援哪些音訊與封面格式？

- **音訊格式**：`.flac`、`.mp3`、`.m4a`、`.wav`、`.ogg`、`.opus`（MP3／WAV 採用高相容 **ID3v2.3** 與標準 `APIC` 封裝，確保 Windows 檔案總管與內建媒體播放器正常顯示封面）。
- **封面壓縮保護**：高解析圖片若超過 `2048px` 或 `1.5 MB`（或使 FLAC Metadata 區塊接近 `3.8 MB`），預設會等比縮放並最佳化轉為 Baseline RGB JPEG 後寫入，避免 Windows 內建媒體播放器或硬體播放器無法播放或拒載封面。若需完整保留原始解析度，可於 **「設定 → 歌詞 → 保留原圖」** 開啟（原圖為 JPEG／PNG 時位元保留，WEBP／GIF 則無損轉為 PNG 維持相容性）。

### 3. 為什麼有時沒有拿到 24-bit 無損 FLAC？

- JOOX / 網易雲等音源部分曲目本身僅提供 16-bit CD FLAC 或 MP3；在目標音質設為 `24-bit 無損 (999)` 時，程式會先實測候選音檔檔頭確認真實位元深度，優先選擇 24-bit，若無則退而選擇目前最高規格。若不需要無損大檔，也可直接在工具列或設定切換至 `16-bit 無損` / `320K` / `192K` / `128K`；開啟 **「24-bit 鎖定」** 時會自動切回 `24-bit 無損` 並阻擋未達 24-bit 的下載。

---

## 從原始碼執行、測試與打包

### 直接啟動（免黑框視窗）

```bat
run.bat
```

首次執行會自動透過 `uv` 建立 `.venv` 並以背景無黑框方式啟動視窗介面。

### 使用 `uv` 指令

```powershell
uv sync --group dev
uv run music-toolbox
uv run pytest -v
```

### 本地建置免安裝 Portable Zip

```powershell
uv sync --group dev --group build
uv run --no-sync python packaging/build_portable.py
```

建置完成後會自動清理 `build/` 暫存目錄，並於 `dist\` 產生：
- `dist\MusicToolbox\`（免安裝可攜目錄，含 `MusicToolbox.exe` 與 `_internal\`）
- `dist\MusicToolbox-v<版號>-win64-portable.zip` 與對應 `.sha256` 校驗檔

### GitHub Actions 自動建置與發布

- [ci.yml](.github/workflows/ci.yml)：每次 Push / Pull Request 至 `main` / `master` 時，自動於 `windows-latest` 執行 `ruff` 靜態檢查與完整 `pytest` 測試套件。
- [release.yml](.github/workflows/release.yml)：推送 `v*` 標籤（例如 `git tag v0.1.0 && git push origin v0.1.0`）或在 Actions 分頁手動觸發 **Release Portable Zip** 時，自動跑完 `pytest`、打包免安裝 `.zip` + `.sha256`、啟動 `.exe --smoke-test` 驗證可用性，並於標籤觸發時自動建立 GitHub Release。

---

## 聲明、第三方致謝與授權

- 音訊串流、部分封面與備援歌詞來自 **GD音樂台 (`music.gdstudio.xyz`)**（CC BY-NC 4.0，僅限個人學習研究使用，請勿商用或高頻大量爬站）。
- 逐字歌詞搜尋、加密格式解密與時間軸轉換引擎採用 **[LDDC](https://github.com/chenmozhijin/LDDC)**（GPL-3.0）。
- 標籤寫入與封面控制參考 **[MusicTag](https://github.com/zsxink/MusicTag)** 之工程實作慣例。
- 本專案依 `LDDC` 授權條款採用 **GNU General Public License v3.0 (GPL-3.0)** 釋出，詳細說明與更新記錄請參閱：
  - [LICENSE](LICENSE)
  - [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)
  - [CHANGELOG.md](CHANGELOG.md)
  - [CONTRIBUTING.md](CONTRIBUTING.md)
