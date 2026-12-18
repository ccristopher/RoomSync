@echo off
setlocal
cd /d "%~dp0"
set "preview_args=--dry-run"
if /i "%~1"=="--live-strip" (
    set "ROOMSYNC_PREVIEW_LAMPS=1"
    set "preview_args="
)
set "prefs=%USERPROFILE%\.roomsync\preview-preferences.json"
if not exist "%prefs%" if exist "%USERPROFILE%\.roomsync\preferences.json" copy "%USERPROFILE%\.roomsync\preferences.json" "%prefs%" >nul
call "%~dp0RoomSync.cmd" %preview_args% --preferences-file "%prefs%"
