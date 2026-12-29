param([string]$OutputFolder = "dist")
$ErrorActionPreference = 'Stop'
if ($OutputFolder -notin @('dist','build\studio-check')) { throw 'Invalid build directory' }
Push-Location $PSScriptRoot
try {
    $env:PYTHONUTF8 = '1'
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot 'build\pyinstaller'
    $spec = Get-Item -LiteralPath '.\動畫圖編輯器.spec'
    python -m PyInstaller --noconfirm --distpath $OutputFolder --workpath build\studio-work $spec.FullName
    if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath (Join-Path $OutputFolder "動畫圖編輯器.exe"))) {
        throw 'Build failed'
    }
} finally {
    Pop-Location
}
