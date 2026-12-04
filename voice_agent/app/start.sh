#!/usr/bin/env bash
# Start the local backend (aiohttp) and frontend (Vite with same-origin proxy).
set -euo pipefail

die () { echo "ERROR: $*" >&2; exit 1; }

cleanup () {
  echo
  echo "Stopping services..."
  [[ -n "${backend_pid:-}"  ]] && kill "$backend_pid"  2>/dev/null || true
  [[ -n "${frontend_pid:-}" ]] && kill "$frontend_pid" 2>/dev/null || true
  exit 0
}

trap cleanup INT TERM

echo
echo "Setting up the Python virtual environment for the backend..."

[[ -d backend ]] || die "backend folder not found."
pushd backend > /dev/null

if [[ ! -d .venv ]]; then
  python -m venv --upgrade-deps .venv
else
  .venv/bin/python -m pip install --upgrade pip setuptools wheel packaging
fi

venv_py=".venv/bin/python"
[[ -x "$venv_py" ]] || { popd >/dev/null; die "Could not find the virtual-env Python executable."; }

echo "Installing backend Python packages..."
"$venv_py" -m pip install -r requirements.txt || { popd >/dev/null; die "Backend dependency installation failed."; }

export AUTH_MODE="${AUTH_MODE:-dev_local}"
export REQUIRE_SHARED_STATE="${REQUIRE_SHARED_STATE:-false}"

echo "Starting backend service (http://127.0.0.1:8765)..."
"$venv_py" app.py &
backend_pid=$!

popd > /dev/null

echo
echo "Installing frontend npm packages..."
[[ -d frontend ]] || { kill "$backend_pid"; die "frontend folder not found."; }
pushd frontend > /dev/null

npm install || { popd >/dev/null; kill "$backend_pid"; die "Frontend npm installation failed."; }

export BACKEND_INTERNAL_URL="http://127.0.0.1:8765"
export AUTH_MODE="${AUTH_MODE}"

echo "Starting frontend Vite dev server (http://127.0.0.1:5173)..."
npm run dev &
frontend_pid=$!

popd > /dev/null

echo
echo "Services running:"
echo "  Frontend: http://127.0.0.1:5173"
echo "  Backend:  http://127.0.0.1:8765/health"
echo "Press Ctrl+C to stop."

while true; do
  sleep 1
done