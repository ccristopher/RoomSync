@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo RoomSync virtual environment not found at "%~dp0.venv\Scripts\pythonw.exe".
  pause
  exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" -m roomsync.desktop %*
