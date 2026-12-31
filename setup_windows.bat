@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "PIP_NO_CACHE_DIR=1"
set "TEMP=%~dp0.cache\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
set "UV_PYTHON_INSTALL_DIR=%~dp0.tools\python"
set "UV_CACHE_DIR=%~dp0.cache\uv"
if not exist "%TEMP%" mkdir "%TEMP%"
if not exist "%~dp0.tools" mkdir "%~dp0.tools"
call :clear_readonly

echo ==============================================
echo   Photo Restoration - Portable Setup
echo ==============================================
echo.

set "USE_UV="
set "UV_EXE=%~dp0.tools\uv\uv.exe"
set "PY_CMD="
set "RECREATE="

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.prefix.lower()==sys.argv[1].lower() and sys.version_info >= (3, 11) else 1)" "%~dp0.venv" >nul 2>&1
    if not errorlevel 1 goto install_pip
    set "RECREATE=1"
)

if exist "%~dp0python\python.exe" (
    "%~dp0python\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
    if not errorlevel 1 set PY_CMD="%~dp0python\python.exe"
)
if defined PY_CMD goto create_venv

py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"
if defined PY_CMD goto create_venv

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PY_CMD=python"
if defined PY_CMD goto create_venv

echo [Info] Python 3.11+ not found on system.
echo [Info] Downloading portable Python 3.12 inside this folder (no global install)...
echo.
if not exist "%UV_EXE%" (
    echo [0/3] Downloading portable uv tool...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $zip=Join-Path $env:TEMP 'uv.zip'; $dest='%~dp0.tools\uv'; Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip; Expand-Archive -Path $zip -DestinationPath $dest -Force; Remove-Item $zip -Force"
    if errorlevel 1 goto fail
)
if not exist "%UV_EXE%" goto fail

echo [1/3] Installing portable Python 3.12 and creating .venv...
"%UV_EXE%" python install 3.12
if errorlevel 1 goto fail
"%UV_EXE%" venv --clear --python 3.12 --seed ".venv"
if errorlevel 1 goto fail

echo [2/3] Installing dependencies into local .venv...
"%UV_EXE%" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
if errorlevel 1 goto fail
goto config_step

:create_venv
echo [1/3] Creating local virtual environment...
if defined RECREATE (
    %PY_CMD% -m venv --clear --copies ".venv"
) else (
    %PY_CMD% -m venv --copies ".venv"
)
if errorlevel 1 goto fail

:install_pip
echo [2/3] Installing dependencies locally...
if exist "%UV_EXE%" (
    "%UV_EXE%" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
    if errorlevel 1 goto fail
    goto config_step
)
".venv\Scripts\python.exe" -m pip install --no-cache-dir --upgrade pip
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.txt
if errorlevel 1 goto fail

:config_step
echo [3/3] Checking configuration...
if exist ".env" (
    echo Existing .env preserved.
) else (
    copy ".env.example" ".env" >nul
    if errorlevel 1 goto fail
)

if not exist "output" mkdir "output"
call :clear_readonly
echo.
echo [Done] Portable setup completed successfully!
echo - Double-click start_app.bat to launch the desktop app.
echo - Double-click build_exe.bat to build standalone PhotoRestore.exe.
echo.
pause
exit /b 0

:fail
call :clear_readonly
echo.
echo [Failed] Setup did not finish. Please check the error message above.
echo Make sure you have internet access and write permission in this folder.
echo.
pause
exit /b 1

:clear_readonly
if exist "%~dp0.tools" attrib -r "%~dp0.tools" >nul 2>&1
if exist "%~dp0.tools" attrib -r "%~dp0.tools\*" /s /d >nul 2>&1
if exist "%~dp0.venv" attrib -r "%~dp0.venv" >nul 2>&1
if exist "%~dp0.venv" attrib -r "%~dp0.venv\*" /s /d >nul 2>&1
exit /b 0
