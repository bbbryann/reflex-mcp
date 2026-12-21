@echo off
setlocal
set "PYTHONPATH=%~dp0..\src;%PYTHONPATH%"
python -m reflex_mcp.mcp_server %*
