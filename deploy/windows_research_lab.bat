@echo off
REM Laptop research node (D121): the Lab and after-hours view at http://localhost:8601.
REM Backtests start at once here (the laptop doesn't trade). Started at logon by the setup.
cd /d "%~dp0\.."
start "Algo Lab" /min .venv\Scripts\python.exe -m app.services.lab_service
