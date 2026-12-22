@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   OpenTrails - GitHub CLI Setup & Push
echo ============================================
echo.

set "GH_EXE=gh"
where gh >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    if exist "C:\Program Files\GitHub CLI\gh.exe" (
        set "GH_EXE=C:\Program Files\GitHub CLI\gh.exe"
    ) else (
        echo GitHub CLI not found. Installing via winget...
        winget install --id GitHub.cli -e --accept-package-agreements --accept-source-agreements
        if exist "C:\Program Files\GitHub CLI\gh.exe" (
            set "GH_EXE=C:\Program Files\GitHub CLI\gh.exe"
        ) else (
            echo.
            echo Installation finished. If 'gh' is still not found, close and re-run this script.
            pause
            exit /b 1
        )
    )
)

echo Checking GitHub authentication...
"%GH_EXE%" auth status >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo Opening GitHub login...
    echo Recommended choices: GitHub.com -^> HTTPS -^> Yes -^> Login with a web browser
    echo.
    "%GH_EXE%" auth login
)

echo.
"%GH_EXE%" auth status
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo GitHub login did not complete. Please re-run this script.
    pause
    exit /b 1
)

echo.
set /p DO_PUSH="Create private GitHub repo 'OpenTrails' and push now? (Y/N): "
if /i "%DO_PUSH%"=="Y" (
    echo.
    echo Creating private repo 'OpenTrails' and pushing 'main'...
    "%GH_EXE%" repo create OpenTrails --private --source=. --remote=origin --push
)

echo.
echo Done!
pause
