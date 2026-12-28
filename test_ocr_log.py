import codecs
import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import window


class OcrLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.pic = self.base / "pic"
        self.pic.mkdir()
        (self.pic / "1.png").touch()
        self.log = self.base / "ocr_log.csv"
        modules = patch.dict(sys.modules, easyocr=Mock(), torch=Mock())
        modules.start()
        self.addCleanup(modules.stop)
        output = patch("builtins.print")
        self.output = output.start()
        self.addCleanup(output.stop)

    def rows(self):
        with self.log.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f))

    def test_interrupt_after_rename(self):
        (self.pic / "2.png").touch()
        self.log.write_bytes(b"old log")
        header = ["原檔名", "新檔名", "OCR原始文字", "平均信心", "狀態"]
        expected = [header, ["1.png", "字幕.png", "字幕", "0.95", "OK"]]

        def recognize(reader, path):
            if Path(path).name == "1.png":
                self.assertTrue(self.log.read_bytes().startswith(codecs.BOM_UTF8))
                self.assertEqual(self.rows(), [header])
                return "字幕", 0.95
            self.assertTrue((self.pic / "字幕.png").exists())
            self.assertEqual(self.rows(), expected)
            raise KeyboardInterrupt

        with patch.object(window, "ocr_image", side_effect=recognize):
            with self.assertRaises(KeyboardInterrupt):
                window.worker_ocr_rename(str(self.base))
        self.assertEqual(self.rows(), expected)

    def test_formula_prefixes(self):
        for prefix in ("=", "+", "-", "@", "\t", "\r"):
            with self.subTest(prefix=prefix):
                raw = prefix + "1+1"
                self.assertEqual(window.sanitize_csv_cell(raw), "'" + raw)
        with patch.object(window, "ocr_image", return_value=("=1+1", 0.95)):
            window.worker_ocr_rename(str(self.base))
        self.assertEqual(self.rows()[1][2], "'=1+1")

    def test_locked_log(self):
        with patch("window.open", side_effect=PermissionError), \
                patch.object(window.os, "rename") as rename, \
                patch.object(window, "ocr_image", return_value=("字幕", 0.95)) as ocr:
            window.worker_ocr_rename(str(self.base))
        rename.assert_not_called()
        ocr.assert_not_called()
        self.assertIn("請先關閉", self.output.call_args.args[0])
