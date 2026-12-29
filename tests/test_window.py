import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from PIL import Image
except ImportError:
    Image = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import window


class TestWindowHelpers(unittest.TestCase):
    def test_csv_formula_sanitization_and_write(self):
        self.assertEqual(window.sanitize_csv_cell("=CMD()"), "'=CMD()")
        self.assertEqual(window.sanitize_csv_cell("+1+2"), "'+1+2")
        self.assertEqual(window.sanitize_csv_cell("-10"), "'-10")
        self.assertEqual(window.sanitize_csv_cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(window.sanitize_csv_cell("\tfoo"), "'\tfoo")
        self.assertEqual(window.sanitize_csv_cell("\rbar"), "'\rbar")
        self.assertEqual(window.sanitize_csv_cell("normal_name"), "normal_name")

        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "ocr_log.csv")
            window.write_ocr_log(log_path, [["a.png", "=1+1.png", "+raw", "0.90", "OK"]])
            with open(log_path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[1][1], "'=1+1.png")
            self.assertEqual(rows[1][2], "'+raw")

    def test_unified_typo_rules(self):
        self.assertEqual(window.TYPO_RULES["她"], "他")
        self.assertEqual(window.TYPO_RULES["妳"], "你")
        self.assertEqual(window.TYPO_RULES["瀦"], "豬")
        self.assertEqual(window.TYPO_RULES["東酉"], "東西")
        self.assertEqual(window.clean_ocr_text("她跟妳說這東酉是瀦"), "他跟你說這東西是豬")

    def test_win64_lcmapstring_s2t_with_surrogate_pairs(self):
        win_s2t = window.make_win_s2t_converter()
        if win_s2t is None:
            self.skipTest("Windows-only API")
        self.assertEqual(win_s2t("简体😀测试𠀀"), "簡體😀測試𠀀")

    def test_filename_sanitization_edge_cases(self):
        self.assertEqual(window.sanitize_filename_stem("CON"), "")
        self.assertEqual(window.sanitize_filename_stem("aux"), "")
        self.assertEqual(window.sanitize_filename_stem("LPT1"), "")
        self.assertEqual(window.sanitize_filename_stem("   ...  "), "")
        self.assertEqual(window.sanitize_filename_stem("hello. . "), "hello")
        self.assertEqual(window.sanitize_filename_stem('a<b>c:d/e\\f|g?h*i'), "abcdefghi")
        self.assertEqual(window.sanitize_filename_stem("con..."), "")

    def test_unique_target_path_collisions_and_same_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "clip.png")
            p2 = os.path.join(tmp, "clip_2.png")
            Path(p1).write_bytes(b"1")
            Path(p2).write_bytes(b"2")

            self.assertEqual(window.unique_target_path(tmp, "clip", ".png"), os.path.join(tmp, "clip_3.png"))
            # Same file (case-insensitive on Windows) returns exact candidate without suffixing
            self.assertEqual(window.unique_target_path(tmp, "CLIP", ".png", old_path=p1), os.path.join(tmp, "CLIP.png"))

    @unittest.skipUnless(Image, "Pillow")
    def test_ocr_image_zero_height_guard(self):
        class FakeReader:
            def readtext(self, _arr):
                return [([[0, 10], [50, 10], [50, 10], [0, 10]], "字幕測試", 0.95)]

        with tempfile.TemporaryDirectory() as tmp:
            img_path = os.path.join(tmp, "sample.png")
            Image.new("RGB", (64, 64), (0, 0, 0)).save(img_path)
            text, conf = window.ocr_image(FakeReader(), img_path)
            self.assertEqual(text, "")
            self.assertEqual(conf, 0.0)

    def test_find_python_executable_rejects_relative_path_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_rel_dir = "rel_bin"
            orig_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                os.makedirs(fake_rel_dir)
                fake_py = os.path.join(tmp, fake_rel_dir, "python.exe")
                Path(fake_py).write_bytes(b"stub")
                abs_dir = os.path.join(tmp, "abs_bin")
                os.makedirs(abs_dir)
                abs_py = os.path.join(abs_dir, "python.exe")
                Path(abs_py).write_bytes(b"real")

                env_patch = {"PATH": os.pathsep.join([".", fake_rel_dir, abs_dir]), "LOCALAPPDATA": ""}
                with mock.patch.object(window, "RESOURCE_DIR", os.path.join(tmp, "_MEI")), \
                     mock.patch.object(window, "IS_FROZEN", True), \
                     mock.patch.dict(os.environ, env_patch, clear=False):
                    found = window.find_python_executable()
                self.assertEqual(found, abs_py)
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
