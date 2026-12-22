@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   Building Self-Contained OpenTrails App
echo ============================================
echo.

"%~dp0.venv\Scripts\python.exe" -c "import PyInstaller" >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    echo Installing PyInstaller into .venv...
    "%~dp0.venv\Scripts\pip.exe" install pyinstaller
)

echo.
echo [1/3] Running PyInstaller...
"%~dp0.venv\Scripts\pyinstaller.exe" --clean --noconfirm packaging\opentrails.spec
if %ERRORLEVEL% NEQ 0 (
    echo PyInstaller build failed!
    pause
    exit /b 1
)

echo.
echo [2/3] Creating Portable ZIP (dist\OpenTrails-Windows-Portable.zip)...
powershell -NoProfile -Command "if (Test-Path 'dist\OpenTrails-Windows-Portable.zip') { Remove-Item 'dist\OpenTrails-Windows-Portable.zip' -Force }; Compress-Archive -Path 'dist\OpenTrails\*' -DestinationPath 'dist\OpenTrails-Windows-Portable.zip'"

echo.
echo [3/3] Checking for Inno Setup (ISCC.exe) to build OpenTrails-Setup.exe...
set "ISCC="
if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if exist "C:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files\Inno Setup 6\ISCC.exe"
if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"

if defined ISCC (
    echo Found Inno Setup at "%ISCC%". Compiling installer...
    "%ISCC%" packaging\opentrails.iss
    echo.
    echo Installer built in dist\OpenTrails-Setup-1.0.0.exe !
) else (
    echo Inno Setup 6 not found.
    echo To build the .exe installer, install it once with:
    echo   winget install --id JRSoftware.InnoSetup -e
    echo Then re-run this script.
    echo.
    echo Meanwhile, your standalone portable app is ready at:
    echo   dist\OpenTrails\OpenTrails.exe
    echo   dist\OpenTrails-Windows-Portable.zip
)

echo.
echo Build complete!
pause
