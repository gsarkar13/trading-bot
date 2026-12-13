@echo off
REM Laptop research node (D121), once. Run from the repository folder:
REM     deploy\windows_research_setup.bat
REM Needs: Python 3.12, Git, Tailscale for Windows (logged in, same account as the server).
cd /d "%~dp0\.."
call deploy\windows_setup.bat || exit /b 1
call .venv\Scripts\activate.bat
python -m app.tools.research_setup || exit /b 1
REM nightly: update the code, then bring the data up to date (only changed blocks)
schtasks /Create /TN AlgoResearchNightly /SC DAILY /ST 20:30 /TR "\"%CD%\deploy\windows_research_nightly.bat\"" /F
REM the Lab and the after-hours view on this laptop: http://localhost:8601, started at
REM logon from your Startup folder (a logon task would need an administrator)
echo @call "%CD%\deploy\windows_research_lab.bat" > "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AlgoResearchLab.cmd"
echo.
echo First download now (a few GB the first time; later only what changed)...
call deploy\windows_research_nightly.bat
start "" deploy\windows_research_lab.bat
echo.
echo Done. Open http://localhost:8601 in Chrome or Edge (install it as an app from the
echo address bar). It updates itself every night at 20:30; run
echo deploy\windows_research_nightly.bat to update now.
pause
