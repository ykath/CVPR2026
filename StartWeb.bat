@echo off
setlocal

cd /d "%~dp0"

set "DB_PATH=data\cvpr2026.sqlite"
set "PDF_DIR=pdfs"
set "HOST=127.0.0.1"
set "PORT=8001"

if not exist "%DB_PATH%" (
    echo [ERROR] SQLite database not found: %DB_PATH%
    echo Please run: python scripts\scrape_cvpr2026.py --db %DB_PATH%
    pause
    exit /b 1
)

echo Starting CVPR 2026 local web service...
echo URL: http://%HOST%:%PORT%
echo Database: %DB_PATH%
echo PDF directory: %PDF_DIR%
echo.
echo Press Ctrl+C to stop the service.
echo.

python scripts\web_server.py --db "%DB_PATH%" --pdf-dir "%PDF_DIR%" --host "%HOST%" --port "%PORT%"

echo.
echo Web service stopped.
pause
