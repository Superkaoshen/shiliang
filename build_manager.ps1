param([string]$Python = "python")
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath "$PSScriptRoot"
$venvPython = Join-Path "$PSScriptRoot" ".manager-venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath "$venvPython")) {
    & "$Python" -m venv ".manager-venv"
    if ($LASTEXITCODE -ne 0) { throw "Cannot create the local Python environment." }
}
& "$venvPython" -m pip install -r "requirements-manager.txt"
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
if (-not (Test-Path -LiteralPath "manager_bin/cloudflared.exe")) {
    throw "Missing manager_bin/cloudflared.exe. See DESKTOP_GUIDE.md."
}
& "$venvPython" -m unittest discover -s "tests" -v
if ($LASTEXITCODE -ne 0) { throw "Tests failed." }
& "$venvPython" -m PyInstaller --noconfirm --distpath "." --workpath "build/manager" "manager.spec"
if ($LASTEXITCODE -ne 0) { throw "Build failed." }
Write-Host "Build complete: Vectorizer管理中心.exe"
