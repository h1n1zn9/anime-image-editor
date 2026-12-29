import json
import os
import subprocess
import tempfile
from pathlib import Path

_SCRIPT = r"""
$ErrorActionPreference='Stop'
[Console]::InputEncoding=[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$ocr=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$lang=[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]
$file=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$decoder=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$bitmap=[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$stream=[Windows.Storage.Streams.IRandomAccessStreamWithContentType,Windows.Storage.Streams,ContentType=WindowsRuntime]
$result=[Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
$method=([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
})[0]
function Wait-Operation($op,$type) {
    $task=$method.MakeGenericMethod($type).Invoke($null,@($op))
    $task.GetAwaiter().GetResult()
}
foreach ($tag in 'zh-Hant-TW','zh-Hant','zh-Hans') {
    $engine=$ocr::TryCreateFromLanguage($lang::new($tag))
    if ($engine) {break}
}
if (!$engine) {$engine=$ocr::TryCreateFromUserProfileLanguages()}
if (!$engine) {exit 1}
[Console]::WriteLine('{"ready":true}')
while ($line=[Console]::ReadLine()) {
    $s=$b=$null
    try {
        $path=($line | ConvertFrom-Json).path
        $f=Wait-Operation ($file::GetFileFromPathAsync($path)) $file
        $s=Wait-Operation ($f.OpenReadAsync()) $stream
        $d=Wait-Operation ($decoder::CreateAsync($s)) $decoder
        $b=Wait-Operation ($d.GetSoftwareBitmapAsync()) $bitmap
        $r=Wait-Operation ($engine.RecognizeAsync($b)) $result
        $lines=@(foreach ($row in $r.Lines) {
            $minX=[double]::PositiveInfinity; $minY=[double]::PositiveInfinity
            $maxX=[double]::NegativeInfinity; $maxY=[double]::NegativeInfinity
            $parts=New-Object System.Collections.Generic.List[string]
            foreach ($word in $row.Words) {
                $rect=$word.BoundingRect
                if ($rect.X -lt $minX) {$minX=$rect.X}
                if ($rect.Y -lt $minY) {$minY=$rect.Y}
                if (($rect.X+$rect.Width) -gt $maxX) {$maxX=$rect.X+$rect.Width}
                if (($rect.Y+$rect.Height) -gt $maxY) {$maxY=$rect.Y+$rect.Height}
                $parts.Add($word.Text)
            }
            if ($parts.Count -gt 0) {
                @{words=@($parts);x=$minX;y=$minY;w=($maxX-$minX);h=($maxY-$minY)}
            }
        })
        $response=((ConvertTo-Json -Compress -Depth 6 -InputObject @{lines=$lines}))
    } catch {
        $response=((ConvertTo-Json -Compress -InputObject @{error=$_.Exception.Message}))
    } finally {
        if ($b) {$b.Dispose()}
        if ($s) {$s.Dispose()}
    }
    [Console]::WriteLine($response)
}
"""


class WinRTOCREngine:
    _available_cache = None
    engine_id = "winocr"

    def __init__(self, cfg=None):
        if os.name != "nt":
            raise RuntimeError("Windows only")
        self._seq = 0
        self.proc = subprocess.Popen(
            ["powershell","-NoProfile","-Sta","-Command",_SCRIPT],
            stderr=subprocess.DEVNULL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8",
            creationflags=subprocess.CREATE_NO_WINDOW)
        self.tmp = tempfile.TemporaryDirectory()
        if "ready" not in self.proc.stdout.readline():
            self.release()
            raise RuntimeError("WinRT OCR unavailable")

    @staticmethod
    def _join_line_words(words):
        out = []
        for token in words:
            t = str(token).strip()
            if not t:
                continue
            if out and out[-1].isascii() and t.isascii():
                out.append(" ")
            out.append(t)
        return "".join(out)

    @classmethod
    def is_available(cls):
        if cls._available_cache is None:
            try:
                cls().release()
                cls._available_cache = True
            except (OSError, RuntimeError):
                cls._available_cache = False
        return cls._available_cache

    def readtext(self, img):
        self._seq += 1
        path = Path(self.tmp.name)/f"roi_{self._seq}.bmp"
        try:
            try:
                import cv2
            except ImportError:
                from PIL import Image
                Image.fromarray(img).save(path, format="BMP")
            else:
                cv2.imencode(".bmp", img[:,:,::-1])[1].tofile(str(path))
            self.proc.stdin.write(json.dumps({"path":str(path.absolute())})+"\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("WinRT OCR unexpected EOF")
            result = json.loads(line)
            if "error" in result:
                raise RuntimeError(result["error"])
            boxes = []
            for row in result.get("lines") or []:
                text = self._join_line_words(row.get("words") or [])
                if not text:
                    continue
                x, y, w, h = (row[k] for k in "xywh")
                boxes.append(([(x,y),(x+w,y),(x+w,y+h),(x,y+h)], text, 1.))
            return boxes
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def release(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()
        self.tmp.cleanup()
