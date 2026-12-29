import codecs
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from anime_editor import ocr_engine as ocr


class OcrLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.pic = self.base/"pic"
        self.pic.mkdir()
        (self.pic/"1.png").touch()
        self.log = self.base/"ocr_log.csv"
        self.log.write_bytes(b"old log")

    def rows(self):
        with self.log.open(encoding="utf-8-sig",newline="") as f:
            return list(csv.reader(f))

    def test_interrupt_after_rename(self):
        (self.pic/"2.png").touch()
        engine = Mock()
        engine.recognize_batch.return_value = [("字幕",.98),("後",.8)]
        with patch.object(ocr,"load_and_crop_subtitle",return_value=b"roi"), \
             patch.object(ocr.os,"fsync",wraps=ocr.os.fsync) as sync:
            with self.assertRaises(KeyboardInterrupt):
                ocr.run_ocr_pipeline(self.base,engine=engine,event_cb=Mock(side_effect=KeyboardInterrupt))
            self.assertGreaterEqual(sync.call_count,2)
        self.assertTrue(self.log.read_bytes().startswith(codecs.BOM_UTF8))
        self.assertEqual((self.base/"ocr_log.prev.csv").read_bytes(),b"old log")
        self.assertEqual(self.rows(),[ocr.OCR_LOG_HEADER,["1.png","字幕.png","字幕","0.98","OK"]])
        self.assertTrue((self.pic/"字幕.png").exists())
        self.assertTrue((self.pic/"2.png").exists())
        from anime_editor.file_ops import undo_last_rename
        self.assertEqual(undo_last_rename(self.base).restored,1)

    def test_formula_prefixes(self):
        for raw in ("=1","+1","-1","@1","\t1","\r1"):
            self.assertEqual(ocr.sanitize_csv_cell(raw),"'"+raw)
        ocr.write_ocr_log(self.log,[["a","b","=1+1"]])
        self.assertEqual(self.rows()[1][2],"'=1+1")

    def test_locked_log(self):
        with patch.object(ocr,"open",side_effect=PermissionError) as op, patch.object(ocr,"create_ocr_engine") as create:
            with self.assertRaises(PermissionError):
                ocr.run_ocr_pipeline(self.base)
            op.assert_called_once_with(self.log,"r+b")
            create.assert_not_called()
        self.assertEqual(self.log.read_bytes(),b"old log")

