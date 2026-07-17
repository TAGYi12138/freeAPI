param([string]$EnvironmentName = "freeapi")

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    conda run -n $EnvironmentName python -m compileall -q freeapi tests
    conda run -n $EnvironmentName python -m pytest -q
    if (Get-Command node -ErrorAction SilentlyContinue) {
        node --check freeapi\web\app.js
        npm run typecheck
    }
}
finally {
    Pop-Location
}
