@echo off
set PYTHONPATH=%~dp0..\src;%PYTHONPATH%
python -m freefall.turbo.mcp_server %*
