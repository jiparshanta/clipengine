@echo off
setlocal
set "URL=http://127.0.0.1:8765"
set "DISTRO=Ubuntu"

if not "%~1"=="__min" (
  start "ClipEngine" /min "%~f0" __min
  exit /b 0
)

curl -s -o nul --max-time 1 %URL% >nul 2>&1
if %ERRORLEVEL%==0 goto open

start "ClipEngine server" /min wsl -d %DISTRO% -- bash -lc "cd ~/clipengine && bin/clipengine-ui"

set /a i=0
:wait
curl -s -o nul --max-time 1 %URL% >nul 2>&1
if %ERRORLEVEL%==0 goto open
set /a i+=1
if %i% geq 45 goto fail
timeout /t 1 /nobreak >nul
goto wait

:open
start "" %URL%
exit /b 0

:fail
echo ClipEngine did not start in time.
echo Open Ubuntu and run:  cd ~/clipengine ^&^& bin/clipengine-ui
pause
exit /b 1
