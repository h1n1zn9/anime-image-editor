import argparse
import sys
import time
from pathlib import Path

from .config import EditorConfig
from .file_ops import batch_rename_pic_files, export_filelist, find_duplicate_images, undo_last_rename
from .metadata import worker_write_comment
from .ocr_engine import run_ocr_pipeline
from .runtime import run_warm_worker_loop
from .text_utils import make_s2t_converter

TASKS = ("ocr","comment","s2t","fix-typos","export","undo","dedup","benchmark","warm-worker")


def dispatch_cli_if_requested(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return False
    parser = argparse.ArgumentParser(description="Anime Image Editor 2.0")
    parser.add_argument("command", nargs="?", choices=TASKS)
    parser.add_argument("--task", choices=TASKS)
    entry = sys.executable if getattr(sys, "frozen", False) else sys.argv[0]
    parser.add_argument("--base-dir", default=str(Path(entry).resolve().parent))
    parser.add_argument("--pic-dir")
    parser.add_argument("--engine",choices=("auto","easyocr","winocr","rapidocr"))
    parser.add_argument("--dry-run",action="store_true")
    parser.add_argument("--no-cache",action="store_true")
    parser.add_argument("--include-subdirs",action="store_true")
    a = parser.parse_args(args)
    task = a.command or a.task
    if not task or (a.command and a.task):
        parser.error("Specify one task")
    if a.dry_run and task not in ("ocr","benchmark","s2t","fix-typos","dedup"):
        parser.error("Dry run unavailable for this task")
    base = Path(a.base_dir).resolve()
    pic = Path(a.pic_dir).resolve() if a.pic_dir else base/"pic"
    cfg = EditorConfig.load(base/"config.json")
    if a.engine:
        cfg.engine = a.engine
    if a.no_cache:
        cfg.use_cache = False
    if task=="warm-worker":
        run_warm_worker_loop()
    elif task in ("ocr","benchmark"):
        start = time.perf_counter()
        try:
            events = run_ocr_pipeline(base,cfg,pic,a.dry_run or task=="benchmark",event_cb=print)
        except PermissionError as exc:
            parser.error(f"請先關閉被鎖定的檔案 {exc}")
        print(f"{len(events)} 張，{len(events)/max(time.perf_counter()-start,1e-9):.2f} 張/秒")
    elif task=="comment":
        print(worker_write_comment(base,pic))
    elif task=="undo":
        print(undo_last_rename(base,pic if a.pic_dir else None))
    elif task=="export":
        print(export_filelist(pic,base/"file_list.txt",a.include_subdirs))
    elif task=="dedup":
        print(find_duplicate_images(pic))
    else:
        def transform(text):
            for old,new in cfg.typo_rules.items():
                text = text.replace(old,new)
            return text
        if task=="s2t":
            transform = make_s2t_converter()[0]
            if transform is None:
                parser.error("S2T unavailable")
        print(batch_rename_pic_files(pic,transform,history_path=base/"undo_history.json",
                                     label=task,dry_run=a.dry_run))
    return True
