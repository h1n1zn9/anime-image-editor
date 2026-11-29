# 動畫圖編輯器 — 執行環境與必備程式說明

`動畫圖編輯器.exe` 已將**所有功能程式碼（寫入註解、OCR 辨識改檔名、匯出清單、簡轉繁、錯字修正）、視窗圖示與簡轉繁詞庫全部封裝在單一 `.exe` 內**，不依賴任何外部 `.py` 檔案，可單獨將 `動畫圖編輯器.exe` 放到任意資料夾執行。

執行「寫入檔案註解」與「OCR 辨識改檔名」時，程式會自動呼叫本機已安裝的 Python 與 GPU 環境。若日後換電腦或重灌系統，請依下列清單安裝必備程式。

---

## 一、資料夾結構說明

| 檔案 / 資料夾 | 是否必備 | 用途說明 |
| :--- | :---: | :--- |
| `動畫圖編輯器.exe` | **唯一必備** | 主執行檔（已內含全部功能程式碼、圖示與簡轉繁詞庫） |
| `pic/` | 自動建立 | 與 `.exe` 同層的圖片資料夾，放置待處理圖片（`.jpg` / `.jpeg` / `.png`） |
| `ocr_log.csv`、`file_list.txt` | 自動產生 | 執行「OCR 辨識改檔名」與「匯出檔名清單」後自動輸出的紀錄檔 |
| `window.py` | 選留（原始碼） | 封裝前的完整單一原始碼，平時執行 `.exe` **不需要**此檔案，僅修改程式碼重包 `.exe` 時使用 |

---

## 二、系統必裝軟體

1. **作業系統**：Windows 10 / Windows 11（64 位元）
   - 「寫入檔案註解」功能依賴 Windows 專屬檔案屬性系統（`System.Comment`）。
2. **Python 3.10 以上**（目前環境為 **Python 3.13.2**）
   - 前往 [python.org](https://www.python.org/downloads/) 下載安裝。
   - **重要**：安裝第一頁請務必勾選 **「Add python.exe to PATH」**。
3. **NVIDIA 顯示卡驅動程式**（選用，強烈建議）
   - 若電腦有 NVIDIA 顯示卡，安裝驅動後「OCR 辨識改檔名」會自動啟用 **CUDA GPU 加速**；若無獨顯則自動退回 CPU 模式執行。

---

## 三、必裝 Python 套件與對應功能

| 套件名稱 | 目前版本參考 | 對應按鈕功能 |
| :--- | :--- | :--- |
| `pywin32` | `310` | **寫入檔案註解** — 呼叫 `win32com.propsys` 寫入圖片註解 |
| `torch`、`torchvision` | `2.6.0+cu118` / `0.21.0` | **OCR 辨識改檔名** — 深度學習運算核心與 GPU CUDA 加速 |
| `easyocr` | `1.7.2` | **OCR 辨識改檔名** — 繁體中文（`ch_tra`）與英文（`en`）字幕辨識 |
| `Pillow` | `11.1.0` | **OCR 辨識改檔名** — 圖片讀取、字幕區裁切與放大 |
| `numpy` | `2.2.4` | **OCR 辨識改檔名** — 影像陣列轉換 |
| `zhconv` | `1.4.3` | **檔名簡轉繁** — 已直接封裝進 `.exe` 內（僅直接跑 `window.py` 時才需安裝） |
| `pyinstaller` | `6.12.0` | *開發選裝* — 僅修改 `window.py` 後需重新打包 `.exe` 時使用 |

> 註：「匯出檔名清單」、「檔名簡轉繁」、「檔名修字」三個按鈕皆由 `.exe` 本身直接執行，即使未裝上述套件也可運作；首次執行「OCR 辨識改檔名」時，`easyocr` 會自動下載一次繁體中文與英文模型（存於 `C:\Users\<使用者>\.EasyOCR\model`），之後即可離線執行。

---

## 四、一鍵安裝指令（換電腦或重灌時使用）

打開 **PowerShell** 或 **命令提示字元 (CMD)**，執行下列指令即可安裝所有必備套件：

### 1. 有 NVIDIA 顯示卡（推薦，支援 GPU 加速）
```powershell
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu118
pip install easyocr Pillow numpy pywin32
```

### 2. 無獨立顯示卡（純 CPU 模式）
```powershell
pip install torch torchvision easyocr Pillow numpy pywin32
```

### 3. 驗證環境是否安裝成功
```powershell
python -c "import torch, easyocr, PIL, win32com.propsys; print('套件檢查通過！GPU 可用:', torch.cuda.is_available())"
```

---

## 五、日後重新打包 `.exe` 指令（選用）

若日後修改了 `window.py` 想重新產生 `動畫圖編輯器.exe`，請先確認已安裝 `pip install pyinstaller zhconv`，並在資料夾執行：

```powershell
python -m PyInstaller --noconfirm --clean --onefile --noconsole `
  --name "動畫圖編輯器" `
  --add-data "window.py;." `
  --collect-data zhconv `
  --exclude-module torch --exclude-module torchvision --exclude-module easyocr `
  --exclude-module scipy --exclude-module numpy --exclude-module cv2 `
  --exclude-module PIL --exclude-module win32com `
  --distpath "." `
  "window.py"
```
> 若要自訂圖示，可將圖示命名為 `001.ico` 放於同資料夾，並在指令中加入 `--icon "001.ico" --add-data "001.ico;."`。

打包完成後可刪除產生的 `build` 資料夾與 `動畫圖編輯器.spec`。
