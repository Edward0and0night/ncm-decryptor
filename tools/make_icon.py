"""生成应用图标 app.ico 和 app_icon.png

风格与界面一致：琥珀卡座（暖白纸感）
    底：琥珀圆角方块 #E8942A（单一强调色）
    图：深色磁带 #2A1A03 —— 上沿切角机身 + 窄标签窗 + 环状双卷盘 + 出带口
    小尺寸（≤40px）换实心简化版：圆角机身 + 两颗实心卷盘 + 加厚标签条，
    避免细环在 16/24/32px 糊成噪点。
"""
import os

from PIL import Image, ImageDraw

BASE = os.path.dirname(os.path.abspath(__file__))

AMBER = (232, 148, 42, 255)     # #E8942A
INK = (42, 26, 3, 255)          # #2A1A03
PAPER = (245, 238, 225, 255)    # #F5EEE1

S = 2048  # 超采样画布


def sc(v):
    return int(round(v * S / 1024))


def base_tile(d):
    d.rounded_rectangle([sc(36), sc(36), sc(988), sc(988)], radius=sc(216), fill=AMBER)


def detail_master():
    """大尺寸：切角机身 + 环状卷盘。"""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    base_tile(d)
    d.rounded_rectangle([sc(170), sc(340), sc(854), sc(740)], radius=sc(44), fill=INK)
    # 上沿切角（磁带特征）
    d.polygon([(sc(170), sc(384)), (sc(214), sc(340)), (sc(170), sc(340))], fill=AMBER)
    d.polygon([(sc(854), sc(384)), (sc(810), sc(340)), (sc(854), sc(340))], fill=AMBER)
    # 窄标签窗
    d.rounded_rectangle([sc(302), sc(398), sc(722), sc(470)], radius=sc(16), fill=PAPER)
    # 环状卷盘
    for cx in (368, 656):
        d.ellipse([sc(cx - 76), sc(608 - 76), sc(cx + 76), sc(608 + 76)], fill=PAPER)
        d.ellipse([sc(cx - 34), sc(608 - 34), sc(cx + 34), sc(608 + 34)], fill=INK)
    # 出带口
    d.polygon([(sc(452), sc(740)), (sc(572), sc(740)),
               (sc(548), sc(684)), (sc(476), sc(684))], fill=PAPER)
    return img.resize((1024, 1024), Image.LANCZOS)


def simple_master():
    """小尺寸：实心机身 + 实心卷盘 + 加厚标签条。"""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    base_tile(d)
    d.rounded_rectangle([sc(166), sc(336), sc(858), sc(752)], radius=sc(56), fill=INK)
    d.rounded_rectangle([sc(280), sc(392), sc(744), sc(496)], radius=sc(22), fill=PAPER)
    for cx in (350, 674):
        d.ellipse([sc(cx - 88), sc(616 - 88), sc(cx + 88), sc(616 + 88)], fill=PAPER)
    d.polygon([(sc(436), sc(752)), (sc(588), sc(752)),
               (sc(556), sc(676)), (sc(468), sc(676))], fill=PAPER)
    return img.resize((1024, 1024), Image.LANCZOS)


detail = detail_master()
simple = simple_master()

detail.save(os.path.join(BASE, "app_icon.png"))

# 逐尺寸出帧：>=48 用细节版，<=40 用简化版
ico_sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
frames = []
for s in ico_sizes:
    src = detail if s >= 48 else simple
    frames.append(src.resize((s, s), Image.LANCZOS))

# Pillow ICO：主图 + append_images 精确匹配尺寸时直接采用该帧
frames[-1].save(os.path.join(BASE, "app.ico"), format="ICO",
                sizes=[(s, s) for s in ico_sizes],
                append_images=frames[:-1])
print("图标已生成:", os.path.join(BASE, "app.ico"), "尺寸:", ico_sizes)