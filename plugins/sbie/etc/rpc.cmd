@echo off
rem rpc.cmd: the ForceCommand target for the boxrpc login (design 12.1, 12.10). Deployed to @DATA@\boxd\rpc.cmd
rem (admin-write only). cct-boxproxy on the cell host sends ONE line `{"v":1,"verb":...}` + LF on stdin and reads ONE reply line.
rem This file never reads, echoes or expands the request: stdin is inherited by rpc.ps1, which reads ONE line (<= 4096
rem chars, bounded before it is kept), re-checks the verb, relays it to boxd's pipe and prints boxd's ONE reply line.
rem No %1/%*, no set /p, no SSH_ORIGINAL_COMMAND: nothing the client sends reaches a shell command line.
rem Exit codes are rpc.ps1's: 0 = a reply line was printed, 1 = rpc_failed (one JSON line says why).
"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "@DATA@\boxd\rpc.ps1"
exit /b %ERRORLEVEL%
