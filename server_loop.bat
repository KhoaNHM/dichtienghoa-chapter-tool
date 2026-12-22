@echo off
rem Chay web app Van Mach o che do nen, tu bat lai neu bi tat/crash.
rem Dung cho Task Scheduler (chay luc khoi dong may, khong can dang nhap).
cd /d "%~dp0"
set PY=C:\Users\nghoa\AppData\Local\Programs\Python\Python312\python.exe
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs

:loop
echo [%date% %time%] start web_app >> logs\server.log
"%PY%" web_app.py >> logs\server.log 2>&1
echo [%date% %time%] web_app thoat (ma %errorlevel%), bat lai sau 10 giay >> logs\server.log
timeout /t 10 /nobreak >nul
goto loop
