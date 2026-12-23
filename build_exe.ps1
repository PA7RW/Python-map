# Maakt dist\PA7RWAssist.exe van PA7RW_assistent_<versie>.py, bijvoorbeeld: .\build_exe.ps1 3.09
param([Parameter(Mandatory)][string]$Version, [string]$Python = ".venv\Scripts\python.exe")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$source = "PA7RW_assistent_$Version.py"
if (-not (Select-String -Path $source -SimpleMatch "APP_VERSION = `"$Version`"" -Quiet)) {
    throw "APP_VERSION in $source is niet $Version"
}
& $Python -m PyInstaller --noconfirm --clean --onefile --windowed --name PA7RWAssist --icon pa7rwassist.ico --add-data "pa7rwassist.ico;." --log-level WARN $source
if ($LASTEXITCODE -ne 0) { throw "PyInstaller is mislukt" }
$test = Start-Process "dist\PA7RWAssist.exe" -ArgumentList "--self-test" -Wait -PassThru
if ($test.ExitCode -ne 0) { throw "PA7RWAssist.exe start niet (code $($test.ExitCode))" }
Write-Host "Klaar: dist\PA7RWAssist.exe"
