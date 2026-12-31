import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from anime_editor.config import EditorConfig
from anime_editor.file_ops import (RenameOp, apply_rename_plan, undo_last_rename,
    batch_rename_pic_files, unique_target_path, export_filelist, find_duplicate_images)
from anime_editor.text_utils import clean_ocr_text, sanitize_filename_stem, merge_ocr_boxes

try:
    from PIL import Image
except ImportError:
    Image = None


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.pic = self.base/"圖"
        self.pic.mkdir()
        for name in ("a.png","b.png","a.txt","Desktop.INI"):
            (self.pic/name).write_bytes(name.encode())
        self.swap = [RenameOp("a.png","b.png"), RenameOp("b.png","a.png")]

    def test_config(self):
        path = self.base/"config.json"
        cfg = EditorConfig(engine="winocr",typo_rules={"貓":"狗"})
        cfg.save(path)
        self.assertEqual(EditorConfig.load(path),cfg)
        path.write_bytes(b"{")
        self.assertEqual(EditorConfig.load(path),EditorConfig())

    def test_text(self):
        for name in ("CON.1.png","AUX .bak","NUL.txt"):
            self.assertFalse(sanitize_filename_stem(name))
        self.assertEqual(clean_ocr_text("猫３ F",{"貓":"狗"},s2t_fn=lambda s:s.replace("猫","貓")), "狗了 FX")

    def test_bilingual(self):
        boxes = [([(0,0),(20,10)],"字幕",.8), ([(0,20),(20,30)],"Title",.9)]
        self.assertEqual(merge_ocr_boxes(boxes,bilingual_cjk_only=True),("字幕",.8))
        self.assertEqual(merge_ocr_boxes(boxes)[0],"字幕 Title")

    def test_export(self):
        (self.pic/"sub").mkdir()
        (self.pic/"sub"/"c.png").touch()
        out = self.base/"list.txt"
        top = ["a.png","a.txt","b.png"]
        self.assertEqual(export_filelist(self.pic,out),top)
        self.assertEqual(export_filelist(self.pic,out,True),top+[os.path.join("sub","c.png")])

    def test_image_only(self):
        preview = batch_rename_pic_files(self.pic,lambda s:"同",dry_run=True)
        self.assertEqual([o.new_name for o in preview.ops],["同.png","同_2.png"])
        self.assertEqual(batch_rename_pic_files(self.pic,lambda s:"同").ops,preview.ops)
        self.assertTrue((self.pic/"a.txt").exists())

    def test_case_insensitive_reservations(self):
        for reserved in ({"TITLE.PNG"}, {str(self.pic/"TITLE.PNG")}):
            target = unique_target_path(self.pic, "title", ".png", reserved_targets=reserved)
            self.assertEqual(Path(target).name, "title_2.png")
        transform = {"a": "Title", "b": "title"}.__getitem__
        with patch.object(os.path, "normcase", side_effect=os.fspath):
            preview = batch_rename_pic_files(self.pic, transform, dry_run=True)
            report = batch_rename_pic_files(self.pic, transform)
        self.assertEqual([op.new_name for op in preview.ops], ["Title.png", "title_2.png"])
        self.assertEqual(report.failed, [])
        self.assertEqual(report.ops, preview.ops)
        self.assertEqual(undo_last_rename(self.base).restored, 2)

    def test_swap(self):
        self.assertEqual(apply_rename_plan(self.pic,self.swap).renamed,2)
        self.assertEqual((self.pic/"a.png").read_bytes(),b"b.png")
        self.assertEqual(undo_last_rename(self.base).restored,2)
        for name in ("a.png","b.png"):
            self.assertEqual((self.pic/name).read_bytes(),name.encode())

    def test_chain_and_conflict(self):
        chain = [RenameOp("a.png","b.png"), RenameOp("b.png","c.png")]
        self.assertEqual(apply_rename_plan(self.pic,chain).renamed,2)
        (self.pic/"a.png").write_bytes(b"external")
        self.assertTrue(undo_last_rename(self.base).failed)
        self.assertEqual((self.pic/"a.png").read_bytes(),b"external")
        (self.pic/"a.png").unlink()
        self.assertEqual(undo_last_rename(self.base).restored,2)
        self.assertEqual((self.pic/"b.png").read_bytes(),b"b.png")

    def test_history_failure_rolls_back(self):
        with patch("anime_editor.file_ops.atomic_write",side_effect=PermissionError("locked")):
            self.assertTrue(apply_rename_plan(self.pic,self.swap).failed)
        self.assertEqual((self.pic/"a.png").read_bytes(),b"a.png")
        self.assertEqual((self.pic/"b.png").read_bytes(),b"b.png")

    @unittest.skipUnless(Image,"Pillow")
    def test_hashes(self):
        for n,v in enumerate([100,100,101]):
            Image.new("L",(50,50),v).save(self.pic/f"{n}.png")
        for count in (4, 9):
            im = Image.new("L",(9,8),0)
            for i in range(count):
                im.putpixel((1+2*(i%4),i//4),255)
            im.save(self.pic/f"{count}.png")
        result = find_duplicate_images(self.pic)
        self.assertEqual(result["exact"],[["0.png","1.png"]])
        self.assertEqual(result["similar"],[["0.png","1.png","2.png","4.png"]])

