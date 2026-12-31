@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "TEMP=%~dp0.cache\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
if not exist "%TEMP%" mkdir "%TEMP%"

echo ==============================================
echo   Detailed Tiled 2K Photo Restoration Mode
echo   Watermark removal enabled by default
echo ==============================================
echo.

if not exist "%~dp0.venv\Scripts\python.exe" goto missing
if "%~1"=="" goto usage

"%~dp0.venv\Scripts\python.exe" "%~dp0restore_photo.py" --mode tiled --size 2K --grid 2x2 --remove-watermark %*
set "RESULT=%ERRORLEVEL%"
goto finish

:missing
echo [Error] Please run setup_windows.bat first.
set "RESULT=1"
goto finish

:usage
echo Drag one or more photos (or a folder) onto this script to run.
echo Add --keep-watermark on CLI to keep existing watermarks.
set "RESULT=1"

:finish
echo.
echo Output files are saved in the local "output" folder by default.
echo.
pause
exit /b %RESULT%
