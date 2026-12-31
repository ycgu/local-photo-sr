@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"

echo ==============================================
echo   Photo Restoration - Cleanup Runtime Files
echo ==============================================
echo.
echo This will stop leftover Python processes that belong
echo to this folder, then delete .venv, .tools, and .cache.
echo User outputs, .env, and source files will be kept.
echo.

set "APP_ROOT=%~dp0"
if "%APP_ROOT:~-1%"=="\" set "APP_ROOT=%APP_ROOT:~0,-1%"

echo [1/3] Stopping leftover Python processes from this folder...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='SilentlyContinue'; $root=[IO.Path]::GetFullPath($env:APP_ROOT); $venv=[IO.Path]::GetFullPath((Join-Path $root '.venv')); $tools=[IO.Path]::GetFullPath((Join-Path $root '.tools')); $browser=[IO.Path]::GetFullPath((Join-Path $root '.cache\browser')); function Test-Under([string]$path,[string]$parent){ if([string]::IsNullOrWhiteSpace($path) -or [string]::IsNullOrWhiteSpace($parent)){ return $false }; try { $full=[IO.Path]::GetFullPath($path) } catch { return $false }; $prefix=$parent.TrimEnd('\') + '\'; return $full.Equals($parent,[StringComparison]::OrdinalIgnoreCase) -or $full.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase) }; Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe' } | ForEach-Object { $exe=$_.ExecutablePath; if((Test-Under $exe $venv) -or (Test-Under $exe $tools)){ Stop-Process -Id $_.ProcessId -Force } }; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.Name -eq 'msedge.exe' -or $_.Name -eq 'chrome.exe' -or $_.Name -eq 'chromium.exe') } | ForEach-Object { if($_.CommandLine.IndexOf($browser,[StringComparison]::OrdinalIgnoreCase) -ge 0){ Stop-Process -Id $_.ProcessId -Force } }"
if errorlevel 1 (
    echo [Warn] Process scan did not finish cleanly. Continuing with file cleanup.
)
timeout /t 2 /nobreak >nul

echo [2/3] Clearing read-only, system, and hidden attributes...
call :unlock_dir "%APP_ROOT%\.venv"
call :unlock_dir "%APP_ROOT%\.tools"
call :unlock_dir "%APP_ROOT%\.cache"

echo [3/3] Deleting runtime folders...
call :remove_dir "%APP_ROOT%\.venv"
call :remove_dir "%APP_ROOT%\.tools"
call :remove_dir "%APP_ROOT%\.cache"

set "LEFT="
if exist "%APP_ROOT%\.venv" set "LEFT=1"
if exist "%APP_ROOT%\.tools" set "LEFT=1"
if exist "%APP_ROOT%\.cache" set "LEFT=1"

echo.
if defined LEFT (
    echo [Warn] Some runtime folders could not be deleted.
    echo Close any remaining Photo Restore or browser windows, then run cleanup_env.bat again.
    echo Kept: output\, restored\, .env, and source files.
    echo.
    pause
    exit /b 1
)

echo [Done] Runtime folders were removed.
echo Kept: output\, restored\, .env, and source files.
echo You can now delete the entire folder cleanly,
echo or re-run setup_windows.bat to reinstall.
echo.
pause
exit /b 0

:unlock_dir
if not exist "%~1" exit /b 0
attrib -r -s -h "%~1" /s /d >nul 2>&1
attrib -r -s -h "%~1\*" /s /d >nul 2>&1
exit /b 0

:remove_dir
if not exist "%~1" exit /b 0
for /L %%I in (1,1,5) do (
    if exist "%~1" (
        attrib -r -s -h "%~1" /s /d >nul 2>&1
        attrib -r -s -h "%~1\*" /s /d >nul 2>&1
        rmdir /s /q "%~1" >nul 2>&1
    )
    if not exist "%~1" exit /b 0
    timeout /t 1 /nobreak >nul
)
exit /b 0
