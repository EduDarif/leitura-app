@echo off
cd /d "%~dp0"
py -m pip install -r requirements.txt
start "" pythonw leitura.py
