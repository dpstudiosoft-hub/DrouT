@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "URL=http://127.0.0.1:8317"

rem Reuse an already running DrouT instance instead of starting a duplicate.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ok=$false; try {$r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%/api/status'; $ok=($r.StatusCode -eq 200)} catch {}; if($ok){Start-Process '%URL%'; exit 0}; exit 1" >nul 2>&1
if not errorlevel 1 (
  echo DrouT is already running. Opening the dashboard...
  exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating DrouT's private Python environment...
  where py >nul 2>&1
  if not errorlevel 1 (
    py -3 -m venv .venv
  ) else (
    where python >nul 2>&1
    if errorlevel 1 (
      echo Python 3 was not found. Install Python 3.10 or newer and enable Add Python to PATH.
      pause
      exit /b 1
    )
    python -m venv .venv
  )
  if errorlevel 1 (
    echo Could not create the Python environment.
    pause
    exit /b 1
  )
)

if not exist ".venv\Scripts\python.exe" (
  echo Python environment is incomplete.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -c "import fastapi,httpx,keyring,uvicorn" >nul 2>&1
if errorlevel 1 (
  echo Installing DrouT's required packages. This may take a moment...
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo Package setup failed. Check your internet connection and try again.
    pause
    exit /b 1
  )
)

echo Starting DrouT on 127.0.0.1:8317...
start "DrouT Local API" /min "%CD%\.venv\Scripts\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 8317

powershell -NoProfile -ExecutionPolicy Bypass -Command "$ok=$false; for($i=0;$i -lt 60;$i++){try{$r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%/api/status'; if($r.StatusCode -eq 200){$ok=$true;break}}catch{}; Start-Sleep -Milliseconds 700}; if($ok){Start-Process '%URL%';exit 0};exit 1"
if errorlevel 1 (
  echo DrouT did not start within the expected time.
  echo Check whether port 8317 is already in use. You can close this window.
  pause
  exit /b 1
)
echo DrouT is ready. Your browser should now be open.
endlocal
