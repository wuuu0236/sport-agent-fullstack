@echo off
REM 一键启动 sport-agent-fullstack 三服务（各自独立窗口）
REM 前提：backend\target\sport-agent-backend-0.1.0.jar 已构建（见 README 的 mvn clean package）
REM 项目根目录由脚本自身位置推导（%~dp0）。%~dp0 自带结尾反斜杠，所以下面直接
REM 拼 %BASE%子目录；整个文件夹搬到别处/多份副本共存时，双击哪份就启动哪份。
set BASE=%~dp0
set JAVA_HOME=C:\Users\24162\tools\jdk17\jdk-17.0.20+8
REM NOTE: keep this block ASCII-only. This .bat is UTF-8 but cmd reads it in the
REM GBK codepage; extra Chinese comment lines here shift byte alignment and make
REM cmd swallow the next ASCII chars, which silently breaks the set lines below.
REM Node version dir changes on WorkBuddy upgrade (22.22.2-2 then -6 then ...).
REM The "current" file holds the active version string; fall back to npm on PATH.
set NODE_VER=22.22.2-6
if exist "%USERPROFILE%\.workbuddy\binaries\node\versions\current" set /p NODE_VER=<"%USERPROFILE%\.workbuddy\binaries\node\versions\current"
set NPM=%USERPROFILE%\.workbuddy\binaries\node\versions\%NODE_VER%\npm.cmd
if not exist "%NPM%" set NPM=npm
REM agent-service 自 2026-09-16 起用 LangGraph 编排，必须走项目专属 venv。
REM 若该解释器不存在（换机器 / 没建过 venv），先执行：
REM   cd agent-service
REM   python -m venv .venv
REM   .venv\Scripts\python -m pip install -r requirements.txt
set PY=%BASE%agent-service\.venv\Scripts\python.exe

REM 关键：清掉本机代理变量。本机代理（如 127.0.0.1 端口的透明代理）会让
REM Python 到 api.deepseek.com 的 TLS 握手被掐断（SSL: UNEXPECTED_EOF_WHILE_READING），
REM 表现为 /chat 一律返回「LLM 暂时不可用，已降级」。DeepSeek 是国内服务，直连即可。
set HTTP_PROXY=
set HTTPS_PROXY=
set http_proxy=
set https_proxy=

start "agent-service(8001)" cmd /k "cd /d %BASE%agent-service && %PY% -m uvicorn app:app --port 8001 --host 127.0.0.1"
start "backend(8080)" cmd /k "cd /d %BASE%backend && %JAVA_HOME%\bin\java -jar target\sport-agent-backend-0.1.0.jar --server.port=8080"
start "frontend(5173)" cmd /k "cd /d %BASE%frontend && %NPM% run dev"

echo 三服务已在独立窗口启动。浏览器打开 http://localhost:5173
echo （若 backend 窗口报找不到 jar，请先按 README 执行 mvn clean package -DskipTests）
pause
