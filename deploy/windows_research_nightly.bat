@echo off
REM Laptop research node (D121): newest code, then the server's data (changed blocks only),
REM then this laptop's Lab reports to the server. Scheduled at 20:30 by the setup.
REM The Lab on this laptop is stopped for a minute (Windows can't replace an open
REM database) and started again; a backtest running at that moment is stopped too.
cd /d "%~dp0\.."
if not exist logs mkdir logs
echo ==== %DATE% %TIME% >> logs\research_nightly.log
taskkill /FI "WINDOWTITLE eq Algo Lab*" /T /F >nul 2>&1
timeout /t 3 /nobreak >nul
git pull --ff-only >> logs\research_nightly.log 2>&1
call .venv\Scripts\activate.bat
REM packages only when pyproject.toml changed (D153: faster nightly run)
fc /b pyproject.toml .venv\pyproject.installed >nul 2>&1 || (pip install -q -e . >> logs\research_nightly.log 2>&1 && copy /y pyproject.toml .venv\pyproject.installed >nul)
python -m app.tools.sync_pull >> logs\research_nightly.log 2>&1
python -m app.tools.init_db >> logs\research_nightly.log 2>&1
REM dated copy of the trading data that can't be downloaded again (D161); the folder is
REM ALGO_BACKUP_DIR in .env (e.g. a OneDrive folder), else %USERPROFILE%\AlgoBackups
python -m app.tools.backup_copy >> logs\research_nightly.log 2>&1
call deploy\windows_research_lab.bat
echo Nightly update finished; see logs\research_nightly.log
