@echo off
chcp 65001 >nul
title ColabForge - Kurulum ve Masaustu Kisayolu
echo.
echo [ColabForge] Ortam hazirlaniyor (Python 3.12 / Node.js 22 / bagimliliklar eksikse otomatik kurulur)...
echo [ColabForge] Ilk kurulum internet hizina bagli olarak 1-3 dakika surebilir.
echo.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-desktop-app.ps1"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [HATA] Kurulum sirasinda bir sorun olustu. Yukaridaki hata mesajini kontrol edin.
    pause
    exit /b %ERRORLEVEL%
)
echo.
echo [TAMAM] Kurulum tamamlandi! Masaustundeki "ColabForge" logosuna cift tiklayarak uygulamayi acabilirsiniz.
ping -n 4 127.0.0.1 >nul
