param(
    [string]$EnvironmentName = "freeapi",
    [switch]$Pull
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    if ($Pull) {
        $dirty = git status --porcelain
        if ($dirty) {
            throw "The worktree has local changes. Commit or stash them before -Pull."
        }
        git pull --ff-only
    }
    conda run -n $EnvironmentName python -m pip install -e ".[dev,compat]"
    conda run -n $EnvironmentName python -m compileall -q freeapi tests
    conda run -n $EnvironmentName python -m pytest -q
    Write-Host "Upgrade checks passed. Restart freeapi serve to apply migrations."
}
finally {
    Pop-Location
}
