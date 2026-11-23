@echo off
rem Menyalakan server suara tutor (Chatterbox) di http://127.0.0.1:8765.
rem Jalankan ini dulu (klik dua kali), lalu di terminal lain: uv run python manage.py runserver
rem Lokasi Python Chatterbox bisa diganti lewat variabel CHATTERBOX_PYTHON.
setlocal
if "%CHATTERBOX_PYTHON%"=="" set "CHATTERBOX_PYTHON=D:\install tts\chatterbox\.venv\Scripts\python.exe"
cd /d "%~dp0"
"%CHATTERBOX_PYTHON%" suara_lokal.py
pause
