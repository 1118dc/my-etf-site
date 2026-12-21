@echo off
cd /d C:\my-etf-site
set "PYTHON=C:\WPy64-31150\python-3.11.5.amd64\python.exe"

for /d %%D in ("%LOCALAPPDATA%\GitHubDesktop\app-*") do (
    if exist "%%D\resources\app\git\cmd\git.exe" set "PATH=%%D\resources\app\git\cmd;%PATH%"
)

echo [1/3] Pulling latest data from GitHub...
git pull --rebase --autostash origin main
if errorlevel 1 (
    echo [ERROR] git pull failed.
    pause
    exit /b 1
)

echo [2/3] Updating Cathay and Megafunds from local Taiwan IP...
"%PYTHON%" -c "import sys; sys.path.insert(0, 'scripts'); import update_etf_data; update_etf_data.main(only_issuers=['cathay', 'megafunds'])"
if errorlevel 1 (
    echo [ERROR] Python update failed.
    pause
    exit /b 1
)

echo [3/3] Pushing updates to GitHub...
git add public/data/
git diff --cached --quiet
if errorlevel 1 (
    git commit -m "chore: update cathay and megafunds (local)"
    git push origin main
    echo [DONE] Successfully pushed!
) else (
    echo [DONE] No new data to push.
)
pause
