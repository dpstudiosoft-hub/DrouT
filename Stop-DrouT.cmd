@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -Command "$stopped=$false; try {$listeners=Get-NetTCPConnection -State Listen -LocalPort 8317 -ErrorAction Stop; foreach($pidValue in ($listeners | Select-Object -ExpandProperty OwningProcess -Unique)){ $p=Get-CimInstance Win32_Process -Filter ('ProcessId='+$pidValue) -ErrorAction SilentlyContinue; if($p -and $p.CommandLine -match 'uvicorn\s+app:app' -and $p.CommandLine -like '*127.0.0.1*'){ Stop-Process -Id $pidValue -Force -ErrorAction SilentlyContinue; $stopped=$true } } } catch {}; if($stopped){Write-Output 'DrouT stopped.'}else{Write-Output 'No DrouT server was found on port 8317.'}"
echo.
pause
endlocal
