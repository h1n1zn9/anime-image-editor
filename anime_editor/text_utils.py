import ctypes
from ctypes import wintypes
import os
import re
import unicodedata
from .config import RESERVED, TYPO_RULES

CJK_RANGE = "\u4e00-\u9fff"
RE_LE_END = re.compile(rf"(?<=[{CJK_RANGE}])[37](?![0-9A-Za-z{CJK_RANGE}])")
RE_DIGIT_MID = re.compile(rf"(?<=[{CJK_RANGE}])[37](?=[{CJK_RANGE}])")
INVALID_WIN_CHARS = set('<>:"/\\|?*')
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

def sanitize_csv_cell(val) -> str:
    """防止試算表公式注入：開頭為 = + - @ \\t \\r 時加上單引號前綴"""
    s = "" if val is None else str(val)
    return ("'" + s) if s.startswith(CSV_FORMULA_PREFIXES) else s


def sanitize_filename_stem(stem: str, max_len: int | None = None) -> str:
    """統一清理 Windows 檔名主體（移除非法字元、尾端空白/點、保留字）"""
    cleaned = "".join(c for c in stem if ord(c) >= 32 and c not in INVALID_WIN_CHARS).strip().rstrip(" .")
    if max_len is not None:
        cleaned = cleaned[:max_len].strip().rstrip(" .")
    return "" if (not cleaned or cleaned.split(".", 1)[0].rstrip(" ").lower() in RESERVED) else cleaned


def clean_ocr_text(text: str, typo_rules=None, max_len=40, s2t_fn=None) -> str:
    """正規化 OCR 輸出並套用 TYPO_RULES 與檔名清理"""
    text = unicodedata.normalize("NFKC", text)
    if s2t_fn:
        text = s2t_fn(text)
    for wrong, right in (TYPO_RULES if typo_rules is None else typo_rules).items():
        text = text.replace(wrong, right)
    text = RE_LE_END.sub("了", text)
    text = re.sub(r"(?<![A-Za-z])F(?![A-Za-z])", "FX", text)
    text = "".join(c for c in text if c.isalnum() or c in (" ", "_"))
    return sanitize_filename_stem(" ".join(text.split()), max_len=max_len)



def merge_ocr_boxes(boxes, height_ratio=.6, cjk_min_conf=.30, ascii_min_conf=.70, bilingual_cjk_only=False):
    items = []
    for box, text, conf in boxes:
        text = text.strip()
        if not text or conf < (ascii_min_conf if text.isascii() else cjk_min_conf):
            continue
        ys, xs = [p[1] for p in box], [p[0] for p in box]
        items.append((min(ys), min(xs), max(ys) - min(ys), text, conf))
    if not items or (max_h := max(it[2] for it in items)) <= 0:
        return "", 0.0
    items = [it for it in items if it[2] >= max_h * height_ratio]

    rows = []
    for item in sorted(items):
        if item[2] <= 0:
            continue
        if not rows or item[0] - rows[-1][0][0] > max_h * .5:
            rows.append([])
        rows[-1].append(item)
    if bilingual_cjk_only:
        rows = [row for row in rows if any(re.search(f"[{CJK_RANGE}]", x[3]) for x in row)] or rows
    ordered = [x for row in rows for x in sorted(row, key=lambda x: x[1])]
    if not ordered:
        return "", 0.
    return " ".join(x[3] for x in ordered), float(sum(x[4] for x in ordered) / len(ordered))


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


