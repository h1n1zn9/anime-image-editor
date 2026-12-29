import tempfile
import unittest
import weakref
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace

from anime_editor.metadata import (_chunks, write_png_itxt_comment, read_png_itxt_comment,
                                   write_windows_comment, worker_write_comment)
try:
    from PIL import Image
except ImportError:
    Image = None


class Metadata(unittest.TestCase):
    @unittest.skipUnless(Image,"Pillow")
    def test_idat(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"圖.png"
            Image.new("RGBA",(100,20),(23,40,80,90)).save(path)

            def snapshot():
                with Image.open(path) as im:
                    return im.tobytes(), [c for k,_,c in _chunks(path) if k==b"IDAT"]
            before = snapshot()
            for text in ("第一","第二😀"):
                write_png_itxt_comment(path,text)
                self.assertEqual(read_png_itxt_comment(path),text)
                self.assertEqual(snapshot(),before)
                self.assertEqual(sum(k==b"iTXt" for k,_,_ in _chunks(path)),1)
            self.assertEqual(worker_write_comment(root,root,progress_cb=Mock())["success"],1)
            self.assertEqual(read_png_itxt_comment(path),"圖")

    def test_release(self):
        for stage in ("SetValue","Commit"):
            refs = []
            # Use functions without a retained Python self frame, as in COM.
            class Store:
                pass
            def acquire(*args):
                ps = Store()
                ps.SetValue = Mock()
                ps.Commit = Mock()
                getattr(ps,stage).side_effect = OSError("locked")
                refs.append(weakref.ref(ps))
                return ps
            props = Mock()
            props.SHGetPropertyStoreFromParsingName = acquire
            com = Mock()
            com.CoUninitialize.side_effect = lambda: self.assertIsNone(refs[0]())
            with patch.dict("sys.modules",{"pythoncom":com,"win32com.propsys":SimpleNamespace(propsys=props)}):
                with self.assertRaises(OSError):
                    write_windows_comment("a.jpg","a")
            com.CoUninitialize.assert_called_once()

