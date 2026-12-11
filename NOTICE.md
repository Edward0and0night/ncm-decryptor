# 许可与第三方声明

本项目整体按 **GPL-3.0** 分发（见 [LICENSE](LICENSE)）。分发本工具（含打包出的 exe）
时应随附 `LICENSE` 与本文件，并提供对应源码（本仓库即是）。

## 本项目代码

`app/ncm_core.py`、`app/ncm_gui.py`、`main.py`、`tests/test_core.py`、`tools/make_icon.py`
为本项目原创，同样以 GPL-3.0 分发。

NCM 容器格式与 RC4 变体密钥流的实现，参考了社区公开的格式描述（unlock-music /
ncmdump 等项目的公开文档与讨论）。加密算法本身为网易云客户端既有逻辑，本项目仅做
互操作性的本地还原。

## 运行依赖（pip 安装，不在本仓库内）

| 依赖 | 许可 | 用途 |
|---|---|---|
| [pycryptodome](https://pypi.org/project/pycryptodome/) | BSD-2-Clause | AES-128-ECB 解密 NCM 头部 |
| [mutagen](https://pypi.org/project/mutagen/) | GPL-2.0-or-later | 读写 FLAC / MP3 标签 |
| [soundfile](https://pypi.org/project/soundfile/) + libsndfile | BSD-3-Clause / LGPL-2.1 | 深度校验时解码 FLAC |
| [numpy](https://pypi.org/project/numpy/) | BSD-3-Clause | PCM 运算 |
| [customtkinter](https://pypi.org/project/customtkinter/) | MIT | 桌面界面 |
| [pillow](https://pypi.org/project/pillow/) | MIT-CMU | 图标绘制 |
| [windnd](https://pypi.org/project/windnd/) | MIT | 拖拽导入 |
| [PyInstaller](https://pypi.org/project/pyinstaller/) | GPL-2.0-or-later + 引导器例外 | 打包 exe |

## 音乐素材

本仓库**不包含任何真实歌曲、歌词或解密后的音频文件**。测试所需的 NCM 文件与
FLAC/MP3 数据全部由 `tests/test_core.py` 中的构造器（`build_ncm` /
`make_flac_payload` / `make_mp3_payload`）在内存或临时目录中合成。

> 本工具仅供个人对自己已下载的文件做本地备份与格式还原，请勿传播解密结果，
> 也不要用于获取你并未合法拥有的内容。请遵守你所在地区的法律与网易云音乐服务条款。