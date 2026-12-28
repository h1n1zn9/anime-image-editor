import argparse
import csv
import ctypes
from ctypes import wintypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from datetime import datetime

# ================= OCR 與整理可調參數 =================
OCR_EXTS = (".jpg", ".jpeg", ".png")
COMMENT_EXTS = (".jpg", ".jpeg", ".png")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
SKIP_FILES = {"desktop.ini", "thumbs.db"}

SUBTITLE_RATIO = 0.35   # 只辨識圖片下方多少比例（字幕區）；設 1.0 = 整張圖
UPSCALE = 2             # 放大倍率，小字比較容易辨識
CJK_MIN_CONF = 0.30     # 中文字的最低信心度
ASCII_MIN_CONF = 0.70   # 純英數字片段門檻較高（雜訊多半是這類）
HEIGHT_RATIO = 0.6      # 字高小於「最大字高*此比例」的視為背景小字，丟棄
MAX_LEN = 40            # 檔名最大長度
REVIEW_PREFIX = "待檢查_"  # 辨識失敗或信心太低時加的前綴
MIN_AVG_CONF = 0.45

TYPO_RULES = {"她": "他", "妳": "你", "瀦": "豬", "東酉": "東西"}
RESERVED = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
CJK_RANGE = "\u4e00-\u9fff"
RE_LE_END = re.compile(rf"(?<=[{CJK_RANGE}])[37](?![0-9A-Za-z{CJK_RANGE}])")
RE_DIGIT_MID = re.compile(rf"(?<=[{CJK_RANGE}])[37](?=[{CJK_RANGE}])")
INVALID_WIN_CHARS = set('<>:"/\\|?*')
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if IS_FROZEN else __file__))
RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
WORKER_SCRIPT = os.path.join(RESOURCE_DIR, "window.py") if IS_FROZEN else os.path.abspath(__file__)
PIC_DIR = os.path.join(BASE_DIR, "pic")
ICON_PATH = os.path.join(RESOURCE_DIR, "001.ico") if os.path.exists(os.path.join(RESOURCE_DIR, "001.ico")) else os.path.join(BASE_DIR, "001.ico")
OCR_LOG_PATH = os.path.join(BASE_DIR, "ocr_log.csv")
FILE_LIST_PATH = os.path.join(BASE_DIR, "file_list.txt")
# =====================================================


def sanitize_csv_cell(val) -> str:
    """防止試算表公式注入：開頭為 = + - @ \\t \\r 時加上單引號前綴"""
    s = "" if val is None else str(val)
    return ("'" + s) if s.startswith(CSV_FORMULA_PREFIXES) else s


def sanitize_filename_stem(stem: str, max_len: int | None = None) -> str:
    """統一清理 Windows 檔名主體（移除非法字元、尾端空白/點、保留字）"""
    cleaned = "".join(c for c in stem if ord(c) >= 32 and c not in INVALID_WIN_CHARS).strip().rstrip(" .")
    if max_len is not None:
        cleaned = cleaned[:max_len].strip().rstrip(" .")
    return "" if (not cleaned or cleaned.lower() in RESERVED) else cleaned


def clean_ocr_text(text: str) -> str:
    """正規化 OCR 輸出並套用 TYPO_RULES 與檔名清理"""
    text = unicodedata.normalize("NFKC", text)
    for wrong, right in TYPO_RULES.items():
        text = text.replace(wrong, right)
    text = RE_LE_END.sub("了", text)
    text = re.sub(r"(?<![A-Za-z])F(?![A-Za-z])", "FX", text)
    text = "".join(c for c in text if c.isalnum() or c in (" ", "_"))
    return sanitize_filename_stem(" ".join(text.split()), max_len=MAX_LEN)


def list_pic_files(pic_dir: str, exts: tuple[str, ...] | None = None) -> list[str]:
    """透過 os.scandir 列出 pic 目錄下符合副檔名的檔案"""
    if not os.path.isdir(pic_dir):
        return []
    with os.scandir(pic_dir) as entries:
        return sorted(
            e.name for e in entries
            if e.is_file() and (exts is None or e.name.lower().endswith(exts))
        )


def unique_target_path(folder: str, stem: str, ext: str, old_path: str | None = None) -> str:
    """產生不衝突的目標路徑；若僅大小寫差異（同一檔案）則直接回傳該路徑"""
    old_norm = os.path.normcase(os.path.abspath(old_path)) if old_path else None
    candidate = os.path.join(folder, f"{stem}{ext}")
    n = 2
    while os.path.exists(candidate):
        if old_norm and os.path.normcase(os.path.abspath(candidate)) == old_norm:
            return candidate
        candidate = os.path.join(folder, f"{stem}_{n}{ext}")
        n += 1
    return candidate


def ocr_image(reader, path: str) -> tuple[str, float]:
    """對單張圖片字幕區執行 OCR，回傳 (文字, 平均信心)"""
    import numpy as np
    from PIL import Image

    resample_lanczos = getattr(Image, "Resampling", Image).LANCZOS
    with Image.open(path) as img:
        img = img.convert("RGB")
        w, h = img.size
        img = img.crop((0, int(h * (1 - SUBTITLE_RATIO)), w, h))
        if UPSCALE != 1:
            img = img.resize((img.width * UPSCALE, img.height * UPSCALE), resample_lanczos)
        arr = np.array(img)

    items = []
    for box, text, conf in reader.readtext(arr):
        text = text.strip()
        if not text or conf < (ASCII_MIN_CONF if text.isascii() else CJK_MIN_CONF):
            continue
        ys, xs = [p[1] for p in box], [p[0] for p in box]
        items.append((min(ys), min(xs), max(ys) - min(ys), text, conf))
    if not items or (max_h := max(it[2] for it in items)) <= 0:
        return "", 0.0
    items = [it for it in items if it[2] >= max_h * HEIGHT_RATIO]
    if not items:
        return "", 0.0
    items.sort(key=lambda it: (round(it[0] / max_h), it[1]))
    return " ".join(it[3] for it in items), sum(it[4] for it in items) / len(items)


OCR_LOG_HEADER = ["原檔名", "新檔名", "OCR原始文字", "平均信心", "狀態"]


def append_ocr_log_row(f, row):
    """停止按鈕可能強制終止程序，每筆都要在處理下一張前落盤。"""
    csv.writer(f).writerow([sanitize_csv_cell(c) for c in row])
    f.flush()
    os.fsync(f.fileno())


def write_ocr_log(log_csv: str, log_rows: list[list]):
    """寫入防公式注入的 OCR 紀錄 CSV"""
    with open(log_csv, "w", newline="", encoding="utf-8-sig") as f:
        append_ocr_log_row(f, OCR_LOG_HEADER)
        for row in log_rows:
            append_ocr_log_row(f, row)


# =====================================================
# 子程序任務實作（由本機 Python 執行，支援隨時中止與 GPU 釋放）
# =====================================================
def worker_write_comment(base_dir: str):
    import pythoncom
    from win32com.propsys import propsys

    pic_dir = os.path.join(base_dir, "pic")
    os.makedirs(pic_dir, exist_ok=True)
    files = list_pic_files(pic_dir, COMMENT_EXTS)
    if not files:
        print("pic 資料夾內沒有可處理的圖片。")
        return

    pythoncom.CoInitialize()
    try:
        pk = propsys.PSGetPropertyKeyFromName("System.Comment")
        ok_count = skip_count = 0
        for idx, fname in enumerate(files, 1):
            full_path = os.path.join(pic_dir, fname)
            try:
                ps = propsys.SHGetPropertyStoreFromParsingName(full_path, None, 2)
                ps.SetValue(pk, propsys.PROPVARIANTType(os.path.splitext(fname)[0]))
                ps.Commit()
                ps = None
                ok_count += 1
                print(f"[{idx}/{len(files)}] ✅ 已寫入註解: {fname}")
            except Exception as e:
                skip_count += 1
                print(f"[{idx}/{len(files)}] ⚠ 無法寫入註解 ({fname}): {e}")
        print(f"---------執行完畢（成功 {ok_count} 筆，略過/不支援 {skip_count} 筆）---------")
    finally:
        pythoncom.CoUninitialize()


def worker_ocr_rename(base_dir: str):
    import easyocr
    import torch

    pic_dir = os.path.join(base_dir, "pic")
    log_csv = os.path.join(base_dir, "ocr_log.csv")
    os.makedirs(pic_dir, exist_ok=True)
    files = list_pic_files(pic_dir, OCR_EXTS)
    if not files:
        print("pic 資料夾內沒有可辨識的圖片。")
        return

    try:
        log_file = open(log_csv, "w", newline="", encoding="utf-8-sig")
    except PermissionError:
        print("⚠ 無法寫入 ocr_log.csv，請先關閉該檔案再執行。未更名任何圖片。")
        return

    with log_file:
        append_ocr_log_row(log_file, OCR_LOG_HEADER)
        use_gpu = torch.cuda.is_available()
        print(f"載入 EasyOCR 模型中（裝置：{'GPU' if use_gpu else 'CPU'}，共 {len(files)} 張圖片）...")
        reader = easyocr.Reader(["ch_tra", "en"], gpu=use_gpu, verbose=False)

        for i, fname in enumerate(files, 1):
            old_path = os.path.join(pic_dir, fname)
            ext = os.path.splitext(fname)[1].lower()
            print(f"[{i}/{len(files)}] {fname}")
            try:
                raw, conf = ocr_image(reader, old_path)
            except Exception as e:
                append_ocr_log_row(log_file, [fname, "", "", 0, "錯誤"])
                print(f"  ❌ 辨識失敗：{e}")
                continue

            name = clean_ocr_text(raw)
            if not name:
                append_ocr_log_row(log_file, [fname, fname, raw, f"{conf:.2f}", "略過"])
                print("  ⚠ 無有效文字，保留原檔名")
                continue
            low = conf < MIN_AVG_CONF or bool(RE_DIGIT_MID.search(name))
            if low:
                name = sanitize_filename_stem(REVIEW_PREFIX + name, max_len=MAX_LEN + len(REVIEW_PREFIX))
            if fname == f"{name}{ext}":
                append_ocr_log_row(log_file, [fname, fname, raw, f"{conf:.2f}", "待檢查" if low else "未變更"])
                print(f"  → 檔名不變：{fname} (信心 {conf:.2f})")
                continue

            new_path = unique_target_path(pic_dir, name, ext, old_path=old_path)
            try:
                os.rename(old_path, new_path)
            except OSError as e:
                append_ocr_log_row(log_file, [fname, fname, raw, f"{conf:.2f}", "更名失敗"])
                print(f"  ⚠ 更名失敗 ({fname})：{e}")
                continue
            new_fname = os.path.basename(new_path)
            append_ocr_log_row(log_file, [fname, new_fname, raw, f"{conf:.2f}", "待檢查" if low else "OK"])
            print(f"  → {new_fname} (信心 {conf:.2f})")
    print("---------執行完畢，紀錄已存到 ocr_log.csv---------")


def dispatch_cli_if_requested():
    """若由子程序帶 --task 參數呼叫，直接執行對應任務並結束，不開啟 GUI 視窗"""
    if "--task" not in sys.argv:
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, choices=["comment", "ocr"])
    parser.add_argument("--base-dir", required=True)
    args = parser.parse_args()
    base_dir = os.path.abspath(args.base_dir)
    os.chdir(base_dir)
    (worker_write_comment if args.task == "comment" else worker_ocr_rename)(base_dir)
    sys.exit(0)


dispatch_cli_if_requested()


# =====================================================
# 環境工具與簡繁轉換
# =====================================================
def find_python_executable() -> str | None:
    """取得用來執行子任務的本機 Python 執行檔路徑（排除相對 PATH 目錄）"""
    if not IS_FROZEN:
        return sys.executable
    meipass_norm = os.path.normcase(os.path.abspath(RESOURCE_DIR))
    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not path_dir or not os.path.isabs(path_dir) or "windowsapps" in path_dir.lower():
            continue
        if os.path.normcase(os.path.abspath(path_dir)).startswith(meipass_norm):
            continue
        if os.path.isfile(candidate := os.path.join(path_dir, "python.exe")):
            return candidate

    py_root = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python")
    if os.path.isdir(py_root):
        for name in sorted(os.listdir(py_root), reverse=True):
            if name.lower().startswith("python") and os.path.isfile(cand := os.path.join(py_root, name, "python.exe")):
                return cand

    if (py_launcher := shutil.which("py")) and os.path.isabs(py_launcher):
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            resolved = subprocess.check_output(
                [py_launcher, "-c", "import sys; print(sys.executable)"],
                text=True, creationflags=flags, timeout=5,
            ).strip()
            if resolved and os.path.isfile(resolved):
                return resolved
        except Exception:
            pass
    return None


def build_clean_child_env() -> dict[str, str]:
    """建立乾淨的子程序環境變數（避免 PyInstaller 暫存目錄干擾外部 Python）"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if IS_FROZEN:
        meipass_norm = os.path.normcase(os.path.abspath(RESOURCE_DIR))
        env["PATH"] = os.pathsep.join(
            p for p in env.get("PATH", "").split(os.pathsep)
            if p and not os.path.normcase(os.path.abspath(p)).startswith(meipass_norm)
        )
        for key in ("TCL_LIBRARY", "TK_LIBRARY", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
    return env


def make_win_s2t_converter():
    """Windows 內建 LCMapStringEx 簡轉繁轉換器（支援非 BMP 代理對）"""
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.LCMapStringEx.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_int,
        wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM,
    ]
    kernel32.LCMapStringEx.restype = ctypes.c_int

    def win_s2t(text: str) -> str:
        if not text:
            return text
        size = kernel32.LCMapStringEx("zh-TW", 0x04000000, text, -1, None, 0, None, None, 0)
        if size <= 0:
            return text
        buf = ctypes.create_unicode_buffer(size)
        return buf.value if kernel32.LCMapStringEx("zh-TW", 0x04000000, text, -1, buf, size, None, None, 0) > 0 else text

    return win_s2t


def make_s2t_converter():
    """建立簡轉繁轉換函式：優先使用 opencc，其次 zhconv，最後使用 Windows 內建 API"""
    try:
        import opencc  # type: ignore
        return opencc.OpenCC("s2t.json").convert, "OpenCC"
    except Exception:
        pass
    try:
        import zhconv  # type: ignore
        _ = zhconv.convert("测", "zh-tw")
        return lambda s: zhconv.convert(s, "zh-tw"), "zhconv (zh-tw)"
    except Exception:
        pass
    win_s2t = make_win_s2t_converter()
    return (win_s2t, "Windows API") if win_s2t is not None else (None, None)


def terminate_process_tree(proc: subprocess.Popen):
    """終止子程序及其所有子程序樹，避免留下孤立 GPU 程序"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
            )
        except Exception:
            pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


# =====================================================
# 主視窗 GUI
# =====================================================
def main():
    import tkinter as tk
    from tkinter import scrolledtext

    os.chdir(BASE_DIR)
    os.makedirs(PIC_DIR, exist_ok=True)
    root = tk.Tk()
    root.title("動畫圖編輯器")
    root.minsize(680, 440)
    if os.path.exists(ICON_PATH):
        try:
            root.iconbitmap(ICON_PATH)
        except Exception:
            pass

    FONT_UI, FONT_LOG = ("Microsoft JhengHei UI", 9), ("Microsoft JhengHei UI", 10)
    left_frame = tk.Frame(root)
    left_frame.grid(row=0, column=0, padx=(10, 6), pady=10, sticky="nsew")
    left_frame.grid_columnconfigure(0, weight=1)
    left_frame.grid_rowconfigure(0, weight=1)

    output_text = scrolledtext.ScrolledText(left_frame, width=54, height=22, wrap=tk.WORD, state="disabled", font=FONT_LOG)
    output_text.grid(row=0, column=0, sticky="nsew")
    for tag_name, color in (("info", "#008a63"), ("warn", "#b36b00"), ("error", "#c62828")):
        output_text.tag_config(tag_name, foreground=color)

    status_var = tk.StringVar(value="")
    tk.Label(left_frame, textvariable=status_var, anchor="w", fg="#555", font=FONT_UI).grid(row=1, column=0, pady=(6, 0), sticky="ew")

    log_queue: queue.Queue[tuple[str, str | None, str | None]] = queue.Queue()
    current_process: subprocess.Popen | None = None
    is_busy = False
    process_lock = threading.Lock()
    action_buttons: list[tk.Button] = []
    focus_after_id: str | None = None

    def refresh_status():
        status_var.set(f"pic 資料夾目前共 {len(list_pic_files(PIC_DIR, IMAGE_EXTS))} 張圖片")

    def schedule_refresh_status():
        nonlocal focus_after_id
        if focus_after_id is not None:
            root.after_cancel(focus_after_id)
        focus_after_id = root.after(200, refresh_status)

    def log(text: str, tag: str | None = None):
        log_queue.put(("log", text, tag))

    def stamp(msg: str) -> str:
        return f"[{datetime.now():%H:%M:%S}] {msg}\n"

    def set_running_state(running: bool, cancellable: bool = False):
        for b in action_buttons:
            b.config(state="disabled" if running else "normal")
        stop_button.config(state="normal" if (running and cancellable) else "disabled")
        if not running:
            refresh_status()

    def flush_log():
        updated = done_pending = False
        try:
            while True:
                kind, text, tag = log_queue.get_nowait()
                if kind == "done":
                    done_pending = True
                    continue
                if not updated:
                    output_text.config(state="normal")
                    updated = True
                output_text.insert(tk.END, text or "", tag)
        except queue.Empty:
            pass
        if updated:
            output_text.see(tk.END)
            output_text.config(state="disabled")
        if done_pending:
            set_running_state(False)
        root.after(80, flush_log)

    def clear_log():
        output_text.config(state="normal")
        output_text.delete("1.0", tk.END)
        output_text.config(state="disabled")

    def classify_line_tag(line: str) -> str | None:
        if any(k in line for k in ("Traceback", "Error:", "Exception:", "失敗", "❌")):
            return "error"
        return "warn" if any(k in line for k in ("⚠", "待檢查", "略過")) else None

    def read_output(process: subprocess.Popen, title: str):
        nonlocal is_busy
        assert process.stdout is not None
        for line in iter(process.stdout.readline, ""):
            log(line, classify_line_tag(line))
        process.stdout.close()
        code = process.wait()
        with process_lock:
            is_busy = False
        log(stamp(f"{title} 結束 (代碼 {code})"), "info" if code == 0 else "error")
        log_queue.put(("done", None, None))

    def run_subproc_task(title: str, task_name: str):
        nonlocal current_process, is_busy
        if not (py_exe := find_python_executable()):
            log(stamp("找不到本機 Python 執行檔，請確認已安裝 Python 並加入 PATH"), "error")
            return
        with process_lock:
            if is_busy or (current_process and current_process.poll() is None):
                log(stamp("已有任務執行中，請先等待或按「停止執行」"), "warn")
                return
            os.makedirs(PIC_DIR, exist_ok=True)
            log(stamp(f"開始執行：{title}"), "info")
            flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
            try:
                current_process = subprocess.Popen(
                    [py_exe, "-u", WORKER_SCRIPT, "--task", task_name, "--base-dir", BASE_DIR],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    env=build_clean_child_env(), cwd=BASE_DIR, creationflags=flags,
                )
                is_busy = True
            except Exception as e:
                log(stamp(f"啟動失敗：{e}"), "error")
                return
            set_running_state(True, cancellable=True)
            threading.Thread(target=read_output, args=(current_process, title), daemon=True).start()

    def run_builtin_task(title: str, worker_fn):
        nonlocal is_busy
        with process_lock:
            if is_busy or (current_process and current_process.poll() is None):
                log(stamp("已有任務執行中，請稍候"), "warn")
                return
            is_busy = True
        os.makedirs(PIC_DIR, exist_ok=True)
        log(stamp(f"開始執行：{title}"), "info")
        set_running_state(True, cancellable=False)

        def wrapper():
            nonlocal is_busy
            try:
                worker_fn()
                log(stamp(f"{title} 執行完畢"), "info")
            except Exception as e:
                log(stamp(f"{title} 發生錯誤：{e}"), "error")
            finally:
                with process_lock:
                    is_busy = False
                log_queue.put(("done", None, None))

        threading.Thread(target=wrapper, daemon=True).start()

    def batch_rename_pic_files(transform_fn, verb: str):
        files = list_pic_files(PIC_DIR)
        if not files:
            log("pic 資料夾內目前沒有檔案。\n", "warn")
            return
        changed = 0
        for fname in files:
            stem, ext = os.path.splitext(fname)
            new_stem = sanitize_filename_stem(transform_fn(stem))
            if not new_stem or new_stem == stem:
                continue
            old_path = os.path.join(PIC_DIR, fname)
            new_path = unique_target_path(PIC_DIR, new_stem, ext, old_path)
            try:
                os.rename(old_path, new_path)
                changed += 1
                log(f"  ✅ {fname} → {os.path.basename(new_path)}\n")
            except OSError as e:
                log(f"  ⚠ 更名失敗 ({fname})：{e}\n", "warn")
        log(f"共檢查 {len(files)} 個檔案，已{verb} {changed} 個檔名。\n", "info")

    def task_export_filelist():
        filenames = [f for _, _, files in os.walk(PIC_DIR) for f in sorted(files) if f.lower() not in SKIP_FILES]
        with open(FILE_LIST_PATH, "w", encoding="utf-8") as f:
            f.writelines(f"{name}\n" for name in filenames)
        log(f"已輸出 {len(filenames)} 個檔名至 file_list.txt\n", "info")

    def task_convert_s2t():
        converter, engine_name = make_s2t_converter()
        if converter is None:
            log("找不到可用的簡轉繁模組（請安裝 zhconv 或 opencc）\n", "error")
            return
        log(f"使用轉換引擎：{engine_name}\n")
        batch_rename_pic_files(converter, "轉換")

    def task_fix_typos():
        def apply_typos(stem: str) -> str:
            for wrong, right in TYPO_RULES.items():
                stem = stem.replace(wrong, right)
            return stem
        batch_rename_pic_files(apply_typos, "修正")

    def open_path(path: str, label: str):
        if not os.path.exists(path):
            log(stamp(f"尚無 {label}（{os.path.basename(path)}）"), "warn")
            return
        os.startfile(path)

    def stop_script():
        with process_lock:
            proc = current_process
        if proc and proc.poll() is None:
            log(stamp("正在終止程式..."), "warn")
            terminate_process_tree(proc)

    def on_close():
        with process_lock:
            proc = current_process
        if proc and proc.poll() is None:
            terminate_process_tree(proc)
        root.destroy()

    btn_frame = tk.Frame(root)
    btn_frame.grid(row=0, column=1, padx=(6, 10), pady=10, sticky="n")

    def add_section(title: str, pady_top: int = 10):
        tk.Label(btn_frame, text=title, fg="#444", font=(FONT_UI[0], 9, "bold")).pack(anchor="w", pady=(pady_top, 2))

    def add_btn(text: str, cmd, track: bool = False, **kw) -> tk.Button:
        b = tk.Button(btn_frame, text=text, font=FONT_UI, width=26, command=cmd, **kw)
        b.pack(fill="x", pady=3)
        if track:
            action_buttons.append(b)
        return b

    add_section("主要功能", 0)
    for label, task_key in (("寫入檔案註解", "comment"), ("OCR 辨識改檔名", "ocr")):
        add_btn(label, lambda t=label, k=task_key: run_subproc_task(t, k), track=True)
    add_btn("匯出檔名清單", lambda: run_builtin_task("匯出檔名清單", task_export_filelist), track=True)

    add_section("檔名整理")
    for label, fn in (("檔名簡轉繁 (簡→繁)", task_convert_s2t), ("檔名修字 (她→他 / 妳→你)", task_fix_typos)):
        add_btn(label, lambda t=label, f=fn: run_builtin_task(t, f), track=True)

    add_section("檢視與控制")
    add_btn("開啟 pic 資料夾", lambda: open_path(PIC_DIR, "pic 資料夾"))
    add_btn("開啟 OCR 紀錄 (ocr_log.csv)", lambda: open_path(OCR_LOG_PATH, "OCR 紀錄"))
    stop_button = tk.Button(btn_frame, text="停止執行", font=FONT_UI, width=26, command=stop_script, state="disabled", fg="#c62828")
    stop_button.pack(fill="x", pady=(8, 3))
    add_btn("清除 Log", clear_log)

    root.grid_columnconfigure(0, weight=1)
    root.grid_rowconfigure(0, weight=1)
    root.bind("<FocusIn>", lambda e: schedule_refresh_status() if e.widget is root else None)
    root.protocol("WM_DELETE_WINDOW", on_close)

    refresh_status()
    log(stamp("就緒，請按右側按鈕執行功能"), "info")
    flush_log()
    root.mainloop()


if __name__ == "__main__":
    main()
