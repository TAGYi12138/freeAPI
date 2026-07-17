param(
    [string]$EnvironmentName = "freeapi",
    [switch]$SkipBrowser
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

if (-not (Get-Command conda -ErrorAction SilentlyContinue)) {
    throw "conda was not found. Install Miniconda/Anaconda and reopen PowerShell."
}

$environments = (conda env list --json | ConvertFrom-Json).envs
$exists = $environments | Where-Object { (Split-Path $_ -Leaf) -eq $EnvironmentName }
if (-not $exists) {
    conda create -n $EnvironmentName -y python=3.11 pip
}

conda run -n $EnvironmentName python -m pip install --upgrade pip
conda run -n $EnvironmentName python -m pip install -e "$Root[dev,compat]"
if (-not $SkipBrowser) {
    conda run -n $EnvironmentName python -m playwright install chromium
}

Write-Host "Installation complete."
Write-Host "Start with: powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1"
