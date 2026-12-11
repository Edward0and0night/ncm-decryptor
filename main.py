# -*- coding: utf-8 -*-
"""NCM 解密还原助手 —— 入口。

用法：
  双击 / 无参数            启动图形界面
  main.py --smoke          启动自检（2.5 秒后自动退出）
  main.py cli <文件或目录...> -o 输出目录 [选项]   命令行批量解密（cli -h 看全部）
"""

import os
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "app"), here):
        if p not in sys.path:
            sys.path.insert(0, p)

    import ncm_gui
    args = sys.argv[1:]
    if args and args[0] == "cli":
        return ncm_gui.run_cli(args[1:])

    app = ncm_gui.App()
    if "--smoke" in args:
        app.after(2500, app.destroy)
        app.mainloop()
        print("SMOKE OK")
        return 0
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())