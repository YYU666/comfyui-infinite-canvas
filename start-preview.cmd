@echo off
setlocal
pushd "%~dp0"
if exist ".venv-preview\Scripts\python.exe" (
  ".venv-preview\Scripts\python.exe" -X utf8 standalone_preview.py %*
) else (
  py -3.12 -X utf8 standalone_preview.py %*
)
set "REFMUSE_EXIT=%ERRORLEVEL%"
popd
exit /b %REFMUSE_EXIT%
