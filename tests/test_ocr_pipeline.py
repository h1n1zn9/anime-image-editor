import tempfile
import unittest
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import Mock, patch

from anime_editor import ocr_engine as ocr
from anime_editor.config import EditorConfig
try:
    from PIL import Image
except ImportError:
    Image = None


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base/"pic").mkdir()
        self.path = self.base/"pic"/"測試.png"
        self.path.touch()

    @unittest.skipUnless(Image,"Pillow")
    def test_scale(self):
        for h,target in [(100,200),(150,260),(180,180),(420,420),(756,360)]:
            Image.new("RGB",(100,h)).save(self.path)
            self.assertEqual(len(ocr.load_and_crop_subtitle(self.path,EditorConfig(subtitle_ratio=1))),target)
        cfg = EditorConfig(subtitle_ratio=1,adaptive_scale=False,contrast_boost=True)
        self.assertEqual(len(ocr.load_and_crop_subtitle(self.path,cfg)),1512)

    def test_failure(self):
        log = self.base/"ocr_log.csv"
        log.write_bytes(b"old")
        with patch.object(ocr,"create_ocr_engine",side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                ocr.run_ocr_pipeline(self.base)
        self.assertEqual(log.read_bytes(),b"old")

    @patch.object(ocr,"load_and_crop_subtitle",return_value=b"roi")
    def test_preview_cache(self,load):
        engine = Mock(engine_id="fake")
        engine.recognize_batch.return_value = [("她",.99)]
        preview = ocr.run_ocr_pipeline(self.base,engine=engine,dry_run=True)
        self.assertEqual(preview[0]["new_fname"],"他.png")
        self.assertTrue(self.path.exists())
        self.assertTrue((self.base/"ocr_cache.sqlite").exists())
        self.assertFalse((self.base/"ocr_log.csv").exists())
        cfg = EditorConfig(typo_rules={"她":"妳"},batch_size=3)
        self.assertTrue(ocr.run_ocr_pipeline(self.base,cfg,engine=engine)[0]["cached"])
        self.assertTrue((self.base/"pic"/"妳.png").exists())
        self.assertTrue(ocr.run_ocr_pipeline(self.base,engine=engine)[0]["cached"])
        self.assertEqual(engine.recognize_batch.call_count,1)

    @patch.object(ocr,"load_and_crop_subtitle",return_value=b"roi")
    def test_cancel(self,load):
        from threading import Event
        from anime_editor.file_ops import undo_last_rename
        cancel = Event()
        (self.path.parent/"2.png").touch()
        engine = Mock(engine_id="fake")
        engine.recognize_batch.return_value = [("字幕",.99),("字幕",.99)]
        events = ocr.run_ocr_pipeline(self.base,engine=engine,cancel_event=cancel,
                                      event_cb=lambda event: cancel.set())
        self.assertEqual(len(events),1)
        self.assertEqual(undo_last_rename(self.base).restored,1)
        self.assertTrue((self.path.parent/"2.png").exists())

    def test_fallback(self):
        engine = object.__new__(ocr.EasyOCREngine)
        engine.params = {}
        engine.torch = Mock()
        engine.torch.inference_mode.return_value = nullcontext()
        engine.reader = Mock()
        engine.reader.readtext_batched.side_effect = RuntimeError
        engine.reader.readtext.return_value = []
        self.assertEqual(engine.recognize_batch([Mock(shape=(1,)),Mock(shape=(1,))]),[[],[]])
        self.assertEqual(engine.reader.readtext.call_count,2)

