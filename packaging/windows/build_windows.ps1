# Native Windows 11 PowerShell build script for Manu Desktop Buddy (--onedir portable .zip)
# Usage: .\packaging\windows\build_windows.ps1
$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$DistDir = Join-Path $RepoRoot "dist"
$BuildDir = Join-Path $RepoRoot "build\win-pyi"
$PyiDist = Join-Path $BuildDir "dist"
$PyiWork = Join-Path $BuildDir "work"

python -m pip install --upgrade pip pillow pyinstaller
python -m PyInstaller --noconfirm --clean --distpath $PyiDist --workpath $PyiWork (Join-Path $PSScriptRoot "manu-buddy.spec")

$BundleDir = Join-Path $PyiDist "manu-buddy"
Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $BundleDir "LICENSE.txt") -Force

$Version = (python -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path(r'$RepoRoot\pyproject.toml').read_text())['project']['version'])").Trim()
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
$ZipPath = Join-Path $DistDir "manu-buddy-$Version-win64-portable.zip"
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
Compress-Archive -Path $BundleDir -DestinationPath $ZipPath
Write-Host "Built $ZipPath"
