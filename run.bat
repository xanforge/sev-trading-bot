@echo off
rem Run sev-trading-bot from this checkout, no install needed.
rem Usage: run.bat demo   |   run.bat --help   |   run.bat import examples\sample_leads.csv --db leads.db
setlocal

set "SCRIPT_DIR=%~dp0"
set "PYTHONPATH=%SCRIPT_DIR%src;%PYTHONPATH%"

where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 -m sev_trading_bot %*
) else (
    python -m sev_trading_bot %*
)
exit /b %ERRORLEVEL%
