import hashlib
import sqlite3
import threading
import time
import shutil
import importlib.util
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .winocr import WinRTOCREngine


import csv
import os
from .config import EditorConfig, OCR_LOG_HEADER, OCR_EXTS
from .text_utils import sanitize_csv_cell, merge_ocr_boxes, clean_ocr_text, RE_DIGIT_MID, make_s2t_converter, sanitize_filename_stem
from .file_ops import list_pic_files, unique_target_path, _move, record_completed, RenameOp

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


def load_and_crop_subtitle(path, cfg=None):
    import numpy as np
    cfg = cfg or EditorConfig()
    try:
        import cv2
    except ImportError:
        cv2 = None
    img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR) if cv2 else None
    if img is None:
        from PIL import Image
        with Image.open(path) as im:
            img = np.asarray(im.convert("RGB"))
    else:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    roi = img[int(len(img)*(1-cfg.subtitle_ratio)):]
    h, w = roi.shape[:2]
    target = h * cfg.upscale
    if cfg.adaptive_scale:
        target = min(260, target) if h < 180 else h if h <= 420 else 360
    if target != h:
        size = (max(1, round(w*target/h)), target)
        if cv2:
            roi = cv2.resize(roi, size, interpolation=cv2.INTER_AREA if target<h else cv2.INTER_CUBIC)
        else:
            roi = np.asarray(Image.fromarray(roi).resize(size, Image.Resampling.BICUBIC))
    if cv2 and cfg.contrast_boost:
        lab = cv2.cvtColor(roi, cv2.COLOR_RGB2LAB)
        lab[:,:,0] = cv2.createCLAHE(2., (8,8)).apply(lab[:,:,0])
        roi = cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
        roi = cv2.addWeighted(roi, 1.2, cv2.GaussianBlur(roi,(3,3),0), -.2, 0)
    return roi.copy() if roi.base is not None else np.ascontiguousarray(roi)


def ocr_image(reader, path):
    return merge_ocr_boxes(reader.readtext(load_and_crop_subtitle(path)))


class OcrCache:
    def __init__(self, base_dir):
        self.lock = threading.Lock()
        self.db = None
        try:
            self.db = sqlite3.connect(Path(base_dir)/"ocr_cache.sqlite", check_same_thread=False, timeout=.5)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS roi (key TEXT PRIMARY KEY, raw_text TEXT, conf REAL, updated_at REAL)")
        except sqlite3.Error:
            self.close()

    @staticmethod
    def make_key(engine_id, params_sig, roi):
        h = hashlib.blake2b(repr((engine_id, params_sig, getattr(roi,"shape",None))).encode())
        h.update(roi)
        return h.hexdigest()

    def get(self, key):
        with self.lock:
            if self.db:
                try:
                    return self.db.execute("SELECT raw_text, conf FROM roi WHERE key=?", (key,)).fetchone()
                except sqlite3.Error:
                    return None

    def put(self, key, raw_text, conf):
        with self.lock:
            if self.db:
                try:
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO roi VALUES(?,?,?,?)", (key, raw_text, conf, time.time()))
                except sqlite3.Error:
                    pass

    def close(self):
        if self.db:
            self.db.close()
            self.db = None


def _cuda():
    try:
        import torch
        return torch.cuda.is_available()
    except (ImportError, OSError):
        return False


class EasyOCREngine:
    engine_id = "easyocr"

    def __init__(self, cfg):
        import easyocr
        import torch
        self.torch = torch
        gpu = _cuda()
        if gpu:
            torch.backends.cudnn.benchmark = True
        with torch.inference_mode():
            self.reader = easyocr.Reader(["ch_tra","en"], gpu=gpu, verbose=False)
            rec = getattr(self.reader, "recognizer", None)
            if rec is not None and hasattr(rec, "modules"):
                for mod in rec.modules():
                    if isinstance(mod, torch.nn.RNNBase):
                        mod.flatten_parameters()
        self.params = dict(batch_size=cfg.batch_size, decoder="greedy", canvas_size=1280)

    def recognize_batch(self, images):
        with self.torch.inference_mode():
            if len(images)>1 and len({im.shape for im in images})==1:
                try:
                    result = self.reader.readtext_batched(images, **self.params)
                    if len(result)==len(images):
                        return result
                except Exception:
                    pass
            return [self.reader.readtext(im, **self.params) for im in images]

    def release(self):
        self.reader = None
        if self.torch.cuda.is_available():
            self.torch.cuda.empty_cache()


class RapidOCREngine:
    engine_id = "rapidocr"

    @staticmethod
    def is_available():
        return any(importlib.util.find_spec(m) for m in ("rapidocr_onnxruntime","rapidocr"))

    def __init__(self, cfg):
        import onnxruntime as ort
        gpu = "CUDAExecutionProvider" in ort.get_available_providers()
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            from rapidocr import RapidOCR
            self.model = RapidOCR(params={"EngineConfig.onnxruntime.use_cuda":gpu})
        else:
            self.model = RapidOCR(det_use_cuda=gpu, cls_use_cuda=gpu, rec_use_cuda=gpu)

    def readtext(self, img):
        out = self.model(img[:,:,::-1].copy())
        if isinstance(out, tuple):
            return out[0] or []
        return [] if out.boxes is None else list(zip(out.boxes,out.txts,out.scores))

    def release(self):
        self.model = None


def create_ocr_engine(cfg):
    engines = dict(rapidocr=RapidOCREngine, easyocr=EasyOCREngine, winocr=WinRTOCREngine)
    if cfg.engine != "auto":
        return engines[cfg.engine](cfg)
    if RapidOCREngine.is_available():
        try:
            return RapidOCREngine(cfg)
        except Exception:
            pass
    if _cuda():
        try:
            return EasyOCREngine(cfg)
        except Exception:
            if not WinRTOCREngine.is_available():
                raise
    try:
        return WinRTOCREngine(cfg)
    except (OSError, RuntimeError):
        return EasyOCREngine(cfg)


def _recognize(engine, images, cfg):
    if hasattr(engine, "recognize_batch"):
        results = engine.recognize_batch(images)
    else:
        results = [engine.readtext(img) for img in images]
    return [r if isinstance(r, tuple) and len(r)==2 and isinstance(r[0],str)
            else merge_ocr_boxes(r, cfg.height_ratio, cfg.cjk_min_conf, cfg.ascii_min_conf,
                                 cfg.bilingual_cjk_only) for r in results]


def run_ocr_pipeline(base_dir, cfg=None, pic_dir=None, dry_run=False, engine=None,
                     cancel_event=None, event_cb=None, engine_factory=None):
    base = Path(base_dir)
    cfg = cfg or EditorConfig.load(base/"config.json")
    folder = Path(pic_dir or base/"pic")
    files = list_pic_files(folder, OCR_EXTS)
    log = base/"ocr_log.csv"
    cancelled = lambda: cancel_event and cancel_event.is_set()
    if not files or cancelled():
        return []
    if not dry_run and log.exists():
        with open(log, "r+b"):
            pass
    events = []
    with ExitStack() as stack:
        if engine is None and engine_factory:
            engine = engine_factory(cfg)
        if engine is None:
            engine = create_ocr_engine(cfg)
            if hasattr(engine, "release"):
                stack.callback(engine.release)
        converter = make_s2t_converter()[0] if cfg.auto_s2t else None
        cache = OcrCache(base) if cfg.use_cache else None
        if cache:
            stack.callback(cache.close)
        engine_id = getattr(engine, "engine_id", type(engine).__name__)
        sig = (cfg.subtitle_ratio, cfg.upscale, cfg.adaptive_scale, cfg.contrast_boost,
               cfg.height_ratio, cfg.cjk_min_conf, cfg.ascii_min_conf, cfg.bilingual_cjk_only)
        completed = []
        stack.callback(record_completed, folder, completed, base/"undo_history.json")
        reserved = set()

        def prepare(name):
            try:
                img = load_and_crop_subtitle(folder/name, cfg)
                key = cache.make_key(engine_id, sig, img) if cache else None
                hit = cache.get(key) if cache else None
                return None if hit else img, key, hit, ""
            except Exception as exc:
                return None, None, ("", 0.), str(exc)

        pool = stack.enter_context(ThreadPoolExecutor(max_workers=cfg.prefetch_workers))
        depth = max(cfg.batch_size*2, cfg.prefetch_workers)
        pending = {i:pool.submit(prepare,n) for i,n in enumerate(files[:depth])}
        start = time.perf_counter()
        stream = None
        for offset in range(0,len(files),cfg.batch_size):
            if cancelled():
                break
            batch = []
            for i in range(offset, min(offset+cfg.batch_size,len(files))):
                batch.append(pending.pop(i).result())
                if i+depth < len(files):
                    pending[i+depth] = pool.submit(prepare,files[i+depth])
            if cancelled():
                break
            if not dry_run and stream is None:
                if log.exists() and log.stat().st_size:
                    shutil.copyfile(log, base/"ocr_log.prev.csv")
                stream = stack.enter_context(open(log,"w",newline="",encoding="utf-8-sig"))
                append_ocr_log_row(stream, OCR_LOG_HEADER)
            images = [img for img, _, hit, _ in batch if hit is None]
            try:
                results = _recognize(engine, images, cfg) if images else []
                if len(results) != len(images):
                    raise ValueError("Incomplete batch")
            except Exception:
                results = []
                for image in images:
                    if cancelled():
                        break
                    try:
                        results.append(_recognize(engine, [image], cfg)[0])
                    except Exception:
                        results.append(None)
            predictions = iter(results)
            for _, key, hit, error in batch:
                if cancelled():
                    break
                idx = len(events)+1
                name = files[idx-1]
                prediction = hit if hit is not None else next(predictions)
                if prediction is None:
                    error = "OCR"
                raw, conf = prediction or ("", 0.)
                if cache and hit is None and not error:
                    cache.put(key, raw, float(conf))
                stem = clean_ocr_text(raw, cfg.typo_rules, cfg.max_len, converter)
                new, status = name, ("錯誤" if error else "略過")
                if stem:
                    low = conf < cfg.min_avg_conf or RE_DIGIT_MID.search(stem)
                    if low:
                        stem = sanitize_filename_stem(cfg.review_prefix+stem, cfg.max_len+len(cfg.review_prefix))
                    target = unique_target_path(folder, stem, Path(name).suffix, folder/name, reserved)
                    reserved.add(os.path.normcase(os.path.abspath(target)))
                    new = Path(target).name
                    status = "待檢查" if low else "未變更" if new==name else "OK"
                    if not dry_run and new != name:
                        try:
                            _move(folder/name, folder/new)
                            completed.append(RenameOp(name,new))
                        except OSError as exc:
                            new, status = name, "更名失敗 " + str(exc)
                if stream:
                    append_ocr_log_row(stream,[name,new,raw,f"{conf:.2f}",status])
                elapsed = max(time.perf_counter()-start,1e-9)
                event = dict(idx=idx,total=len(files),fname=name,new_fname=new,raw=raw,
                             conf=float(conf),status=status,cached=hit is not None and not bool(error),
                             elapsed_ms=elapsed*1000,throughput_ips=idx/elapsed,
                             eta_sec=(len(files)-idx)*elapsed/idx)
                events.append(event)
                if event_cb:
                    event_cb(event)
    return events


def worker_ocr_rename(base_dir):
    try:
        return run_ocr_pipeline(base_dir, event_cb=print)
    except PermissionError:
        print("請先關閉 ocr_log.csv 再執行。")

