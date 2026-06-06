@echo off
setlocal
set "AI_STATION_ROOT=C:\AI_STATION"
set "PYTHON_EXE=%AI_STATION_ROOT%\venvs\semantic-core\Scripts\python.exe"
if exist "%PYTHON_EXE%" goto run
set "PYTHON_EXE=C:\Python314\python.exe"
if exist "%PYTHON_EXE%" goto run
set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python312\python.exe"
if exist "%PYTHON_EXE%" goto run
echo No AI_STATION context runtime python executable is available. 1>&2
exit /b 1

:run
"%PYTHON_EXE%" %*
exit /b %ERRORLEVEL%
