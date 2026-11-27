@echo off
rem Launcher so the tool starts by typing "recovery" in any terminal.
rem   recovery            -> interactive menu
rem   recovery drives     -> any recover.py command works the same way
python "%~dp0..\recover.py" %*
