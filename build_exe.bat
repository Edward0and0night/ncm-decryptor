@echo off
chcp 936 >nul
cd /d "%~dp0"
echo === 检查打包依赖 ===
python -c "import PyInstaller, customtkinter, soundfile, mutagen, Crypto, windnd" 2>nul
if errorlevel 1 (
  echo 缺少依赖，请先执行: pip install -r requirements.txt
  pause
  exit /b 1
)
echo === 打包 NCM解密还原助手.exe ===
pyinstaller --noconfirm --onefile --windowed --name NCM解密还原助手 --icon "assets\app.ico" --collect-all customtkinter --collect-all soundfile --collect-all windnd --add-data "assets\app.ico;." --add-data "assets\app_icon.png;." main.py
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
echo.
echo 完成：NCM解密还原助手.exe 已生成到本目录