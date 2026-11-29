@echo off
title VRP Web Solver v3.8
cd /d "%~dp0"

if not exist "venv" (
    echo Criando ambiente virtual Python...
    python -m venv venv
)

call venv\Scripts\activate.bat

echo Verificando dependencias...
python -m pip install --quiet -r requirements.txt

echo Iniciando servidor em http://127.0.0.1:5000 ...
start "" http://127.0.0.1:5000
python app.py

pause
