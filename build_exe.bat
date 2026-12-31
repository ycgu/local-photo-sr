@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "TEMP=%~dp0.cache\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
set "PYINSTALLER_CONFIG_DIR=%~dp0.cache\pyinstaller"
set "PIP_CACHE_DIR=%~dp0.cache\pip"
set "UV_CACHE_DIR=%~dp0.cache\uv"
set "UV_EXE=%~dp0.tools\uv\uv.exe"

echo ==============================================
echo   Build Portable Windows App (PhotoRestore.exe)
echo ==============================================
echo.

if not exist "%~dp0.venv\Scripts\python.exe" goto missing
if not exist "%TEMP%" mkdir "%TEMP%"

set "OUT=%~dp0dist\PhotoRestore_Portable"

echo [1/2] Installing PyInstaller into local .venv...
if exist "%UV_EXE%" (
    "%UV_EXE%" pip install --python "%~dp0.venv\Scripts\python.exe" -r "%~dp0requirements.txt" "pyinstaller>=6.0"
) else (
    "%~dp0.venv\Scripts\python.exe" -B -m pip install --no-cache-dir -r "%~dp0requirements.txt" "pyinstaller>=6.0"
)
if errorlevel 1 goto fail

echo [2/2] Building portable PhotoRestore.exe...
"%~dp0.venv\Scripts\python.exe" -B -m PyInstaller --noconfirm --clean --onedir --windowed --name PhotoRestore --distpath "%~dp0.cache\build-dist" --workpath "%~dp0.cache\build" --specpath "%~dp0.cache" --icon "%~dp0app_icon.ico" --add-data "%~dp0ui.html;." --add-data "%~dp0app_icon.ico;." --add-data "%~dp0app_icon.png;." --collect-submodules google.genai --copy-metadata google-genai --hidden-import restore_photo "%~dp0app.py"
if errorlevel 1 goto fail

if exist "%OUT%" (
    set "BACKUP=%OUT%_backup_%RANDOM%%RANDOM%"
    echo [Info] Backing up previous portable build to:
    echo %BACKUP%
    move "%OUT%" "%BACKUP%" >nul
    if errorlevel 1 goto fail
)
if not exist "%~dp0dist" mkdir "%~dp0dist"
move "%~dp0.cache\build-dist\PhotoRestore" "%OUT%" >nul
if errorlevel 1 goto fail

copy /Y "%~dp0ui.html" "%OUT%\ui.html" >nul
if errorlevel 1 goto fail
copy /Y "%~dp0app_icon.ico" "%OUT%\app_icon.ico" >nul
if errorlevel 1 goto fail
copy /Y "%~dp0app_icon.png" "%OUT%\app_icon.png" >nul
if errorlevel 1 goto fail
copy /Y "%~dp0.env.example" "%OUT%\.env.example" >nul
if errorlevel 1 goto fail
copy /Y "%~dp0README.md" "%OUT%\README.md" >nul
if errorlevel 1 goto fail
if not exist "%OUT%\output" mkdir "%OUT%\output"

echo.
echo [Done] Portable app built successfully:
echo %OUT%\PhotoRestore.exe
echo Copy or zip the entire PhotoRestore_Portable folder to use anywhere.
echo (Your local .env key file was NOT copied into the build folder.)
echo.
pause
exit /b 0

:missing
echo [Error] Please run setup_windows.bat first.
echo.
pause
exit /b 1

:fail
echo.
echo [Failed] Build failed. Please check the error message above.
echo.
pause
exit /b 1
