@echo off
rem Builds AgentBridge.exe from AgentBridge.cs with the C# compiler included in Windows.
setlocal
set "here=%~dp0"
set "csc=%WINDIR%\Microsoft.NET\FrameworkArm64\v4.0.30319\csc.exe"
if not exist "%csc%" set "csc=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%csc%" set "csc=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%csc%" goto missing
"%csc%" /nologo /target:winexe /platform:anycpu /optimize+ /debug- /reference:System.Windows.Forms.dll /win32icon:"%here%..\agentbridge.ico" /out:"%here%..\..\AgentBridge.exe" "%here%AgentBridge.cs"
if errorlevel 1 exit /b 1
echo Built AgentBridge.exe
exit /b 0
:missing
echo The C# compiler of the .NET Framework 4 was not found.
exit /b 1
