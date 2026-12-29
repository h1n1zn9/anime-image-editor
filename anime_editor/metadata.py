import struct
import zlib
from pathlib import Path

from .file_ops import atomic_write, list_pic_files
from .config import COMMENT_EXTS

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def write_windows_comment(full_path, comment):
    import pythoncom
    pythoncom.CoInitialize()
    try:
        _write_jpeg(full_path, comment)
    finally:
        pythoncom.CoUninitialize()


def _write_jpeg(full_path, comment):
    from win32com.propsys import propsys
    ps = None
    try:
        key = propsys.PSGetPropertyKeyFromName("System.Comment")
        ps = propsys.SHGetPropertyStoreFromParsingName(str(full_path), None, 2)
        ps.SetValue(key, propsys.PROPVARIANTType(comment))
        ps.Commit()
    finally:
        ps = None


def _chunks(path):
    data = Path(path).read_bytes()
    if not data.startswith(SIGNATURE):
        raise ValueError("Invalid PNG")
    i = 8
    while i + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, i)
        chunk = data[i:i+12+size]
        if len(chunk) != size+12 or zlib.crc32(chunk[4:-4]) != int.from_bytes(chunk[-4:], "big"):
            raise ValueError("Bad PNG chunk")
        yield kind, chunk[8:-4], chunk
        i += size+12
        if kind == b"IEND" and i == len(data):
            return
    raise ValueError("Missing IEND")


def write_png_itxt_comment(path, comment, keyword="Comment"):
    key = keyword.encode("latin1")
    if not 1 <= len(key) <= 79 or b"\0" in key or "\0" in comment:
        raise ValueError("Invalid PNG text")
    out = bytearray(SIGNATURE)
    for kind, payload, chunk in _chunks(path):
        if kind in (b"iTXt", b"tEXt") and payload.startswith(key+b"\0"):
            continue
        if kind == b"IEND":
            block = b"iTXt"+key+b"\0"*5+comment.encode()
            out.extend(struct.pack(">I", len(block)-4)+block+struct.pack(">I", zlib.crc32(block)))
        out.extend(chunk)
    atomic_write(path, out)


def read_png_itxt_comment(path, keyword="Comment"):
    for kind, payload, _ in _chunks(path):
        key, _, data = payload.partition(b"\0") if kind in (b"iTXt", b"tEXt") else (None,None,None)
        if key != keyword.encode("latin1"):
            continue
        if kind == b"tEXt":
            return data.decode("latin1")
        text = data[2:].split(b"\0", 2)[2]
        return (zlib.decompress(text) if data[0] else text).decode()


def worker_write_comment(base_dir, pic_dir=None, cancel_event=None, progress_cb=None):
    folder = Path(pic_dir or Path(base_dir)/"pic")
    names = list_pic_files(folder)
    counts = dict(success=0, skipped=0, failed=0)
    com = None
    if any(n.lower().endswith((".jpg",".jpeg")) for n in names):
        try:
            import pythoncom
            pythoncom.CoInitialize()
            com = pythoncom
        except Exception as exc:
            com_error = str(exc)
    try:
        for i, name in enumerate(names, 1):
            if cancel_event and cancel_event.is_set():
                counts["skipped"] += len(names)-i+1
                break
            path = folder/name
            status, error = "skipped", ""
            if path.suffix.lower() in COMMENT_EXTS:
                try:
                    writer = write_png_itxt_comment if path.suffix.lower()==".png" else _write_jpeg
                    if writer is _write_jpeg and not com:
                        raise RuntimeError(com_error)
                    writer(str(path), path.stem)
                    status = "success"
                except Exception as exc:
                    status, error = "failed", str(exc)
            counts[status] += 1
            if progress_cb:
                progress_cb(dict(idx=i,total=len(names),fname=name,status=status,error=error))
            else:
                label = {"success":"✅ 已寫入註解","failed":"❌ 失敗","skipped":"略過"}[status]
                print(f"[{i}/{len(names)}] {label}: {name} {error}")
        return counts
    finally:
        if com:
            com.CoUninitialize()
