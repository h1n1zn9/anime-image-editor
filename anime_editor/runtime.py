import json
from collections import deque
from contextlib import redirect_stdout, suppress
from pathlib import Path
from .config import EditorConfig


import os
import re
import shutil
import subprocess
import sys
import threading
import queue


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


def _paths(frozen=None, resource=None):
    root = getattr(sys, "_MEIPASS", None) or (resource if frozen else None)
    root = os.path.normcase(os.path.abspath(root)) if root else None
    for value in os.environ.get("PATH","").split(os.pathsep):
        value = value.strip().strip('"')
        if "windowsapps" in value.lower() or not os.path.isabs(value):
            continue
        norm = os.path.normcase(os.path.abspath(value))
        if root and (norm == root or norm.startswith(root+os.sep)):
            continue
        yield value


def build_clean_child_env(frozen=None, resource=None):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    env["PATH"] = os.pathsep.join(_paths(frozen,resource))
    if frozen or getattr(sys,"frozen",False) or hasattr(sys,"_MEIPASS"):
        for k in ("TCL_LIBRARY","TK_LIBRARY","PYTHONPATH","PYTHONHOME"):
            env.pop(k,None)
    return env


def probe_python(path, required_modules=()):
    code = ("import sys,importlib.util as u;sys.exit(0 if sys.version_info>=(3,10) "
            "and all(u.find_spec(x) for x in sys.argv[1:]) else 1)")
    try:
        return subprocess.run([path,"-c",code,*required_modules],timeout=6,capture_output=True,
                              env=build_clean_child_env()).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def find_python_executable(override=None, verify_candidate=False, required_modules=(),
                           frozen=None, resource=None):
    paths = list(_paths(frozen,resource))

    def candidates():
        yield override
        yield os.getenv("ANIME_EDITOR_PYTHON")
        if not (getattr(sys,"frozen",False) if frozen is None else frozen):
            yield sys.executable
        for folder in paths:
            yield os.path.join(folder,"python.exe")
        local = os.getenv("LOCALAPPDATA")
        if local:
            root = Path(local)/"Programs"/"Python"
            versions = []
            for folder in root.glob("Python*"):
                match = re.match(r"Python(\d)\.?(\d+)",folder.name,re.I)
                if match:
                    versions.append((tuple(map(int,match.groups())),folder))
            for _, folder in sorted(versions,reverse=True):
                yield str(folder/"python.exe")
        launcher = shutil.which("py",path=os.pathsep.join(paths))
        if launcher and Path(launcher).parent in map(Path,paths):
            try:
                yield subprocess.check_output([launcher,"-3","-c","import sys;print(sys.executable)"],
                                              env=build_clean_child_env(),timeout=6,encoding="utf8").strip()
            except (OSError,subprocess.SubprocessError):
                pass

    for path in candidates():
        if path:
            path = str(path).strip().strip('"')
            if os.path.isabs(path) and os.path.isfile(path) and (
                not verify_candidate or probe_python(path,required_modules)
            ):
                return path


def run_warm_worker_loop():
    from .ocr_engine import create_ocr_engine, run_ocr_pipeline
    from .metadata import worker_write_comment
    output = sys.stdout
    engine = signature = None

    def emit(**data):
        print(json.dumps(data,ensure_ascii=False),file=output,flush=True)

    def progress(event):
        emit(type="progress", **event)

    def unload():
        nonlocal engine, signature
        if engine:
            engine.release()
        engine = signature = None

    requests = queue.Queue()
    # Include queued work so a cancel arriving before dequeue is not lost.
    pending = deque()
    pending_lock = threading.Lock()

    def commands():
        # Blocking CRT stdin reads can stall DLL loads on Windows. Read only
        # available bytes and frame lines ourselves (including partial UTF-8).
        if os.name != "nt" or not hasattr(sys.stdin, "buffer") or sys.stdin.isatty():
            yield from sys.stdin
            return
        import ctypes
        import msvcrt
        import time
        fd = sys.stdin.fileno()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
        kernel = ctypes.windll.kernel32
        if kernel.GetFileType(handle) != 3:
            yield from sys.stdin
            return
        count = ctypes.c_ulong()
        pending = bytearray()
        while kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(count), None):
            if not count.value:
                time.sleep(.015)
                continue
            pending.extend(os.read(fd, min(count.value, 65536)))
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                yield line.decode("utf8")

    def receive():
        for line in commands():
            try:
                message = json.loads(line)
            except ValueError:
                message = {}
            if isinstance(message,dict) and message.get("cmd") == "cancel":
                with pending_lock:
                    if pending:
                        pending[0].set()
            else:
                token = threading.Event()
                with pending_lock:
                    pending.append(token)
                requests.put((line, token))
                if isinstance(message,dict) and message.get("cmd")=="shutdown":
                    break
        requests.put(None)

    with redirect_stdout(sys.stderr):
        threading.Thread(target=receive,daemon=True).start()
        try:
            for line, cancelled in iter(requests.get, None):
                try:
                    request = json.loads(line)
                    cmd = request["cmd"]
                    base = Path(request.get("base_dir","."))
                    pic = request.get("pic_dir")
                    result = None
                    if cmd == "dedup":
                        from .file_ops import find_duplicate_images
                        result = find_duplicate_images(pic or base/"pic",cancel_event=cancelled)
                    elif cmd == "run_comment":
                        result = worker_write_comment(base,pic,cancel_event=cancelled,progress_cb=progress)
                    elif cmd == "run_ocr":
                        cfg = EditorConfig(**request["config"]) if "config" in request else EditorConfig.load(base/"config.json")
                        if signature != (cfg.engine, cfg.batch_size):
                            unload()

                        def get_engine(cfg):
                            nonlocal engine, signature
                            if engine is None:
                                engine = create_ocr_engine(cfg)
                                signature = (cfg.engine, cfg.batch_size)
                            return engine

                        result = len(run_ocr_pipeline(base,cfg,pic,request.get("dry_run",False),
                                                      cancel_event=cancelled,engine_factory=get_engine,event_cb=progress))
                    elif cmd in ("shutdown","unload"):
                        unload()
                    elif cmd == "ping":
                        result = "pong"
                    else:
                        raise ValueError(cmd)
                except Exception as exc:
                    unload()
                    response = dict(type="error", error=str(exc))
                else:
                    response = dict(type="done", result=result)
                finally:
                    with pending_lock:
                        pending.popleft()
                emit(**response)
                if response["type"] == "done" and cmd == "shutdown":
                    break
        finally:
            unload()


class WarmWorkerClient:
    def __init__(self, base_dir, python_executable=None, required_modules=()):
        self.base = str(Path(base_dir).resolve())
        self.required_modules = required_modules
        self.python = python_executable
        self.proc = None
        self.lock = threading.Lock()
        self._stdin_lock = threading.Lock()
        self._active = None

    def _start(self):
        if self.proc and self.proc.poll() is None:
            return
        self._stop()
        script = Path(getattr(sys,"_MEIPASS",Path(__file__).resolve().parent.parent))/"window.py"
        python = self.python
        if not python:
            python = (find_python_executable(EditorConfig.load(Path(self.base)/"config.json").python_override,
                                             True, self.required_modules)
                      if getattr(sys, "frozen", False) else sys.executable)
        if not python:
            raise RuntimeError("Python >=3.10 required")
        self.proc = subprocess.Popen([python,str(script),"warm-worker"],env=build_clean_child_env(),
                                     stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                     text=True,encoding="utf8",
                                     creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

    def _send(self, proc, **message):
        # Caller holds _stdin_lock across both write and flush.
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def request(self, cmd, event_cb=None, **kwargs):
        if cmd == "shutdown":
            return self.shutdown()
        with self.lock:
            self._start()
            proc = self.proc
            completed = False
            try:
                if isinstance(kwargs.get('config'), EditorConfig):
                    kwargs['config'] = vars(kwargs['config'])
                with self._stdin_lock:
                    self._send(proc, cmd=cmd, base_dir=self.base, **kwargs)
                    self._active = proc
                for line in proc.stdout:
                    event = json.loads(line)
                    if event["type"]=="done":
                        completed = True
                        return event["result"]
                    if event["type"]=="error":
                        raise RuntimeError(event["error"])
                    if event_cb:
                        event_cb(event)
                raise RuntimeError("Worker stopped")
            finally:
                with self._stdin_lock:
                    self._active = None
                if not completed:
                    self._stop()

    def cancel(self):
        with self._stdin_lock:
            proc = self._active
            if proc is None or proc.poll() is not None:
                return
            try:
                self._send(proc, cmd="cancel")
            except (OSError, ValueError):
                # Only the request thread may close its reader.
                terminate_process_tree(proc)

    def _stop(self):
        proc, self.proc = self.proc, None
        if proc:
            try:
                if proc.poll() is None:
                    terminate_process_tree(proc)
            finally:
                with self._stdin_lock, suppress(OSError):
                    proc.stdin.close()
                proc.stdout.close()

    def shutdown(self, timeout=3.0):
        if not self.lock.acquire(timeout=timeout):
            proc = self.proc
            if proc:
                terminate_process_tree(proc)
            return
        try:
            proc = self.proc
            if proc and proc.poll() is None:
                with self._stdin_lock:
                    self._send(proc, cmd="shutdown")
                proc.wait(timeout=timeout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        finally:
            try:
                self._stop()
            finally:
                self.lock.release()

