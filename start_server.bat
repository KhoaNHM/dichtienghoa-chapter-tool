@echo off
chcp 65001 >nul
title Van Mach - server
cd /d "%~dp0"

set PY=C:\Users\nghoa\AppData\Local\Programs\Python\Python312\python.exe

echo === Van Mach: khoi dong server ===

rem 1) Cloudflare Tunnel (vanmach.bid / doc.vanmach.bid)
sc query cloudflared >nul 2>&1
if %errorlevel%==0 (
    sc query cloudflared | find "RUNNING" >nul
    if errorlevel 1 (
        echo [tunnel] Service cloudflared dang dung, thu bat lai...
        net start cloudflared
        if errorlevel 1 echo [tunnel] Khong bat duoc - hay chay file nay bang "Run as administrator".
    ) else (
        echo [tunnel] Service cloudflared dang chay.
    )
) else (
    tasklist /fi "imagename eq cloudflared.exe" | find /i "cloudflared.exe" >nul
    if errorlevel 1 (
        echo [tunnel] Khong thay service cloudflared va khong co tien trinh cloudflared nao.
        echo [tunnel] Hay bat tunnel theo cach ban van dung, sau do chay lai file nay.
    ) else (
        echo [tunnel] cloudflared dang chay.
    )
)

rem 2) Web app (cong 8765)
netstat -ano | find ":8765" | find "LISTENING" >nul
if %errorlevel%==0 (
    echo [web] Cong 8765 da co server chay roi - khong bat them.
    echo        Mo http://127.0.0.1:8765  ^|  https://vanmach.bid
    pause
    exit /b
)

echo [web] Dang bat web app tai http://127.0.0.1:8765 ...
echo        Dong cua so nay = tat server.
"%PY%" run_dev.py
pause
