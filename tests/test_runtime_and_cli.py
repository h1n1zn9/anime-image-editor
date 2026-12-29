import os
import sys
import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch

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

