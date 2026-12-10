# 第三方元件與服務聲明 (Third-Party Notices)

本專案整合或參考以下開源專案與外部服務，特此致謝與說明授權規範：

## 1. LDDC (`chenmozhijin/LDDC`)
- **來源**：<https://github.com/chenmozhijin/LDDC>
- **作者**：沉默の金 (cmzj@cmzj.org)
- **授權**：GNU General Public License v3.0 (GPL-3.0)
- **用途**：本專案直接引用 LDDC 作為核心歌詞搜尋、解密（QRC / KRC / YRC）與逐字 LRC 轉換引擎。依 GPL-3.0 條款，本專案亦採用 GPL-3.0 授權釋出。

## 2. GD 音樂台公開 API (`music.gdstudio.xyz`)
- **來源**：<https://music.gdstudio.xyz/> / <https://music-api.gdstudio.xyz/api.php>
- **授權與聲明**：CC BY-NC 4.0（僅限個人學習研究用途，嚴禁商業使用或大量爬站）
- **用途**：提供歌曲搜尋、高音質音訊串流（`joox` / `netease` 及自訂來源）、備援專輯封面圖，以及當 LDDC 全數查無歌詞時的原文歌詞備援。
- **出處標註**：使用本站 API 依作者要求註明出處「GD音樂台 (music.gdstudio.xyz)」。

## 3. 公開封面查詢（網易雲音樂／iTunes Search API）
- **用途**：優先於免額度公開端點取得高解析專輯封面供預覽與手動切換（兩者皆無結果時才回退至 GD API）。

## 4. MusicTag (`zsxink/MusicTag`)
- **來源**：<https://github.com/zsxink/MusicTag>
- **用途**：參考其多格式音訊標籤（FLAC Vorbis `TITLE`/`ARTIST`/`ALBUM`/`LYRICS` + `PICTURE`、MP3/WAV ID3v2.3 `USLT`/`APIC` 等）、封面尺寸控制（超過 2048px 等比縮放）與原子化寫檔（臨時檔寫入驗證後再替換原檔）之工程實作規範。
