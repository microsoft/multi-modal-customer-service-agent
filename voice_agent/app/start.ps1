Write-Host ""
Write-Host "Setting up the Python virtual environment for the backend..."

if (-not (Test-Path -Path "backend")) {
    Write-Error "backend folder not found."
    exit 1
}
Push-Location "backend"

if (-not (Test-Path -Path ".venv")) {
    python -m venv .venv
}

Write-Host ""
Write-Host "Installing backend Python packages..."

$venvPython = Join-Path ".venv" "Scripts\python.exe"
if (-not (Test-Path -Path $venvPython)) {
    Write-Error "Could not find the virtual environment Python executable."
    Pop-Location
    exit 1
}

& $venvPython -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    Write-Error "Backend dependency installation failed."
    Pop-Location
    exit 1
}

# Explicit local development defaults (dev_local is blocked automatically in cloud/production)
if (-not $env:AUTH_MODE) { $env:AUTH_MODE = "dev_local" }
if (-not $env:REQUIRE_SHARED_STATE) { $env:REQUIRE_SHARED_STATE = "false" }

Write-Host ""
Write-Host "Starting backend service (http://127.0.0.1:8765)..."

$backendProc = Start-Process -FilePath $venvPython -ArgumentList @("app.py") -NoNewWindow -PassThru
Pop-Location

Write-Host ""
Write-Host "Installing frontend npm packages..."

if (-not (Test-Path -Path "frontend")) {
    Write-Error "frontend folder not found."
    exit 1
}
Push-Location "frontend"

npm install
if ($LASTEXITCODE -ne 0) {
    Write-Error "Frontend npm installation failed."
    Pop-Location
    exit 1
}

Write-Host ""
Write-Host "Starting frontend Vite dev server (http://127.0.0.1:5173)..."

$env:BACKEND_INTERNAL_URL = "http://127.0.0.1:8765"
$env:AUTH_MODE = $env:AUTH_MODE
$frontendProc = Start-Process -FilePath "npm" -ArgumentList @("run", "dev") -NoNewWindow -PassThru
Pop-Location

Write-Host ""
Write-Host "Services running:"
Write-Host "  Frontend: http://127.0.0.1:5173"
Write-Host "  Backend:  http://127.0.0.1:8765/health"
Write-Host "Press Ctrl+C to stop."

try {
    while ($true) {
        Start-Sleep -Seconds 1
    }
} finally {
    Write-Host "Stopping services..."
    if ($backendProc -and -not $backendProc.HasExited) {
        Stop-Process -Id $backendProc.Id -Force
    }
    if ($frontendProc -and -not $frontendProc.HasExited) {
        Stop-Process -Id $frontendProc.Id -Force
    }
    exit 0
}