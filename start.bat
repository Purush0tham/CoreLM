@echo off
cd /d "%~dp0"
if not exist web\dist\index.html (
  pushd web
  call npm install
  call npm run build
  popd
)
start "" http://localhost:7860
.venv\Scripts\python.exe server\run.py
