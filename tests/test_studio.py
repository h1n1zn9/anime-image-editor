import csv
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from anime_editor import file_ops as files, runtime, metadata, ocr_engine as ocr
from anime_editor.config import EditorConfig
from anime_editor.winocr import WinRTOCREngine


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.pic = self.base/"pic"
        self.pic.mkdir()

    def test_source_and_undo(self):
        old = "  原名 .png"
        (self.pic/old).touch()
        for target in ("../escape.png", "NUL.png", "name .png"):
            self.assertTrue(files.apply_rename_plan(self.pic,[files.RenameOp(old,target)]).failed)
        self.assertEqual(files.apply_rename_plan(self.pic,[files.RenameOp(old,"合法.png")]).renamed,1)
        self.assertEqual(files.undo_last_rename(self.base).restored,1)
        self.assertTrue((self.pic/old).exists())

    def test_windowsapps(self):
        stub = str(self.base/"WINDOWSApps")
        with patch.dict(os.environ,PATH=os.pathsep.join([stub,str(self.pic)])):
            self.assertEqual(list(runtime._paths()),[str(self.pic)])

    def test_gui_helpers(self):
        from anime_editor import gui
        self.assertEqual(gui.category("錯誤"),"失敗")
        self.assertEqual(gui.category("未變更"),"略過")
        self.assertEqual(gui.preview_ops([dict(fname="a",new_fname="b"),dict(fname="b",new_fname="b")]),
                         [files.RenameOp("a","b")])
        fake = Mock()
        with patch.object(os,"startfile",create=True,side_effect=OSError("missing")):
            gui.Studio.open_path(fake,"file")
        self.assertEqual(fake.log.call_args.args[-1],"error")

    def test_individual_failure_and_one_history_write(self):
        for name in "abc":
            (self.pic/f"{name}.png").touch()
        engine = Mock(engine_id="dummy")
        engine.recognize_batch.side_effect = [RuntimeError(),[("文字過長",.4)],ValueError(),[("成功",1.)]]
        with patch.object(ocr,"load_and_crop_subtitle",return_value=b"roi"), \
             patch.object(files,"atomic_write",wraps=files.atomic_write) as save:
            events = ocr.run_ocr_pipeline(self.base,EditorConfig(max_len=2),engine=engine)
            save.assert_called_once()
        self.assertEqual([e["status"] for e in events],["待檢查","錯誤","OK"])
        self.assertEqual(events[0]["new_fname"],"待檢查_文字.png")
        with (self.base/"ocr_log.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual(list(csv.reader(f))[2][-1],"錯誤")
        self.assertEqual(files.undo_last_rename(self.base).restored,2)

    def test_com_once(self):
        for n in ("a.jpg","b.jpeg"):
            (self.pic/n).touch()
        com = Mock()
        with patch.dict(sys.modules,pythoncom=com), patch.object(metadata,"_write_jpeg"), patch("builtins.print") as log:
            self.assertEqual(metadata.worker_write_comment(self.base)["success"],2)
            self.assertIn("已寫入",log.call_args.args[0])
        com.CoInitialize.assert_called_once()
        com.CoUninitialize.assert_called_once()

    def test_winrt_cache(self):
        with patch.object(WinRTOCREngine,"_available_cache",None), \
             patch.object(WinRTOCREngine,"__init__",return_value=None) as init, \
             patch.object(WinRTOCREngine,"release"):
            self.assertTrue(WinRTOCREngine.is_available())
            self.assertTrue(WinRTOCREngine.is_available())
            init.assert_called_once()

    def test_warm_reuse(self):
        def run(base,cfg,*args,engine_factory,**kwargs):
            engine_factory(cfg)
            return []
        requests = [dict(cmd="run_ocr",config=dict(subtitle_ratio=r,batch_size=b)) for r,b in ((.3,8),(.4,8),(.4,4))]
        lines = "".join(json.dumps(x)+"\n" for x in requests)
        with patch.object(sys,"stdin",io.StringIO(lines)), patch.object(sys,"stdout",io.StringIO()), \
             patch.object(ocr,"run_ocr_pipeline",side_effect=run), patch.object(ocr,"create_ocr_engine") as create:
            runtime.run_warm_worker_loop()
            self.assertEqual(create.call_count,2)

    def test_worker_cold_import(self):
        import threading
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow")
        Image.new("RGB",(40,40)).save(self.pic/"小圖.png")
        client = runtime.WarmWorkerClient(self.base)
        self.addCleanup(client.shutdown)
        client.request("ping")
        watchdog = threading.Timer(20, runtime.terminate_process_tree, args=(client.proc,))
        watchdog.start()
        try:
            result = client.request("dedup")
            self.assertEqual(result, {"exact":[], "similar":[]})
            self.assertEqual(client.request("ping"),"pong")
        finally:
            watchdog.cancel()
