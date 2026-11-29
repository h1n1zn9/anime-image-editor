import argparse
import csv
import ctypes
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

# 固定錯字修正表（OCR 與「檔名修字」共用，可自行擴充）
FIXES = {
    "她": "他",
    "妳": "你",
    "瀦": "豬",
    "東酉": "東西",
}

REPLACE_RULES = {
    "她": "他",
    "妳": "你",
    "瀦": "豬",
}

RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{n}" for n in range(1, 10)),
    *(f"lpt{n}" for n in range(1, 10)),
}

CJK_RANGE = "\u4e00-\u9fff"
RE_LE_END = re.compile(rf"(?<=[{CJK_RANGE}])[37](?![0-9A-Za-z{CJK_RANGE}])")
RE_DIGIT_MID = re.compile(rf"(?<=[{CJK_RANGE}])[37](?=[{CJK_RANGE}])")
# =====================================================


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


# =====================================================
# 子程序任務實作（由本機 Python 執行，支援隨時中止與 GPU 釋放）
# =====================================================
def worker_write_comment(base_dir: str):
    from win32com.propsys import propsys

    pic_dir = os.path.join(base_dir, "pic")
    os.makedirs(pic_dir, exist_ok=True)
    files = sorted(
        f
        for f in os.listdir(pic_dir)
        if os.path.isfile(os.path.join(pic_dir, f)) and f.lower().endswith(COMMENT_EXTS)
    )

    if not files:
        print("pic 資料夾內沒有可處理的圖片。")
        return

    pk = propsys.PSGetPropertyKeyFromName("System.Comment")
    gps_readwrite = 2
    ok_count = 0
    skip_count = 0

    for idx, fname in enumerate(files, 1):
        full_path = os.path.join(pic_dir, fname)
        stem = os.path.splitext(fname)[0]
        try:
            ps = propsys.SHGetPropertyStoreFromParsingName(full_path, None, gps_readwrite)
            ps.SetValue(pk, propsys.PROPVARIANTType(stem))
            ps.Commit()
            ps = None
            ok_count += 1
            print(f"[{idx}/{len(files)}] ✅ 已寫入註解: {fname}")
        except Exception as e:
            skip_count += 1
            print(f"[{idx}/{len(files)}] ⚠ 無法寫入註解 ({fname}): {e}")

    print(f"---------執行完畢（成功 {ok_count} 筆，略過/不支援 {skip_count} 筆）---------")


def worker_ocr_rename(base_dir: str):
    import easyocr
    import numpy as np
    import torch
    from PIL import Image

    pic_dir = os.path.join(base_dir, "pic")
    log_csv = os.path.join(base_dir, "ocr_log.csv")
    os.makedirs(pic_dir, exist_ok=True)

    files = sorted(
        f
        for f in os.listdir(pic_dir)
        if os.path.isfile(os.path.join(pic_dir, f)) and f.lower().endswith(OCR_EXTS)
    )
    if not files:
        print("pic 資料夾內沒有可辨識的圖片。")
        return

    resample_lanczos = getattr(Image, "Resampling", Image).LANCZOS

    def is_ascii(s: str) -> bool:
        return all(ord(c) < 128 for c in s)

    def ocr_image(reader, path: str) -> tuple[str, float]:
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
            if not text:
                continue
            min_conf = ASCII_MIN_CONF if is_ascii(text) else CJK_MIN_CONF
            if conf < min_conf:
                continue
            ys = [p[1] for p in box]
            xs = [p[0] for p in box]
            items.append((min(ys), min(xs), max(ys) - min(ys), text, conf))

        if not items:
            return "", 0.0

        max_h = max(it[2] for it in items)
        items = [it for it in items if it[2] >= max_h * HEIGHT_RATIO]
        items.sort(key=lambda it: (round(it[0] / max_h), it[1]))
        text = " ".join(it[3] for it in items)
        avg_conf = sum(it[4] for it in items) / len(items)
        return text, avg_conf

    def clean_text(text: str) -> str:
        text = unicodedata.normalize("NFKC", text)
        for wrong, right in FIXES.items():
            text = text.replace(wrong, right)
        text = RE_LE_END.sub("了", text)
        text = re.sub(r"(?<![A-Za-z])F(?![A-Za-z])", "FX", text)
        text = "".join(c for c in text if c.isalnum() or c in (" ", "_"))
        text = " ".join(text.split())
        return text[:MAX_LEN].strip()

    use_gpu = torch.cuda.is_available()
    print(f"載入 EasyOCR 模型中（裝置：{'GPU' if use_gpu else 'CPU'}，共 {len(files)} 張圖片）...")
    reader = easyocr.Reader(["ch_tra", "en"], gpu=use_gpu, verbose=False)
    log_rows = []

    for i, fname in enumerate(files, 1):
        old_path = os.path.join(pic_dir, fname)
        ext = os.path.splitext(fname)[1].lower()
        print(f"[{i}/{len(files)}] {fname}")

        try:
            raw, conf = ocr_image(reader, old_path)
        except Exception as e:
            print(f"  ❌ 辨識失敗：{e}")
            log_rows.append([fname, "", "", 0, "錯誤"])
            continue

        name = clean_text(raw)
        bad = (not name) or name.lower() in RESERVED
        low = conf < MIN_AVG_CONF or bool(RE_DIGIT_MID.search(name))
        if bad:
            print("  ⚠ 無有效文字，保留原檔名")
            log_rows.append([fname, fname, raw, f"{conf:.2f}", "略過"])
            continue
        if low:
            name = REVIEW_PREFIX + name

        target_fname = f"{name}{ext}"
        if fname == target_fname:
            print(f"  → 檔名不變：{fname} (信心 {conf:.2f})")
            log_rows.append([fname, fname, raw, f"{conf:.2f}", "待檢查" if low else "未變更"])
            continue

        new_path = unique_target_path(pic_dir, name, ext, old_path=old_path)
        os.rename(old_path, new_path)
        new_fname = os.path.basename(new_path)
        status = "待檢查" if low else "OK"
        print(f"  → {new_fname} (信心 {conf:.2f})")
        log_rows.append([fname, new_fname, raw, f"{conf:.2f}", status])

    try:
        with open(log_csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["原檔名", "新檔名", "OCR原始文字", "平均信心", "狀態"])
            w.writerows(log_rows)
        print("---------執行完畢，紀錄已存到 ocr_log.csv---------")
    except PermissionError:
        print("⚠ 執行完畢，但無法寫入 ocr_log.csv（請先關閉開啟該檔案的程式）")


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
    if args.task == "comment":
        worker_write_comment(base_dir)
    elif args.task == "ocr":
        worker_ocr_rename(base_dir)
    sys.exit(0)


dispatch_cli_if_requested()

# =====================================================
# 主視窗 GUI（僅在未帶 --task 參數時載入）
# =====================================================
import tkinter as tk  # noqa: E402
from tkinter import scrolledtext  # noqa: E402

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if IS_FROZEN
    else os.path.dirname(os.path.abspath(__file__))
)
RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
WORKER_SCRIPT = (
    os.path.join(RESOURCE_DIR, "window.py") if IS_FROZEN else os.path.abspath(__file__)
)
os.chdir(BASE_DIR)

PIC_DIR = os.path.join(BASE_DIR, "pic")
ICON_PATH = (
    os.path.join(RESOURCE_DIR, "001.ico")
    if os.path.exists(os.path.join(RESOURCE_DIR, "001.ico"))
    else os.path.join(BASE_DIR, "001.ico")
)
OCR_LOG_PATH = os.path.join(BASE_DIR, "ocr_log.csv")
FILE_LIST_PATH = os.path.join(BASE_DIR, "file_list.txt")

os.makedirs(PIC_DIR, exist_ok=True)


def find_python_executable() -> str | None:
    """取得用來執行子任務的本機 Python 執行檔路徑"""
    if not IS_FROZEN:
        return sys.executable

    meipass_norm = os.path.normcase(os.path.abspath(RESOURCE_DIR))
    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not path_dir or "windowsapps" in path_dir.lower():
            continue
        if os.path.normcase(os.path.abspath(path_dir)).startswith(meipass_norm):
            continue
        candidate = os.path.join(path_dir, "python.exe")
        if os.path.isfile(candidate):
            return candidate

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        py_root = os.path.join(local_app, "Programs", "Python")
        if os.path.isdir(py_root):
            for name in sorted(os.listdir(py_root), reverse=True):
                if name.lower().startswith("python"):
                    candidate = os.path.join(py_root, name, "python.exe")
                    if os.path.isfile(candidate):
                        return candidate

    return shutil.which("py")


def build_clean_child_env() -> dict[str, str]:
    """建立乾淨的子程序環境變數（避免 PyInstaller 暫存目錄干擾外部 Python）"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if IS_FROZEN:
        meipass_norm = os.path.normcase(os.path.abspath(RESOURCE_DIR))
        clean_paths = [
            p
            for p in env.get("PATH", "").split(os.pathsep)
            if p and not os.path.normcase(os.path.abspath(p)).startswith(meipass_norm)
        ]
        env["PATH"] = os.pathsep.join(clean_paths)
        for key in ("TCL_LIBRARY", "TK_LIBRARY", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
    return env


def make_s2t_converter():
    """建立簡轉繁轉換函式：優先使用 opencc，其次 zhconv，最後使用 Windows 內建 API"""
    try:
        import opencc  # type: ignore

        cc = opencc.OpenCC("s2t.json")
        return cc.convert, "OpenCC"
    except Exception:
        pass

    try:
        import zhconv  # type: ignore

        _ = zhconv.convert("测", "zh-tw")
        return lambda s: zhconv.convert(s, "zh-tw"), "zhconv (zh-tw)"
    except Exception:
        pass

    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        lcmap_flag = 0x04000000  # LCMAP_TRADITIONAL_CHINESE

        def win_s2t(text: str) -> str:
            if not text:
                return text
            size = kernel32.LCMapStringEx(
                "zh-TW", lcmap_flag, text, len(text), None, 0, None, None, 0
            )
            if size <= 0:
                return text
            buf = ctypes.create_unicode_buffer(size)
            kernel32.LCMapStringEx(
                "zh-TW", lcmap_flag, text, len(text), buf, size, None, None, 0
            )
            return buf.value

        return win_s2t, "Windows API"

    return None, None


# ---------- 建立主視窗 ----------
root = tk.Tk()
root.title("動畫圖編輯器")
root.minsize(680, 440)

if os.path.exists(ICON_PATH):
    try:
        root.iconbitmap(ICON_PATH)
    except Exception:
        pass

FONT_UI = ("Microsoft JhengHei UI", 9)
FONT_LOG = ("Microsoft JhengHei UI", 10)

left_frame = tk.Frame(root)
left_frame.grid(row=0, column=0, padx=(10, 6), pady=10, sticky="nsew")
left_frame.grid_columnconfigure(0, weight=1)
left_frame.grid_rowconfigure(0, weight=1)

output_text = scrolledtext.ScrolledText(
    left_frame, width=54, height=22, wrap=tk.WORD, state="disabled", font=FONT_LOG
)
output_text.grid(row=0, column=0, sticky="nsew")
output_text.tag_config("info", foreground="#008a63")
output_text.tag_config("warn", foreground="#b36b00")
output_text.tag_config("error", foreground="#c62828")

status_var = tk.StringVar(value="")
status_label = tk.Label(left_frame, textvariable=status_var, anchor="w", fg="#555", font=FONT_UI)
status_label.grid(row=1, column=0, pady=(6, 0), sticky="ew")

log_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
current_process: subprocess.Popen | None = None
is_busy = False
process_lock = threading.Lock()
action_buttons: list[tk.Button] = []


def count_pic_images() -> int:
    if not os.path.isdir(PIC_DIR):
        return 0
    return sum(
        1
        for f in os.listdir(PIC_DIR)
        if os.path.isfile(os.path.join(PIC_DIR, f)) and f.lower().endswith(IMAGE_EXTS)
    )


def refresh_status():
    status_var.set(f"pic 資料夾目前共 {count_pic_images()} 張圖片")


def log(text: str, tag: str | None = None):
    log_queue.put((text, tag))


def stamp(msg: str) -> str:
    return f"[{datetime.now():%H:%M:%S}] {msg}\n"


def flush_log():
    updated = False
    try:
        while True:
            text, tag = log_queue.get_nowait()
            if not updated:
                output_text.config(state="normal")
                updated = True
            output_text.insert(tk.END, text, tag)
    except queue.Empty:
        pass
    if updated:
        output_text.see(tk.END)
        output_text.config(state="disabled")
    root.after(80, flush_log)


def clear_log():
    output_text.config(state="normal")
    output_text.delete("1.0", tk.END)
    output_text.config(state="disabled")


def set_running_state(running: bool, cancellable: bool = False):
    for b in action_buttons:
        b.config(state="disabled" if running else "normal")
    stop_button.config(state="normal" if (running and cancellable) else "disabled")
    if not running:
        refresh_status()


def classify_line_tag(line: str) -> str | None:
    if any(k in line for k in ("Traceback", "Error:", "Exception:", "失敗", "❌")):
        return "error"
    if any(k in line for k in ("⚠", "待檢查", "略過")):
        return "warn"
    return None


def read_output(process: subprocess.Popen, title: str):
    global is_busy
    assert process.stdout is not None
    for line in iter(process.stdout.readline, ""):
        log(line, classify_line_tag(line))
    process.stdout.close()
    code = process.wait()
    with process_lock:
        is_busy = False
    tag = "info" if code == 0 else "error"
    log(stamp(f"{title} 結束 (代碼 {code})"), tag)
    root.after(0, lambda: set_running_state(False))


def run_subproc_task(title: str, task_name: str):
    """透過內嵌腳本與本機 Python 執行任務（完全不依賴外部 .py 檔，且支援隨時停止）"""
    global current_process, is_busy
    py_exe = find_python_executable()
    if not py_exe:
        log(stamp("找不到本機 Python 執行檔，請確認已安裝 Python 並加入 PATH"), "error")
        return

    with process_lock:
        if is_busy or (current_process and current_process.poll() is None):
            log(stamp("已有任務執行中，請先等待或按「停止執行」"), "warn")
            return

        os.makedirs(PIC_DIR, exist_ok=True)
        log(stamp(f"開始執行：{title}"), "info")
        env = build_clean_child_env()
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            current_process = subprocess.Popen(
                [py_exe, "-u", WORKER_SCRIPT, "--task", task_name, "--base-dir", BASE_DIR],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=BASE_DIR,
                creationflags=flags,
            )
            is_busy = True
        except Exception as e:
            log(stamp(f"啟動失敗：{e}"), "error")
            return

        set_running_state(True, cancellable=True)
        threading.Thread(
            target=read_output, args=(current_process, title), daemon=True
        ).start()


def run_builtin_task(title: str, worker_fn):
    """在背景執行緒執行快速內建任務（免呼叫外部 Python）"""
    global is_busy
    with process_lock:
        if is_busy or (current_process and current_process.poll() is None):
            log(stamp("已有任務執行中，請稍候"), "warn")
            return
        is_busy = True

    os.makedirs(PIC_DIR, exist_ok=True)
    log(stamp(f"開始執行：{title}"), "info")
    set_running_state(True, cancellable=False)

    def wrapper():
        global is_busy
        try:
            worker_fn()
            log(stamp(f"{title} 執行完畢"), "info")
        except Exception as e:
            log(stamp(f"{title} 發生錯誤：{e}"), "error")
        finally:
            with process_lock:
                is_busy = False
            root.after(0, lambda: set_running_state(False))

    threading.Thread(target=wrapper, daemon=True).start()


def task_export_filelist():
    """內建功能：匯出 pic 資料夾內所有檔名至 file_list.txt"""
    filenames = []
    for _, _, files in os.walk(PIC_DIR):
        for file in sorted(files):
            if file.lower() not in SKIP_FILES:
                filenames.append(file)

    with open(FILE_LIST_PATH, "w", encoding="utf-8") as f:
        for name in filenames:
            f.write(f"{name}\n")

    log(f"已輸出 {len(filenames)} 個檔名至 file_list.txt\n", "info")


def task_convert_s2t():
    """內建功能：將 pic 資料夾內的檔案名稱由簡體轉為繁體"""
    converter, engine_name = make_s2t_converter()
    if converter is None:
        log("找不到可用的簡轉繁模組（請安裝 zhconv 或 opencc）\n", "error")
        return

    log(f"使用轉換引擎：{engine_name}\n")
    files = sorted(f for f in os.listdir(PIC_DIR) if os.path.isfile(os.path.join(PIC_DIR, f)))
    if not files:
        log("pic 資料夾內目前沒有檔案。\n", "warn")
        return

    changed = 0
    for fname in files:
        stem, ext = os.path.splitext(fname)
        new_stem = converter(stem).strip()
        if not new_stem or new_stem == stem:
            continue
        old_path = os.path.join(PIC_DIR, fname)
        new_path = unique_target_path(PIC_DIR, new_stem, ext, old_path)
        new_name = os.path.basename(new_path)
        os.rename(old_path, new_path)
        changed += 1
        log(f"  ✅ {fname} → {new_name}\n")

    log(f"共檢查 {len(files)} 個檔案，已轉換 {changed} 個檔名。\n", "info")


def task_fix_typos():
    """內建功能：依 REPLACE_RULES 批次修正檔名常見錯字（她→他、妳→你、瀦→豬）"""
    files = sorted(f for f in os.listdir(PIC_DIR) if os.path.isfile(os.path.join(PIC_DIR, f)))
    if not files:
        log("pic 資料夾內目前沒有檔案。\n", "warn")
        return

    changed = 0
    for fname in files:
        stem, ext = os.path.splitext(fname)
        new_stem = stem
        for wrong, right in REPLACE_RULES.items():
            new_stem = new_stem.replace(wrong, right)
        if new_stem == stem:
            continue
        old_path = os.path.join(PIC_DIR, fname)
        new_path = unique_target_path(PIC_DIR, new_stem, ext, old_path)
        new_name = os.path.basename(new_path)
        os.rename(old_path, new_path)
        changed += 1
        log(f"  ✅ {fname} → {new_name}\n")

    log(f"共檢查 {len(files)} 個檔案，已修正 {changed} 個檔名。\n", "info")


def open_path(path: str, label: str):
    if not os.path.exists(path):
        log(stamp(f"尚無 {label}（{os.path.basename(path)}）"), "warn")
        return
    os.startfile(path)


def stop_script():
    with process_lock:
        if current_process and current_process.poll() is None:
            log(stamp("正在終止程式..."), "warn")
            current_process.terminate()


def on_close():
    with process_lock:
        proc = current_process
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
    root.destroy()


# ---------- 右側按鈕區（註解在上、OCR 在下） ----------
btn_frame = tk.Frame(root)
btn_frame.grid(row=0, column=1, padx=(6, 10), pady=10, sticky="n")

tk.Label(btn_frame, text="主要功能", fg="#444", font=(FONT_UI[0], 9, "bold")).pack(
    anchor="w", pady=(0, 2)
)

for label, task_key in [
    ("寫入檔案註解", "comment"),
    ("OCR 辨識改檔名", "ocr"),
]:
    btn = tk.Button(
        btn_frame,
        text=label,
        font=FONT_UI,
        width=26,
        command=lambda t=label, k=task_key: run_subproc_task(t, k),
    )
    btn.pack(fill="x", pady=3)
    action_buttons.append(btn)

btn_export = tk.Button(
    btn_frame,
    text="匯出檔名清單",
    font=FONT_UI,
    width=26,
    command=lambda: run_builtin_task("匯出檔名清單", task_export_filelist),
)
btn_export.pack(fill="x", pady=3)
action_buttons.append(btn_export)

tk.Label(btn_frame, text="檔名整理", fg="#444", font=(FONT_UI[0], 9, "bold")).pack(
    anchor="w", pady=(10, 2)
)
for label, fn in [
    ("檔名簡轉繁 (簡→繁)", task_convert_s2t),
    ("檔名修字 (她→他 / 妳→你)", task_fix_typos),
]:
    btn = tk.Button(
        btn_frame,
        text=label,
        font=FONT_UI,
        width=26,
        command=lambda t=label, f=fn: run_builtin_task(t, f),
    )
    btn.pack(fill="x", pady=3)
    action_buttons.append(btn)

tk.Label(btn_frame, text="檢視與控制", fg="#444", font=(FONT_UI[0], 9, "bold")).pack(
    anchor="w", pady=(10, 2)
)
tk.Button(
    btn_frame,
    text="開啟 pic 資料夾",
    font=FONT_UI,
    width=26,
    command=lambda: open_path(PIC_DIR, "pic 資料夾"),
).pack(fill="x", pady=3)
tk.Button(
    btn_frame,
    text="開啟 OCR 紀錄 (ocr_log.csv)",
    font=FONT_UI,
    width=26,
    command=lambda: open_path(OCR_LOG_PATH, "OCR 紀錄"),
).pack(fill="x", pady=3)

stop_button = tk.Button(
    btn_frame,
    text="停止執行",
    font=FONT_UI,
    width=26,
    command=stop_script,
    state="disabled",
    fg="#c62828",
)
stop_button.pack(fill="x", pady=(8, 3))
tk.Button(btn_frame, text="清除 Log", font=FONT_UI, width=26, command=clear_log).pack(
    fill="x", pady=3
)

root.grid_columnconfigure(0, weight=1)
root.grid_rowconfigure(0, weight=1)
root.bind("<FocusIn>", lambda e: refresh_status() if e.widget is root else None)
root.protocol("WM_DELETE_WINDOW", on_close)

refresh_status()
log(stamp("就緒，請按右側按鈕執行功能"), "info")
flush_log()
root.mainloop()
