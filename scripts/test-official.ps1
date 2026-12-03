# Runs ONLY opt-in acceptance against an already running isolated backend.
# Does not start Docker/Java, download artifacts, or install dependencies.
# Missing settings are legitimate pytest skips, NOT real semantic success.
[CmdletBinding()]
param(
    [string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe')
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$configured = (-not [string]::IsNullOrWhiteSpace($env:OBLP_INTEGRATION_URL)) -and
    (-not [string]::IsNullOrWhiteSpace($env:OBLP_INTEGRATION_API_KEY)) -and
    ($env:OBLP_INTEGRATION_ALLOW_WRITES -ceq '1')
if ($configured) {
    Write-Host 'Running real official acceptance. The operator must ensure this is an isolated official Standalone + REST backend.'
    Write-Host 'Profile: default calculation settings, empty default group, SQL/H2 storage. Exact random test entities are cleaned in finally.'
} else {
    Write-Warning 'Real backend NOT configured: tests will SKIP. No official semantics have been verified.'
}
Push-Location $root
try {
    # Call only the explicitly selected, already installed interpreter.
    & $Python -m pytest tests/test_official_integration.py -v -rs --tb=short
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
if ($code -ne 0) { exit $code }
if (-not $configured) {
    Write-Warning 'Finished with skips only: real official backend acceptance remains NOT RUN.'
}
exit 0
