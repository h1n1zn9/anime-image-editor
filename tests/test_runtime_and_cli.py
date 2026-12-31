import io
import json
import threading
import os
import sys
import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

from anime_editor import runtime, cli


class Runtime(unittest.TestCase):
    def test_search(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            for v in ("313","39"):
                path = base/"Programs"/"Python"/("Python"+v)/"python.exe"
                path.parent.mkdir(parents=True)
                path.touch()
            with patch.dict(os.environ,{"PATH":"","LOCALAPPDATA":root,"ANIME_EDITOR_PYTHON":""}):
                self.assertIn("Python313",runtime.find_python_executable(frozen=True))
                other = base/"_MEI2"
                other.mkdir()
                (other/"python.exe").touch()
                os.environ["PATH"] = os.pathsep.join([".",str(base/"_MEI"/"bin"),f' "{other}" '])
                self.assertEqual(runtime.build_clean_child_env(True,base/"_MEI")["PATH"],str(other))
                with patch.object(runtime,"probe_python",return_value=True):
                    self.assertEqual(runtime.find_python_executable(None,True,(),True,base/"_MEI"),str(other/"python.exe"))

    def test_dispatch(self):
        with patch.object(cli,"run_ocr_pipeline",return_value=[] ) as run, patch("builtins.print"):
            for args in (["--task=ocr"],["--task","ocr"],["ocr"]):
                self.assertTrue(cli.dispatch_cli_if_requested(args))
            self.assertEqual(run.call_count,3)

    def test_import(self):
        out = subprocess.check_output([sys.executable,"-c","import window; print('ok')","--task=ocr"])
        self.assertEqual(out.strip(),b"ok")

    def test_worker(self):
        client = runtime.WarmWorkerClient(".")
        self.addCleanup(client.shutdown)
        self.assertEqual(client.request("ping"),"pong")
        client.request("unload")
        client.cancel()
        self.assertEqual(client.request("ping"),"pong")


    def test_frozen_cli_base(self):
        exe = Path.cwd()/"dist"/"studio.exe"
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(exe)), \
             patch.object(sys, "argv", ["launcher.py"]), patch.object(cli.EditorConfig, "load"), \
             patch.object(cli, "find_duplicate_images") as dedup, patch("builtins.print"):
            cli.dispatch_cli_if_requested(["dedup"])
            dedup.assert_called_once_with(exe.parent/"pic")
            cli.dispatch_cli_if_requested(["dedup", "--base-dir", "."])
            dedup.assert_called_with(Path.cwd()/"pic")

    def test_idle_cancel_and_active_cancel(self):
        started = threading.Event()
        observed = []

        def commands():
            yield '{"cmd":"cancel"}'
            yield '{"cmd":"dedup"}'
            started.wait(2)
            yield '{"cmd":"cancel"}'
            yield '{"cmd":"dedup"}'
            yield '{"cmd":"shutdown"}'

        def dedup(folder, cancel_event):
            observed.append(cancel_event.is_set())
            if len(observed) == 1:
                started.set()
                observed.append(cancel_event.wait(2))

        with patch.object(sys, "stdin", commands()), patch.object(sys, "stdout", io.StringIO()), \
             patch("anime_editor.file_ops.find_duplicate_images", side_effect=dedup):
            runtime.run_warm_worker_loop()
        self.assertEqual(observed, [False, True, False])

    def test_cancel_failure_leaves_reader_to_request_thread(self):
        client = runtime.WarmWorkerClient(".")
        proc = client.proc = Mock()
        proc.poll.return_value = None
        owner = threading.get_ident()
        closed = []
        proc.stdout.close.side_effect = lambda: closed.append(threading.get_ident())
        writes = []

        def write(line):
            writes.append((json.loads(line)["cmd"], client._stdin_lock.locked()))
            if len(writes) == 2:
                raise BrokenPipeError()

        def responses():
            thread = threading.Thread(target=client.cancel, daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(closed, [])
            return iter(())

        proc.stdin.write.side_effect = write
        proc.stdout = Mock(close=proc.stdout.close)
        proc.stdout.__iter__ = Mock(side_effect=responses)
        with patch.object(runtime, "terminate_process_tree") as terminate:
            terminate.side_effect = lambda p: setattr(p.poll, "return_value", 1)
            with self.assertRaisesRegex(RuntimeError, "Worker stopped"):
                client.request("dedup")
            terminate.assert_called_once_with(proc)
        self.assertEqual(writes, [("dedup", True), ("cancel", True)])
        self.assertEqual(closed, [owner])
        proc.stdin.close.assert_called_once()
        self.assertIsNone(client.proc)

    def test_worker_stderr_and_shutdown_timeout(self):
        client = runtime.WarmWorkerClient(".", sys.executable)
        with patch.object(subprocess, "Popen") as spawn, patch.object(runtime, "terminate_process_tree") as stop:
            client._start()
            self.assertEqual(spawn.call_args.kwargs["stderr"], subprocess.DEVNULL)
            proc = spawn.return_value
            proc.poll.return_value = None
            proc.wait.side_effect = subprocess.TimeoutExpired("worker", .1)
            client.shutdown(timeout=.1)
            self.assertEqual(json.loads(proc.stdin.write.call_args.args[0])["cmd"], "shutdown")
            proc.stdin.flush.assert_called_once()
            proc.wait.assert_called_once_with(timeout=.1)
            stop.assert_called_once_with(proc)
            proc.stdout.close.assert_called_once()
            proc.stdin.close.assert_called_once()
            self.assertIsNone(client.proc)
