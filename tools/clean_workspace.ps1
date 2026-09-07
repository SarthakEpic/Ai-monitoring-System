# Removes regenerable build artifacts and stray runtime data from the
# repository. Never touches tracked sources or anything under version control.
param([switch]$WhatIf)

$ErrorActionPreference = "SilentlyContinue"
$repositoryRoot = Split-Path -Parent $PSScriptRoot
Push-Location $repositoryRoot

$targets = @(
    "build",
    "build-legacy-*",
    "release",
    "portable",
    "PredictiveAutoHeal_portable.zip",
    "monitor.db",
    "log.txt",
    "runtime_events.jsonl",
    "runtime_features.json",
    "ai_prediction_service.json"
)

$freedBytes = 0
foreach ($target in $targets) {
    Get-Item $target -ErrorAction SilentlyContinue | ForEach-Object {
        $freedBytes += (Get-ChildItem $_.FullName -Recurse -File -ErrorAction SilentlyContinue |
            Measure-Object -Property Length -Sum).Sum
        if (-not $WhatIf) { Remove-Item $_.FullName -Recurse -Force }
        Write-Host ("Removed: " + $_.Name)
    }
}

Pop-Location
Write-Host ("Freed approximately {0:N0} MB." -f ($freedBytes / 1MB))
