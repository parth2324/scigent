@echo off
rem Console entry point (troubleshooting: launcher logs appear here). Normal starts use Scigent.exe
rem (installer shortcuts, portable zip), which runs pythonw.exe with no console. Ctrl-C here stops
rem Scigent cleanly; the native window opens as usual (--ui none runs the headless smoke check).
"%~dp0python\python.exe" -s -E "%~dp0launcher\launch.py" %*
