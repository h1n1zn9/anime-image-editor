import os
import hashlib
import json
import uuid
import tempfile
from datetime import datetime
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .config import SKIP_FILES, IMAGE_EXTS
from .text_utils import sanitize_filename_stem

def list_pic_files(pic_dir: str, exts: tuple[str, ...] | None = None, exclude_skip=True) -> list[str]:
    """透過 os.scandir 列出 pic 目錄下符合副檔名的檔案"""
    if not os.path.isdir(pic_dir):
        return []
    with os.scandir(pic_dir) as entries:
        return sorted(
            e.name for e in entries
            if (not exclude_skip or e.name.lower() not in SKIP_FILES) and e.is_file(follow_symlinks=False) and (exts is None or e.name.lower().endswith(exts))
        )


class ReservedTargets(set):
    """Store case-insensitive keys once per target for large batches."""
    def add(self, path):
        super().add(os.path.abspath(path).lower())


def unique_target_path(folder: str, stem: str, ext: str, old_path: str | None = None, reserved_targets=None) -> str:
    """產生不衝突的目標路徑；若僅大小寫差異（同一檔案）則直接回傳該路徑"""
    old_norm = os.path.normcase(os.path.abspath(old_path)) if old_path else None
    candidate = os.path.join(folder, f"{stem}{ext}")
    n = 2
    if not isinstance(reserved_targets, ReservedTargets):
        keys = ReservedTargets()
        for path in reserved_targets or ():
            keys.add(path if os.path.dirname(path) else os.path.join(folder, path))
        reserved_targets = keys

    while True:
        absolute = os.path.abspath(candidate)
        if absolute.lower() not in reserved_targets and (
            not os.path.lexists(candidate) or os.path.normcase(absolute) == old_norm
        ):
            return candidate
        candidate = os.path.join(folder, f"{stem}_{n}{ext}")
        n += 1



def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=Path(path).parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class RenameOp:
    old_name: str
    new_name: str


@dataclass
class RenameReport:
    ops: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    failed: list = field(default_factory=list)

    @property
    def renamed(self):
        return len(self.ops)


class UndoResult(RenameReport):
    @property
    def restored(self):
        return self.renamed


def _history(path):
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        if not isinstance(data, list):
            raise ValueError("Invalid history")
        return data
    except (ValueError, OSError):
        try:
            bak = path.with_suffix(".corrupt.bak")
            if path.exists():
                os.replace(path, bak)
        except OSError:
            pass
        return []


def _move(src, dst):
    if os.path.lexists(dst) and os.path.normcase(os.path.abspath(src)) != os.path.normcase(os.path.abspath(dst)):
        raise FileExistsError(str(dst))
    os.rename(src, dst)


def _transaction(folder, ops, history, records, report):
    rollback = []
    try:
        sources = {op.old_name.lower() for op in ops}
        targets = {op.new_name.lower() for op in ops}
        if len(sources) != len(ops) or len(targets) != len(ops):
            raise ValueError("Duplicate name")
        for op in ops:
            for name in (op.old_name, op.new_name):
                if not name or name in (".","..") or "/" in name or "\\" in name or Path(name).name != name:
                    raise ValueError(name)
            stem = Path(op.new_name).stem
            if not isinstance(report, UndoResult) and (sanitize_filename_stem(stem) != stem or
                    sanitize_filename_stem(op.new_name) != op.new_name):
                raise ValueError(op.new_name)
            if not (folder / op.old_name).is_file():
                raise FileNotFoundError(op.old_name)
            if op.new_name.lower() not in sources and os.path.lexists(folder / op.new_name):
                raise FileExistsError(op.new_name)
        moves = [(folder / o.old_name, folder / o.new_name) for o in ops]
        if sources & targets:
            staged = []
            for src, dst in moves:
                tmp = folder / (uuid.uuid4().hex + ".tmp")
                _move(src, tmp)
                rollback.append((tmp, src))
                staged.append((tmp, dst))
            moves = staged
        for src, dst in moves:
            _move(src, dst)
            rollback.append((dst, src))
        atomic_write(history, json.dumps(records[-20:], ensure_ascii=False).encode())
        report.ops.extend(ops)
    except BaseException as exc:
        for src, dst in reversed(rollback):
            try:
                _move(src, dst)
            except OSError as err:
                report.failed.append(f"{src} -> {dst}: {err}")
        if not isinstance(exc, Exception):
            raise
        report.failed.append(str(exc))
    return report


def apply_rename_plan(pic_dir, ops, history_path=None, label="", *, batch_id=None):
    folder = Path(pic_dir).resolve()
    path = Path(history_path or folder.parent / "undo_history.json")
    ops = [o for o in ops if o.old_name != o.new_name]
    if not ops:
        return RenameReport()
    records = _history(path)
    if not batch_id or not records or records[-1].get("id") != batch_id:
        records.append(dict(timestamp=datetime.now().isoformat(), label=label,
                            pic_dir=str(folder), ops=[], id=batch_id))
    records[-1]["ops"].extend(map(asdict, ops))
    return _transaction(folder, ops, path, records, RenameReport())


def undo_last_rename(base_dir, pic_dir=None):
    path = Path(base_dir) / "undo_history.json"
    records = _history(path)
    result = UndoResult()
    for i in reversed(range(len(records))):
        entry = records[i]
        folder = Path(entry["pic_dir"])
        if pic_dir and folder != Path(pic_dir).resolve():
            continue
        ops = [RenameOp(o["new_name"], o["old_name"]) for o in reversed(entry["ops"])]
        missing = [o.old_name for o in ops if not (folder / o.old_name).is_file()]
        if missing:
            result.skipped.extend(missing)
            return result
        records.pop(i)
        return _transaction(folder, ops, path, records, result)
    return result


def batch_rename_pic_files(pic_dir, transform_fn, exts=IMAGE_EXTS, history_path=None,
                           label="", dry_run=False, cancel_event=None, log_cb=None):
    reserved, ops, skipped = ReservedTargets(), [], []
    for name in list_pic_files(pic_dir, exts):
        if cancel_event and cancel_event.is_set():
            return RenameReport(skipped=["取消"])
        stem, ext = os.path.splitext(name)
        new = sanitize_filename_stem(transform_fn(stem))
        if not new or new == stem:
            skipped.append(name)
            continue
        target = unique_target_path(pic_dir, new, ext, os.path.join(pic_dir, name), reserved)
        reserved.add(target)
        ops.append(RenameOp(name, os.path.basename(target)))
        if log_cb:
            log_cb(f"{name} → {ops[-1].new_name}")
    if cancel_event and cancel_event.is_set():
        return RenameReport(skipped=["取消"])
    report = RenameReport(ops) if dry_run else apply_rename_plan(pic_dir, ops, history_path, label)
    report.skipped.extend(skipped)
    return report


def export_filelist(pic_dir, output_path, include_subdirs=False, exts=None, cancel_event=None):
    names = []
    for root, dirs, _ in os.walk(pic_dir):
        if cancel_event and cancel_event.is_set():
            return []
        dirs[:] = sorted(dirs) if include_subdirs else []
        for name in list_pic_files(root, exts):
            path = Path(root) / name
            if path.absolute() != Path(output_path).absolute():
                names.append(os.path.relpath(path, pic_dir))
    atomic_write(output_path, "".join(n + "\n" for n in names).encode())
    return names


def find_duplicate_images(pic_dir, max_distance=4, cancel_event=None):
    import numpy as np
    from PIL import Image
    if not 0 <= max_distance <= 64:
        raise ValueError("max_distance")
    exact, hashes, parent = {}, {}, {}
    # Within d bit flips at least one of d+1 disjoint bands matches.
    bands = max_distance + 1
    buckets = [{} for _ in range(bands)]

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for name in list_pic_files(pic_dir, IMAGE_EXTS):
        if cancel_event and cancel_event.is_set():
            break
        path = Path(pic_dir) / name
        try:
            digest = hashlib.sha256(path.read_bytes()).digest()
            if digest in exact:
                exact[digest].append(name)
                parent[name] = exact[digest][0]
                continue
            with Image.open(path) as im:
                a = np.asarray(im.convert("L").resize((9, 8)))
            h = int.from_bytes(np.packbits(a[:, 1:] > a[:, :-1]).tobytes(), "big")
        except OSError:
            continue
        exact[digest] = [name]
        parent[name] = name
        if h in hashes:
            parent[name] = hashes[h]
            continue
        candidates = set()
        for i, bucket in enumerate(buckets):
            lo, hi = i*64//bands, (i+1)*64//bands
            band = (h >> lo) & ((1 << (hi-lo))-1)
            matches = bucket.setdefault(band, [])
            candidates.update(matches)
            matches.append(h)
        for other in candidates:
            prior = hashes[other]
            if (h ^ other).bit_count() <= max_distance:
                parent[root(prior)] = root(name)
        hashes.setdefault(h, name)
    groups = {}
    for name in parent:
        groups.setdefault(root(name), []).append(name)
    return {"exact": [g for g in exact.values() if len(g)>1],
            "similar": [g for g in groups.values() if len(g)>1]}



def record_completed(folder, ops, path):
    if not ops:
        return
    try:
        records = _history(path)
        records.append(dict(timestamp=datetime.now().isoformat(), label="ocr",
                            pic_dir=str(folder.resolve()), ops=list(map(asdict, ops))))
        atomic_write(path, json.dumps(records[-20:], ensure_ascii=False).encode())
    except Exception:
        for op in reversed(ops):
            _move(folder/op.new_name, folder/op.old_name)
        raise
