param([switch]$NoLaunch)

$ErrorActionPreference = "Stop"
$packageRoot = $PSScriptRoot
$executable = Join-Path $packageRoot "PredictiveAutoHeal.exe"
if (-not (Test-Path $executable)) { throw "PredictiveAutoHeal.exe was not found beside this launcher." }

if (Test-Path (Join-Path $packageRoot "ai_model.joblib")) {
    Write-Host "This package contains a local research model. Its predictions cannot authorize actions."
} else {
    Write-Host "This package has no local model. Monitoring will use its visible fallback state."
}
if ($NoLaunch) { return }
& $executable