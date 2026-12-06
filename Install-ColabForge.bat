@echo off
title ColabForge - Masaustu Uygulama Kurulumu
echo.
echo [ColabForge] Masaustu ve Baslat Menusu kisayollari olusturuluyor...
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-desktop-app.ps1"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [HATA] Kurulum sirasinda bir sorun olustu.
    pause
    exit /b %ERRORLEVEL%
)
echo.
echo [TAMAM] Masaustundeki "ColabForge" logosuna cift tiklayarak uygulamayi tarayici sekmesi olmadan acabilirsiniz.
timeout /t 4 >nul
