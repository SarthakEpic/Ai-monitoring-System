param(
    [ValidateSet("Debug", "Release")]
    [string]$Configuration = "Debug",
    [switch]$NoLaunch,
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = Join-Path $repositoryRoot "build"
$runtimeRoot = Join-Path $buildRoot $Configuration
$executable = Join-Path $runtimeRoot "PredictiveAutoHeal.exe"

Push-Location $repositoryRoot
try {
    if (-not (Test-Path (Join-Path $buildRoot "CMakeCache.txt"))) {
        cmake -S . -B build
        if ($LASTEXITCODE -ne 0) { throw "CMake configuration failed." }
    }
    if (-not $SkipBuild) {
        cmake --build build --config $Configuration -- /m:1
        if ($LASTEXITCODE -ne 0) { throw "Native build failed." }
    }
    if (-not (Test-Path $executable)) { throw "Application executable was not produced: $executable" }

    foreach ($name in @("ai_model.joblib", "ai_model_meta.json", "model_report.json", "model_report.txt")) {
        $source = Join-Path $buildRoot $name
        if (Test-Path $source) { Copy-Item -LiteralPath $source -Destination (Join-Path $runtimeRoot $name) -Force }
    }

    if (Test-Path (Join-Path $runtimeRoot "ai_model.joblib")) {
        Write-Host "Local research model staged. It can display predictions but cannot authorize actions."
    } else {
        Write-Host "No local model is available. Monitoring will run and show a clear fallback status."
        Write-Host "Collect telemetry, then run the training command in README.md to create a local research model."
    }
    if ($NoLaunch) { return }
    & $executable
}
finally { Pop-Location }