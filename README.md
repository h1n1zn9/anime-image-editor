# 動畫圖編輯器 Studio 2.0

Windows 10/11 64 位元桌面工具。從動畫截圖擷取字幕、校正檔名、寫入註解，並以可編輯的預覽表格檢查整批結果。

## 開始使用

從本專案 GitHub **Releases** 的對應版本下載 `動畫圖編輯器.exe`，放到可寫入的資料夾。預設圖片目錄為旁邊的 `pic`。首次使用請先在小批副本上試跑。

輕量版內含 Studio 和 zhconv。OCR、註解和相似圖分析透過外部 Python 3.10+ 執行，需在該環境安裝依賴。以原始碼啟動可在 Studio 顯示 Pillow 縮圖與紅色字幕框，排除 Pillow 的單檔版則顯示文字資訊。

在原始碼根目錄開啟 PowerShell，建議使用 Python 3.13 及獨立虛擬環境。

```powershell
python -m pip install -r requirements.txt
python window.py
```

選裝其他引擎或建置工具，依需求選一行執行。

```powershell
python -m pip install ".[gpu]"
python -m pip install ".[rapid]"
python -m pip install ".[build]"
```

使用 NVIDIA 時請先確認 PyTorch 與顯示卡驅動的 CUDA 版本相容。已有可用的 CUDA PyTorch 可直接加裝 easyocr。若單檔版找不到 Python，可設定環境變數 `ANIME_EDITOR_PYTHON` 或在 `config.json` 設定 `python_override` 為直譯器完整路徑。

## Studio 工作流程

1. 選擇資料夾或拖入圖片。拖入單張圖片會選取它所在的整個資料夾。Ctrl+O 選取資料夾，F5 更新張數。
2. 在「速度與精度」選引擎及字幕比例。預設底部 35%，可啟用智慧縮放、淡字強化、雙語優先中文、簡轉繁和自訂錯字規則。設定自動儲存。
3. 點「預覽 OCR 辨識」。用關鍵字或「待檢查」篩選，點列預覽，雙擊編輯檔名主體。套用預覽會處理全部列，含被篩選隱藏的列，保留原副檔名。直接執行 OCR 會重新依設定產生目標名稱。
4. 「一鍵還原」或 Ctrl+Z 還原目前資料夾最近一批更名。交換與鏈式更名先使用暫存名稱。目標有衝突或來源缺少時先處理衝突再重試。
5. Esc 協作取消。請等待作業結束再離開。若 Worker 超時被強制終止或遇到斷電，尚未寫入的 Undo 可能遺失，可對照逐筆同步的 OCR 紀錄。Undo 僅適用更名，不包含註解。

| 功能 | 格式 |
| --- | --- |
| 字幕 OCR | .jpg、.jpeg、.png、.webp、.bmp |
| 簡轉繁、修字、圖片計數、相似圖 | .jpg、.jpeg、.png、.webp、.bmp、.gif |
| 檔案註解 | .jpg、.jpeg 用 Windows System.Comment，.png 直接替換 iTXt，保留 IDAT |
| 清單匯出 | 預設頂層全部檔案，略過 desktop.ini、thumbs.db，子目錄用相對路徑 |

相似圖以 SHA-256 找完全相同檔案，以 64 位元 dHash 漢明距離 ≤ 4 連結相似群組。純色圖片也可能相似，請人工確認。程式不刪除圖片。

## 引擎與效能

- **auto** 依序嘗試 RapidOCR、CUDA EasyOCR、WinRT、CPU EasyOCR。
- **easyocr** 支援繁中與英文。有限深度預讀、相同尺寸微批次與 GPU 推論，異常時逐張重試。
- **winocr** 使用 Windows 內建 OCR 和常駐 PowerShell，免裝 PyTorch。請安裝所需 Windows OCR 語言。WinRT 沒有提供信心分數，顯示的 100% 為佔位值。
- **rapidocr** 選用 ONNX Runtime，依可用執行提供者使用 CPU 或 CUDA。

Warm Worker 保留模型，切換引擎或批次大小才會重載。「釋放顯存」會卸載模型。預覽可寫入 SQLite ROI 快取，不會更名或覆寫紀錄。修改錯字規則、信心審核門檻或輸出長度可重用辨識結果。命中仍需要解碼、裁切與雜湊。

設定及紀錄位於程式目錄或指定的 `--base-dir`。包含 `config.json`、`ocr_cache.sqlite`、`ocr_log.csv`、`ocr_log.prev.csv`、`undo_history.json`（最近 20 批）和 `file_list.txt`。快取和紀錄包含字幕文字，請妥善保管。

## CLI

```powershell
python window.py --help
python window.py ocr --engine winocr --dry-run --base-dir . --pic-dir ".\pic"
python window.py ocr --engine auto
python window.py --task=ocr --base-dir .
python window.py --task comment --base-dir .
python window.py comment
python window.py s2t --dry-run
python window.py fix-typos --dry-run
python window.py export --include-subdirs
python window.py undo --pic-dir ".\pic"
python window.py dedup
python window.py benchmark --engine winocr
python window.py warm-worker
```

`s2t` 和 `fix-typos` 移除 `--dry-run` 後才套用。benchmark 採預覽流程，快取會影響速度。warm-worker 使用 UTF-8 NDJSON，每行一個 JSON 物件，例如 `{"cmd":"ping"}`、`{"cmd":"run_ocr","base_dir":".","dry_run":true}`、`{"cmd":"run_comment"}`、`{"cmd":"cancel"}`、`{"cmd":"unload"}`、`{"cmd":"shutdown"}`。

## 測試、建置與發行

```powershell
python -m unittest discover -s tests -v
python -c "import window, anime_editor.gui; print('GUI import ok')"
.\build_exe.ps1
```

建置輸出為 `dist\動畫圖編輯器.exe`。GitHub Actions 在 push 與 PR 執行 Windows、Ubuntu × Python 3.10、3.13 測試。推送 v 開頭的版本標籤且矩陣通過後，Windows 工作會建置並上傳 GitHub Releases。
