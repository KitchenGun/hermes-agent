@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set HERMES_BIN=E:\hermes-agent\venv\Scripts\hermes.exe

if "%~1"=="" (
    "%HERMES_BIN%" chat
) else (
    "%HERMES_BIN%" %*
)
