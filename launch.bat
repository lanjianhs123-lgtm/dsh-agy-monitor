@echo off
setlocal
set "APP_SCRIPT=%~dp0dashboard\desktop_app.pyw"
set "PYW="

for /f "delims=" %%i in ('where pythonw 2^>nul') do (
  if not defined PYW set "PYW=%%i"
)

if not defined PYW (
  for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PYW if exist "%%~dpi\pythonw.exe" set "PYW=%%~dpi\pythonw.exe"
  )
)

if not defined PYW (
  echo pythonw.exe not found. Please install Python and ensure it is in PATH.
  pause
  exit /b 1
)

start "" "%PYW%" "%APP_SCRIPT%"
exit /b 0
