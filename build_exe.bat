@echo off
chcp 936 >nul
cd /d "%~dp0"

rem 优先使用项目内虚拟环境 .venv（首次运行会自动创建并安装依赖），
rem 这样不会污染系统 Python，也避免"系统 Python 缺 Crypto 导致打包失败"。
set "PY=python"
if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  echo === 未发现 .venv，正在创建并安装依赖 ===
  python -m venv .venv
  if errorlevel 1 (
    echo 创建虚拟环境失败：请确认已安装 Python 3.10+ 并在 PATH 中。
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
  )
  set "PY=.venv\Scripts\python.exe"
)

echo === 检查打包依赖 ===
"%PY%" -c "import PyInstaller, customtkinter, soundfile, mutagen, Crypto, windnd" 2>nul
if errorlevel 1 (
  echo 缺少依赖，请先执行: "%PY%" -m pip install -r requirements.txt
  pause
  exit /b 1
)

echo === 打包 NCM解密还原助手.exe ===
"%PY%" -m PyInstaller --noconfirm --onefile --windowed --name NCM解密还原助手 --paths app --icon "assets\app.ico" --collect-all customtkinter --collect-all soundfile --collect-all windnd --add-data "assets\app.ico;." --add-data "assets\app_icon.png;." main.py
if errorlevel 1 (
  echo.
  echo 打包失败，请检查上面的输出。
  pause
  exit /b 1
)
if not exist "dist\NCM解密还原助手.exe" (
  echo.
  echo 打包失败：未生成 dist\NCM解密还原助手.exe
  pause
  exit /b 1
)
copy /y "dist\NCM解密还原助手.exe" ".\NCM解密还原助手.exe" >nul
if errorlevel 1 (
  echo.
  echo 复制失败：无法写入 NCM解密还原助手.exe（可能被占用）
  pause
  exit /b 1
)
if not exist ".\NCM解密还原助手.exe" (
  echo.
  echo 复制失败：本目录未找到 NCM解密还原助手.exe
  pause
  exit /b 1
)

echo === 启动自检（--smoke，约 3 秒）===
"%CD%\NCM解密还原助手.exe" --smoke >nul 2>&1
if errorlevel 1 (
  echo.
  echo 自检失败：生成的 EXE 无法正常启动，请检查是否漏打包模块。
  pause
  exit /b 1
)
echo.
echo 完成：NCM解密还原助手.exe 已生成到本目录（启动自检通过）