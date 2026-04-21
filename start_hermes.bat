@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set HERMES_ROOT=E:\hermes-agent
set HERMES_HOME=%USERPROFILE%\.hermes
set VENV_PYTHON=%HERMES_ROOT%\venv\Scripts\python.exe
set HERMES_BIN=%HERMES_ROOT%\venv\Scripts\hermes.exe
set ENV_FILE=%HERMES_HOME%\.env
set DASH_PORT=9119

echo ============================================
echo   Hermes Agent - Startup
echo ============================================
echo.

:: ── 실행 파일 존재 확인 ─────────────────────────────────────────────────────
if not exist "%HERMES_BIN%" (
    echo [ERROR] hermes.exe 를 찾을 수 없습니다:
    echo         %HERMES_BIN%
    echo.
    echo venv 설치 확인: cd %HERMES_ROOT% ^&^& pip install -e .
    pause
    exit /b 1
)
if not exist "%VENV_PYTHON%" (
    echo [ERROR] python.exe 를 찾을 수 없습니다:
    echo         %VENV_PYTHON%
    pause
    exit /b 1
)

:: ── Discord 토큰 확인 ──────────────────────────────────────────────────────
set DISCORD_OK=0
if defined DISCORD_BOT_TOKEN set DISCORD_OK=1
if "!DISCORD_OK!"=="0" (
    if exist "%ENV_FILE%" (
        for /f "usebackq tokens=1,* delims==" %%A in ("%ENV_FILE%") do (
            if /i "%%A"=="DISCORD_BOT_TOKEN" (
                if not "%%B"=="" set DISCORD_OK=1
            )
        )
    )
)
if "!DISCORD_OK!"=="1" (
    echo [OK] DISCORD_BOT_TOKEN 확인됨
) else (
    echo [WARN] DISCORD_BOT_TOKEN 미설정 - Discord 봇 없이 시작합니다
)

:: ── 기존 프로세스 정리 ──────────────────────────────────────────────────────
echo.
echo [*] 기존 Hermes 프로세스 정리 중...
taskkill /FI "WINDOWTITLE eq Hermes-Gateway*" /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq Hermes-Dashboard*" /F >nul 2>&1
timeout /t 1 /nobreak >nul

:: ── 1. Gateway 시작 (독립 창, 최소화) ──────────────────────────────────────
echo [1/2] Gateway 시작 중...
start "Hermes-Gateway" /MIN cmd /c "set PYTHONUTF8=1 && set PYTHONIOENCODING=utf-8 && "%HERMES_BIN%" gateway 2>&1"
timeout /t 4 /nobreak >nul
echo       Gateway 시작됨 → http://127.0.0.1:8642

:: ── 2. Dashboard 시작 (독립 창, 최소화) ────────────────────────────────────
echo [2/2] Dashboard 시작 중...
start "Hermes-Dashboard" /MIN cmd /c "set PYTHONUTF8=1 && set PYTHONIOENCODING=utf-8 && "%VENV_PYTHON%" -m uvicorn hermes_cli.web_server:app --host 127.0.0.1 --port %DASH_PORT% 2>&1"
timeout /t 3 /nobreak >nul
echo       Dashboard 시작됨 → http://127.0.0.1:%DASH_PORT%

:: ── 브라우저 열기 ────────────────────────────────────────────────────────────
start "" "http://127.0.0.1:%DASH_PORT%"

:: ── 완료 ────────────────────────────────────────────────────────────────────
echo.
echo ============================================
echo   모든 서비스 시작 완료
echo   Gateway   : http://127.0.0.1:8642
echo   Dashboard : http://127.0.0.1:%DASH_PORT%
echo ============================================
echo.
echo   서비스는 작업표시줄에서 계속 실행 중입니다.
echo   종료하려면 작업표시줄의 Hermes-Gateway / Hermes-Dashboard 창을 닫으세요.
echo.
pause
