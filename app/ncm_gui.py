"""NCM 解密还原助手 —— 图形界面

用法：
    python ncm_gui.py            启动图形界面
    python ncm_gui.py --smoke    自检（2.5 秒后自动退出）
    python ncm_gui.py cli <ncm文件或目录...> -o 输出目录 [选项]
                                 命令行批量模式（cli -h 查看全部选项）
"""

import os
import queue
import sys
import threading
import time

import customtkinter as ctk
from tkinter import filedialog, messagebox

from ncm_core import (
    ConvertResult,
    TargetRegistry,
    convert,
    describe_check,
    finalize_result,
    make_invalid_input_result,
    make_unstarted_result,
    path_key,
    run_batch,
    write_report,
)

# ---- 方向 B「琥珀卡座」色彩系统 · 暖白纸感（单一强调色 + 暖纸中性色） ----
BG = "#F5EEE1"        # 窗体暖纸底（非纯白，避免刺眼）
SURFACE = "#FFFCF5"   # 卡片：比页面更亮的纸面
SURFACE2 = "#EFE6D5"  # 次级控件/面板带
RAISE = "#E6D9C3"     # hover / 选中态
FG = "#2B2419"        # 主文字（暖近黑，非纯黑）
MUTED = "#6F6252"     # 次文字（5.3:1 达标）
FAINT = "#7A6D5B"     # 弱文字/占位（≈4.5:1）
BORDER = "#DED2BE"    # 描边
ACCENT = "#E8942A"    # 卡座琥珀：只用于填充（CTA/VU/勾选）
ACCENT_HI = "#F2A63F"  # 填充 hover
ACCENT_INK = "#94570A"  # 浅底上的琥珀文字（5.2:1，专供读数等文字场景）
ON_ACCENT = "#2A1A03"  # 琥珀填充上的文字
OK = "#3F6B2A"      # 浅底文字/图标用深绿（>5:1）
WARN = "#8A5208"    # 深琥珀（>5:1）
BAD = "#A03824"     # 深红（>5:1）
APP_NAME = "NCM 解密还原助手"


def res_path(name: str) -> str:
    """定位打包资源。依次尝试：PyInstaller 解包目录、脚本目录、同级 assets/。"""
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [getattr(sys, "_MEIPASS", here), here,
             os.path.join(here, "assets"),
             os.path.join(os.path.dirname(here), "assets")]
    for base in roots:
        cand = os.path.join(base, name)
        if os.path.exists(cand):
            return cand
    return os.path.join(roots[-1], name)


def scan_inputs(inputs) -> tuple[list, list]:
    """区分"目录扫描时没有 .ncm"（正常忽略）与"用户明确指定的输入无效"。

    返回 (有效 ncm 文件列表, [(无效路径, 原因), ...])。
    """
    files = []
    invalid = []
    for x in inputs:
        if os.path.isdir(x):
            found = False
            for root, _, fns in os.walk(x):
                for fn in fns:
                    if fn.lower().endswith(".ncm"):
                        files.append(os.path.join(root, fn))
                        found = True
            if not found:
                pass  # 目录里没有 NCM 属正常情况，静默忽略
        elif os.path.isfile(x):
            if x.lower().endswith(".ncm"):
                files.append(x)
            else:
                invalid.append((x, "不是 .ncm 文件"))
        elif os.path.exists(x):
            invalid.append((x, "不是文件也不是目录"))
        else:
            invalid.append((x, "路径不存在"))
    seen, out = set(), []
    for f in files:
        k = path_key(f)
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out, invalid


def collect_ncm(inputs) -> list:
    """收集输入中的所有 .ncm（目录则递归）。保留原行为，供界面拖拽使用。"""
    return scan_inputs(inputs)[0]


def _cprint(*args):
    try:
        print(*args)
    except Exception:
        pass  # windowed exe 无控制台


def _icon(kind, color, size=16):
    """用 PIL 画单色线性图标（避免 emoji 当图标）。失败返回 None。"""
    try:
        from PIL import Image, ImageDraw
        im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        w = max(1, size // 9)
        if kind == "note":
            d.ellipse([2, size - 7, 8, size - 1], outline=color, width=w)
            d.line([8, size - 4, 8, 3], fill=color, width=w)
            d.line([8, 3, size - 3, 1], fill=color, width=w)
            d.line([size - 3, 1, size - 3, size - 6], fill=color, width=w)
            d.ellipse([size - 9, size - 9, size - 3, size - 3], outline=color, width=w)
        elif kind == "ok":
            d.ellipse([1, 1, size - 2, size - 2], outline=color, width=w)
            d.line([size * .3, size * .52, size * .45, size * .68], fill=color, width=w)
            d.line([size * .45, size * .68, size * .72, size * .34], fill=color, width=w)
        elif kind == "bad":
            d.ellipse([1, 1, size - 2, size - 2], outline=color, width=w)
            d.line([size * .35, size * .35, size * .65, size * .65], fill=color, width=w)
            d.line([size * .65, size * .35, size * .35, size * .65], fill=color, width=w)
        elif kind == "warn":
            d.polygon([size / 2, 2, size - 2, size - 2, 2, size - 2], outline=color, width=w)
            d.line([size / 2, size * .4, size / 2, size * .62], fill=color, width=w)
            d.point([size / 2, size * .78], fill=color)
        elif kind == "x":
            d.line([3, 3, size - 4, size - 4], fill=color, width=w)
            d.line([size - 4, 3, 3, size - 4], fill=color, width=w)
        return im
    except Exception:
        return None


# ---------------- 命令行模式 ----------------


def run_cli(argv: list) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="NCM解密还原助手.exe cli",
        description="命令行批量解密 NCM（文件或目录，目录含子文件夹）")
    ap.add_argument("inputs", nargs="*", metavar="文件或目录", help="要解密的 .ncm 文件或目录")
    ap.add_argument("-o", dest="out", metavar="输出目录",
                    help="输出目录（缺省为第一个输入所在目录）")
    ap.add_argument("--no-deep", action="store_true", help="跳过深度无损校验")
    ap.add_argument("--no-lyric", action="store_true", help="不嵌入歌词")
    ap.add_argument("--no-tags", action="store_true", help="不嵌入标签与封面")
    ap.add_argument("--lyric-local-first", action="store_true",
                    help="本地同名 lrc 优先，官方接口兜底")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")
    ap.add_argument("--rename", action="store_true",
                    help="按「歌手 - 歌名」命名输出（元数据缺失时用源文件名）")
    ap.add_argument("--strict", action="store_true",
                    help="严格模式：深度校验失败（含 MD5 不一致）的文件不提交且计入失败")
    ap.add_argument("--report", metavar="CSV路径",
                    help="转换结束后导出 CSV 报告（utf-8-sig，Excel 可直接打开）")
    ap.add_argument("--jobs", type=int, default=1, metavar="N",
                    help="并行转换数 1-4（默认 1；机械硬盘建议保持 1）")
    a = ap.parse_args(argv)  # -h/--help 自动输出用法；参数错误 rc=2
    if not 1 <= a.jobs <= 4:
        _cprint("错误：--jobs 取值范围 1-4")
        return 2
    files, invalid = scan_inputs(a.inputs)
    for p, why in invalid:
        _cprint("输入无效：%s（%s）" % (p, why))
    if not files:
        if invalid:
            _cprint("错误：没有可转换的有效 .ncm 文件")
            return 2
        ap.print_usage()
        _cprint("错误：未找到任何 .ncm 文件")
        return 2
    out = a.out or os.path.dirname(os.path.abspath(files[0])) or "."
    protected = list(files)

    t0 = time.time()
    registry = TargetRegistry()
    all_inputs = list(files) + [p for p, _ in invalid]

    def do_one(p):
        try:
            return convert(p, out, overwrite=a.overwrite, deep_check=not a.no_deep,
                           embed_tags=not a.no_tags, embed_lyric=not a.no_lyric,
                           local_lyric_first=a.lyric_local_first, rename_by_meta=a.rename,
                           strict=a.strict, protected_inputs=all_inputs,
                           registry=registry)
        except Exception as e:  # 防御：convert 自身应全捕获
            r = ConvertResult(src=p, error=str(e))
            return finalize_result(r, a.strict)

    if a.jobs > 1:
        results = run_batch(files, a.jobs, do_one, cancel_check=None)
    else:
        results = [do_one(p) for p in files]

    for p, why in invalid:
        results.append(make_invalid_input_result(p, why))

    n_ok = sum(1 for r in results if r.ok)
    for n, r in enumerate(results, 1):
        name = os.path.basename(r.src) or r.src
        if r.ok:
            marks = []
            if r.duration:
                marks.append(r.duration)
            if r.struct_ok:
                marks.append(r.struct_detail)
            if r.meta_status and r.meta_status != "无元数据可写入":
                marks.append(r.meta_status)
            if r.lyric_status:
                marks.append(r.lyric_status)
            check = describe_check(r)
            marks.append(check)
            _cprint("[%d/%d] + %s -> %s  (%s)" % (
                n, len(results), name, os.path.basename(r.dst), ", ".join(marks)))
        else:
            _cprint("[%d/%d] x %s  失败: %s" % (n, len(results), name,
                                                r.error or r.success_label))

    n_fail = len(results) - n_ok
    rc = 0 if n_fail == 0 else 1
    if a.report:
        try:
            write_report(a.report, results, protected_paths=all_inputs)
            _cprint("报告已导出: %s" % os.path.abspath(a.report))
        except Exception as e:
            _cprint("报告导出失败: %s" % e)
            rc = max(rc, 1)  # 显式要求的报告写不出来，不能返回 0
    _cprint("完成: 成功 %d / 失败 %d%s, 耗时 %.1f 秒, 输出目录: %s"
            % (n_ok, n_fail, "（严格模式）" if a.strict else "",
               time.time() - t0, os.path.abspath(out)))
    return rc


# ---------------- 图形界面 ----------------

CHIP_TEXT = {"ok": "完成 ✓", "verified": "无损 ✓", "warn": "警告 ⚠",
             "bad": "失败", "cancel": "已取消", "skip": "未开始"}


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")

        self.title(APP_NAME)
        self.configure(fg_color=BG)
        w, h = 1000, 880
        x = (self.winfo_screenwidth() - w) // 2
        y = max(24, (self.winfo_screenheight() - h) // 3)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(880, 700)
        try:
            self.iconbitmap(res_path("app.ico"))
        except Exception:
            pass

        self.settings_path = os.path.join(
            os.environ.get("APPDATA") or os.path.expanduser("~"),
            "NCM解密还原助手", "settings.json")
        self._settings = self._load_settings()

        self.font_big = ctk.CTkFont("Microsoft YaHei UI", 20, "bold")
        self.font_sub = ctk.CTkFont("Microsoft YaHei UI", 12)
        self.font_btn = ctk.CTkFont("Microsoft YaHei UI", 13)
        self.font_small = ctk.CTkFont("Microsoft YaHei UI", 12)
        self.font_mono = ctk.CTkFont("Cascadia Mono", 13)
        self.font_readout = ctk.CTkFont("Cascadia Mono", 26, "bold")
        self.font_cap = ctk.CTkFont("Microsoft YaHei UI", 10)

        self.files: list[str] = []
        self.running = False
        self.q: queue.Queue = queue.Queue()
        self.last_out_dir = self._settings.get("out_dir", "")
        self._last_results: list = []
        self._last_inputs: list = []
        self._prog_bytes: dict = {}   # key -> (done, total)，聚合进度
        self._active: dict = {}       # key -> (name, 阶段)，状态行
        self._state_lock = threading.Lock()  # 保护上述两表：worker 线程写、UI 线程遍历
        self._n_done = 0
        self._tally = 0               # 已出终态的任务数（含未开始/取消）
        self._done_bytes = 0          # 已完成文件的字节数（跨文件累计，MB 读数用）
        self._batch_total = 0            # 启动时的批次快照，进度分母用
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._closing = False
        self._batch_snapshot: dict = {}

        self._build_header()
        self._build_files_section()
        self._build_output_section()
        self._build_convert_section()
        self._build_footer()
        self._apply_settings()
        self._setup_dnd()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll)

    # ---- 设置持久化（%APPDATA%\NCM解密还原助手\settings.json） ----

    def _load_settings(self) -> dict:
        try:
            import json
            with open(self.settings_path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _apply_settings(self):
        s = self._settings
        for key, var in (("deep", self.deep_var), ("overwrite", self.overwrite_var),
                         ("tags", self.tags_var), ("lyric", self.lyric_var),
                         ("rename", self.rename_var)):
            if isinstance(s.get(key), bool):
                var.set(s[key])
        if s.get("lyric_src") in ("官方优先（本地 lrc 兜底）", "本地 lrc 优先（官方兜底）"):
            self.lyric_src.set(s["lyric_src"])
        if s.get("out_mode") in ("folder", "src"):
            self.out_mode.set(s["out_mode"])
            self._out_seg.set("指定文件夹" if s["out_mode"] == "folder" else "NCM 所在目录")
        if s.get("jobs") in (1, 2, 3, 4):
            self.jobs_var.set(str(s["jobs"]))
        if self.last_out_dir and os.path.isdir(self.last_out_dir):
            if self.out_mode.get() == "folder":
                self.out_label.configure(text=self.last_out_dir, text_color=FG)
        else:
            self.last_out_dir = ""
        if self.out_mode.get() == "src":
            self.out_label.configure(text="各 NCM 文件所在目录", text_color=FAINT)
        self._sync_out_ui()

    def _save_settings(self):
        try:
            import json
            os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
            with open(self.settings_path, "w", encoding="utf-8") as f:
                json.dump({
                    "out_dir": self.last_out_dir, "out_mode": self.out_mode.get(),
                    "deep": self.deep_var.get(), "overwrite": self.overwrite_var.get(),
                    "tags": self.tags_var.get(), "lyric": self.lyric_var.get(),
                    "lyric_src": self.lyric_src.get(), "rename": self.rename_var.get(),
                    "jobs": int(self.jobs_var.get()),
                }, f, ensure_ascii=False, indent=1)
        except Exception:
            pass  # 设置保存失败不影响转换

    # ---- 拖拽导入（windnd 缺失时静默降级，按钮导入不受影响） ----

    def _setup_dnd(self):
        try:
            import windnd
            windnd.hook_dropfiles(self, func=self._on_drop, force_unicode=True)
        except Exception:
            pass

    def _on_drop(self, paths):
        if self.running:
            return
        try:
            ps = [p.decode("utf-8") if isinstance(p, bytes) else str(p) for p in paths]
            before = len(self.files)
            self.files = collect_ncm(self.files + ps)
            self.refresh_file_list()
            if len(self.files) == before:
                self.log_line("拖拽内容中没有 .ncm 文件（支持文件或文件夹）")
        except Exception:
            pass

    # ---- 界面搭建 ----

    def _build_header(self):
        # 卡座面板头：左标识+标题，右等宽数字读数（已完成/总数）
        deck = ctk.CTkFrame(self, fg_color=SURFACE2, corner_radius=0)
        deck.pack(fill="x")
        inner = ctk.CTkFrame(deck, fg_color="transparent")
        inner.pack(fill="x", padx=24, pady=16)
        try:
            from PIL import Image
            img = ctk.CTkImage(light_image=Image.open(res_path("app_icon.png")), size=(46, 46))
            ctk.CTkLabel(inner, image=img, text="").pack(side="left", padx=(0, 14))
        except Exception:
            logo = ctk.CTkFrame(inner, width=46, height=46, corner_radius=10,
                                fg_color=SURFACE, border_width=1, border_color=BORDER)
            logo.pack(side="left", padx=(0, 14))
            logo.pack_propagate(False)
            ctk.CTkLabel(logo, text="▣", font=("Segoe UI Symbol", 22),
                         text_color=ACCENT_INK).place(relx=.5, rely=.5, anchor="center")
        box = ctk.CTkFrame(inner, fg_color="transparent")
        box.pack(side="left")
        ctk.CTkLabel(box, text=APP_NAME, font=self.font_big, text_color=FG,
                     anchor="w").pack(anchor="w")
        ctk.CTkLabel(box, text="把 .ncm 还原为原始 FLAC / MP3 · 不转码 · 逐字节无损",
                     font=self.font_sub, text_color=MUTED, anchor="w").pack(anchor="w")
        ro = ctk.CTkFrame(inner, fg_color="transparent")
        ro.pack(side="right")
        self.readout = ctk.CTkLabel(ro, text="00 / 00", font=self.font_readout,
                                    text_color=ACCENT_INK, anchor="e")
        self.readout.pack(anchor="e")
        ctk.CTkLabel(ro, text="已完成 / 总数", font=self.font_cap,
                     text_color=FAINT, anchor="e").pack(anchor="e")

    def _card(self) -> ctk.CTkFrame:
        fr = ctk.CTkFrame(self, corner_radius=8, fg_color=SURFACE,
                          border_width=1, border_color=BORDER)
        fr.pack(fill="x", padx=24, pady=(12, 0))
        return fr

    def _ghost_btn(self, parent, text, command, width=90):
        return ctk.CTkButton(parent, text=text, width=width, height=32,
                             font=self.font_btn, corner_radius=6,
                             fg_color=SURFACE2, hover_color=RAISE,
                             border_width=1, border_color=BORDER, text_color=FG,
                             command=command)

    def _build_files_section(self):
        fr = self._card()
        row = ctk.CTkFrame(fr, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(10, 8))
        self.add_files_btn = self._ghost_btn(row, "＋ 添加文件", self.add_files, 110)
        self.add_files_btn.pack(side="left", padx=(0, 8))
        self.add_folder_btn = self._ghost_btn(row, "添加文件夹", self.add_folder, 110)
        self.add_folder_btn.pack(side="left", padx=(0, 8))
        self.clear_btn = self._ghost_btn(row, "清空", self.clear_files, 64)
        self.clear_btn.pack(side="left")
        self.count_label = ctk.CTkLabel(row, text="共 0 个文件", font=self.font_small,
                                        text_color=MUTED)
        self.count_label.pack(side="right")
        ctk.CTkLabel(row, text="支持拖拽文件/文件夹到窗口", font=self.font_cap,
                     text_color=FAINT).pack(side="right", padx=(0, 12))

        self._files_card = fr
        self.drop_hint = ctk.CTkFrame(fr, fg_color=BG, corner_radius=6,
                                      border_width=1, border_color=BORDER, height=120)
        self.drop_hint.pack(fill="x", padx=12, pady=(0, 12))
        self.drop_hint.pack_propagate(False)
        ctk.CTkLabel(self.drop_hint, text="把 .ncm 文件或文件夹拖到这里",
                     font=self.font_btn, text_color=MUTED).place(relx=.5, rely=.42, anchor="center")
        ctk.CTkLabel(self.drop_hint, text="也可以点上方按钮选择 · 自动扫描子文件夹",
                     font=self.font_cap, text_color=FAINT).place(relx=.5, rely=.60, anchor="center")
        self.file_list = ctk.CTkScrollableFrame(fr, fg_color=BG, corner_radius=6,
                                                border_width=1, border_color=BORDER, height=120,
                                                scrollbar_button_color=RAISE,
                                                scrollbar_button_hover_color=BORDER)
        self.file_list.pack(fill="x", padx=12, pady=(0, 12))
        self._file_rows = {}   # key -> chip
        self._row_subs = {}    # key -> 第二行（大小/格式/时长）标签
        self._file_meta = {}   # key -> (size_mb, fmt, duration)

    def _build_output_section(self):
        fr = self._card()
        row = ctk.CTkFrame(fr, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=10)
        ctk.CTkLabel(row, text="输出到", font=self.font_btn, text_color=MUTED).pack(
            side="left", padx=(0, 10))
        self.out_mode = ctk.StringVar(value="folder")
        self._out_seg = ctk.CTkSegmentedButton(
            row, values=["指定文件夹", "NCM 所在目录"], font=self.font_btn,
            fg_color=SURFACE2, selected_color=SURFACE, selected_hover_color=SURFACE,
            unselected_color=SURFACE2, unselected_hover_color=RAISE,
            text_color=FG, corner_radius=6, command=self._on_out_seg)
        self._out_seg.set("指定文件夹")
        self._out_seg.pack(side="left", padx=(0, 10))
        self.out_label = ctk.CTkLabel(row, text="尚未选择输出文件夹", font=self.font_mono,
                                      text_color=FAINT, anchor="w", fg_color=BG,
                                      corner_radius=6, height=32)
        self.out_label.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.pick_btn = self._ghost_btn(row, "选择", self.pick_out_dir, 76)
        self.pick_btn.pack(side="right")

    def _on_out_seg(self, value):
        if self.running:
            return
        self.out_mode.set("folder" if value == "指定文件夹" else "src")
        if self.out_mode.get() == "src":
            self.out_label.configure(text="各 NCM 文件所在目录", text_color=FAINT)
        elif self.last_out_dir:
            self.out_label.configure(text=self.last_out_dir, text_color=FG)
        else:
            self.out_label.configure(text="尚未选择输出文件夹", text_color=FAINT)
        self._sync_out_ui()

    def _checkbox(self, parent, text, var):
        return ctk.CTkCheckBox(parent, text=text, variable=var, font=self.font_small,
                               text_color=MUTED, fg_color=ACCENT, hover_color=ACCENT_HI,
                               border_color="#C9BBA5", checkmark_color=ON_ACCENT,
                               corner_radius=4, border_width=2)

    def _optionmenu(self, parent, values, var, width):
        return ctk.CTkOptionMenu(parent, values=values, variable=var, width=width,
                                 height=30, font=self.font_small, corner_radius=6,
                                 fg_color=SURFACE2, button_color=RAISE,
                                 button_hover_color=BORDER, text_color=FG,
                                 dropdown_fg_color=SURFACE, dropdown_hover_color=RAISE,
                                 dropdown_text_color=FG)

    def _build_convert_section(self):
        opt = ctk.CTkFrame(self, fg_color="transparent")
        opt.pack(fill="x", padx=26, pady=(12, 0))
        self.deep_var = ctk.BooleanVar(value=True)
        self._checkbox(opt, "深度无损校验", self.deep_var).pack(side="left")
        self.tags_var = ctk.BooleanVar(value=True)
        self._checkbox(opt, "封面与标签", self.tags_var).pack(side="left", padx=(18, 0))
        self.lyric_var = ctk.BooleanVar(value=True)
        self._checkbox(opt, "歌词", self.lyric_var).pack(side="left", padx=(18, 0))
        self.lyric_src = ctk.StringVar(value="官方优先（本地 lrc 兜底）")
        self._optionmenu(opt, ["官方优先（本地 lrc 兜底）", "本地 lrc 优先（官方兜底）"],
                         self.lyric_src, 200).pack(side="left", padx=(8, 0))
        self.rename_var = ctk.BooleanVar(value=False)
        self._checkbox(opt, "按「歌手 - 歌名」命名", self.rename_var).pack(side="left", padx=(18, 0))
        self.overwrite_var = ctk.BooleanVar(value=False)
        self._checkbox(opt, "覆盖已有文件", self.overwrite_var).pack(side="left", padx=(18, 0))
        self.jobs_var = ctk.StringVar(value="1")
        self._optionmenu(opt, ["1", "2", "3", "4"], self.jobs_var, 60).pack(side="right")
        ctk.CTkLabel(opt, text="并行", font=self.font_small, text_color=MUTED).pack(
            side="right", padx=(0, 6))

        act = ctk.CTkFrame(self, fg_color="transparent")
        act.pack(fill="x", padx=24, pady=(12, 0))
        self._start_btn = ctk.CTkButton(
            act, text="▶  开始解密", height=50, corner_radius=8,
            font=ctk.CTkFont("Microsoft YaHei UI", 16, "bold"),
            fg_color=ACCENT, hover_color=ACCENT_HI, text_color=ON_ACCENT,
            command=self.start)
        self._start_btn.pack(side="left", fill="x", expand=True)
        self._cancel_btn = ctk.CTkButton(
            act, text="取消", width=110, height=50, corner_radius=8,
            font=self.font_btn, fg_color=SURFACE2, hover_color=RAISE,
            border_width=1, border_color=BORDER, text_color=BAD,
            command=self._cancel)
        # 运行中才显示（start_btn_disabled 控制）

        prog = ctk.CTkFrame(self, fg_color="transparent")
        prog.pack(fill="x", padx=26, pady=(10, 0))
        self.status = ctk.CTkLabel(prog, text="就绪 · 等待文件", font=self.font_small,
                                   text_color=MUTED, anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        self.prog_right = ctk.CTkLabel(prog, text="", font=self.font_mono,
                                       text_color=FAINT, anchor="e")
        self.prog_right.pack(side="right")
        self._vu = ctk.CTkFrame(self, fg_color="transparent", height=12)
        self._vu.pack(fill="x", padx=26, pady=(6, 0))
        self._vu_segs = []
        for _ in range(28):
            s = ctk.CTkFrame(self._vu, fg_color=SURFACE2, corner_radius=2,
                             border_width=1, border_color=BORDER, height=10)
            s.pack(side="left", fill="x", expand=True, padx=1)
            self._vu_segs.append(s)

        logcard = self._card()
        lbar = ctk.CTkFrame(logcard, fg_color="transparent")
        lbar.pack(fill="x", padx=12, pady=(8, 6))
        ctk.CTkLabel(lbar, text="转换结果", font=self.font_small, text_color=MUTED).pack(side="left")
        self.report_btn = self._ghost_btn(lbar, "导出报告", self.export_report, 90)
        self.report_btn.configure(state="disabled", height=28)
        self.report_btn.pack(side="right")
        self.log = ctk.CTkScrollableFrame(logcard, fg_color=BG, corner_radius=6,
                                          border_width=1, border_color=BORDER, height=110,
                                          scrollbar_button_color=RAISE,
                                          scrollbar_button_hover_color=BORDER)
        self.log.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self._log_empty = ctk.CTkLabel(self.log, text="还没有转换记录 —— 添加文件后点「开始解密」。",
                                       font=self.font_small, text_color=FAINT)
        self._log_empty.pack(pady=16)

    def _set_vu(self, frac):
        lit = round(max(0.0, min(1.0, frac)) * len(self._vu_segs))
        for i, s in enumerate(self._vu_segs):
            if i < lit:
                s.configure(fg_color="#C87910" if i >= len(self._vu_segs) - 4 else ACCENT,
                            border_color="#C87910" if i >= len(self._vu_segs) - 4 else ACCENT)
            else:
                s.configure(fg_color=SURFACE2, border_color="#D9CBB2")

    def _build_footer(self):
        ctk.CTkLabel(self, text="仅供个人已下载文件的本地备份 · 音频全程本地处理不上传 · "
                                "歌词匹配仅向网易接口发送歌曲 ID",
                     font=self.font_cap, text_color=FAINT).pack(pady=(8, 12))

    def _cancel(self):
        if not self.running:
            return
        self._cancel_event.set()
        self._cancel_btn.configure(state="disabled", text="正在取消…")
        self.status.configure(text="正在取消：停止补充新任务，等待在途任务收尾…")

    # ---- 交互 ----

    def log_line(self, text: str, level="info"):
        if self._log_empty is not None:
            self._log_empty.destroy()
            self._log_empty = None
        # 长会话行数上限：新增后保留最多 400 条，避免控件无限增长拖慢界面
        kids = self.log.winfo_children()
        excess = len(kids) - 399
        if excess > 0:
            for w in kids[:excess]:
                w.destroy()
        row = ctk.CTkFrame(self.log, fg_color="transparent")
        row.pack(fill="x", pady=2, padx=4)
        if level in ("ok", "warn", "bad"):
            color = {"ok": OK, "warn": WARN, "bad": BAD}[level]
            il = ctk.CTkLabel(row, text="", width=16, height=16)
            im = _icon({"ok": "ok", "warn": "warn", "bad": "bad"}[level], color, 15)
            if im is not None:
                il.configure(image=ctk.CTkImage(light_image=im, size=(15, 15)))
            il.pack(side="left", padx=(2, 8), pady=(2, 0))
        tx = ctk.CTkLabel(row, text=text, font=self.font_small,
                          text_color=FG if level != "info" else MUTED,
                          anchor="w", justify="left", wraplength=820)
        tx.pack(side="left", fill="x", expand=True)
        self.log._parent_canvas.yview_moveto(1.0)

    def refresh_file_list(self):
        if self.running:
            return  # 运行中禁止重建当前批次（行映射必须稳定）
        for w in self.file_list.winfo_children():
            w.destroy()
        self._file_rows = {}
        self._row_subs = {}
        if self.files:
            self.drop_hint.pack_forget()
            self.file_list.pack(fill="x", padx=12, pady=(0, 12))
        else:
            self.file_list.pack_forget()
            self.drop_hint.pack(fill="x", padx=12, pady=(0, 12))
        for f in self.files:
            self._file_row(f)
        # 键 -> 当前文件真实路径：始终由当前列表重建，不沿用上一批快照
        self._path_by_key = {path_key(f): f for f in self.files}
        self.count_label.configure(text=f"共 {len(self.files)} 个文件")
        if not self.running:
            self._set_readout(0, len(self.files))

    def _row_sub_text(self, path):
        """按文件行对应的真实路径取大小。绝不依赖上一批的 _path_by_key 快照。"""
        if not isinstance(path, str) or not path:
            return "—"
        meta = self._file_meta.get(path_key(path))
        if meta:
            return f"{meta[0]:.1f} MB · {meta[1]}" + (f" · {meta[2]}" if meta[2] else "")
        try:
            return f"{os.path.getsize(path) / 1048576:.1f} MB · NCM"
        except OSError:
            return "文件不可读（可能已被移动或删除）"

    def _file_row(self, path):
        key = path_key(path)
        row = ctk.CTkFrame(self.file_list, fg_color="transparent")
        row.pack(fill="x", pady=2)
        ic = ctk.CTkLabel(row, text="", width=30, height=30, corner_radius=7,
                          fg_color=SURFACE2, border_width=1, border_color=BORDER)
        im = _icon("note", MUTED, 15)
        if im is not None:
            ic.configure(image=ctk.CTkImage(light_image=im, size=(15, 15)))
        ic.pack(side="left", padx=(4, 10))
        nm = ctk.CTkFrame(row, fg_color="transparent")
        nm.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(nm, text=os.path.basename(path), font=self.font_btn,
                     text_color=FG, anchor="w").pack(anchor="w")
        sub = ctk.CTkLabel(nm, text=self._row_sub_text(path), font=self.font_cap,
                           text_color=FAINT, anchor="w")
        sub.pack(anchor="w")
        chip = ctk.CTkLabel(row, text="待转换", font=self.font_cap, text_color=MUTED,
                            fg_color=SURFACE2, corner_radius=4, width=64, height=22)
        chip.pack(side="right", padx=(8, 4))
        xb = ctk.CTkButton(row, text="", width=26, height=26, corner_radius=6,
                           fg_color="transparent", hover_color=RAISE,
                           command=lambda p=path: self._remove_file(p))
        xi = _icon("x", FAINT, 12)
        if xi is not None:
            xb.configure(image=ctk.CTkImage(light_image=xi, size=(12, 12)))
        xb.pack(side="right")
        self._file_rows[key] = chip
        self._row_subs[key] = sub

    def _remove_file(self, path):
        if self.running:
            return
        key = path_key(path)
        self.files = [f for f in self.files if path_key(f) != key]
        self._file_meta.pop(key, None)
        self.refresh_file_list()

    def _set_chip(self, key, text, color):
        chip = self._file_rows.get(key)
        if chip is not None:
            chip.configure(text=text, text_color=color)

    def add_files(self):
        if self.running:
            return
        ps = filedialog.askopenfilenames(
            title="选择 NCM 文件",
            filetypes=[("NCM 文件", "*.ncm"), ("所有文件", "*.*")])
        if ps:
            self.files = collect_ncm(self.files + list(ps))
            self.refresh_file_list()

    def add_folder(self):
        if self.running:
            return
        d = filedialog.askdirectory(title="选择包含 NCM 文件的文件夹")
        if d:
            n_before = len(self.files)
            self.files = collect_ncm(self.files + [d])
            self.refresh_file_list()
            found = len(self.files) - n_before
            if found == 0:
                messagebox.showinfo("提示", "该文件夹（含子文件夹）中未找到 .ncm 文件。")

    def clear_files(self):
        if self.running:
            return
        self.files = []
        self._file_meta.clear()
        self.refresh_file_list()

    def pick_out_dir(self):
        if self.running:
            return
        d = filedialog.askdirectory(title="选择输出文件夹")
        if d:
            self.last_out_dir = d
            self.out_label.configure(text=d, text_color=FG)
        self._sync_out_ui()

    def _sync_out_ui(self):
        on = self.out_mode.get() == "folder"
        self.pick_btn.configure(state="normal" if on and not self.running else "disabled")

    def _set_readout(self, done, total):
        self.readout.configure(text=f"{done:02d} / {total:02d}")

    def _set_batch_controls(self, busy: bool):
        state = "disabled" if busy else "normal"
        for b in (self.add_files_btn, self.add_folder_btn, self.clear_btn, self.pick_btn):
            b.configure(state=state)
        if not busy:
            self._sync_out_ui()

    def start(self):
        if self.running:
            return
        if not self.files:
            messagebox.showwarning("提示", "请先添加要解密的 NCM 文件。")
            return
        out_mode = self.out_mode.get()
        out_dir = self.last_out_dir
        if out_mode == "folder" and not out_dir:
            messagebox.showwarning("提示", "请先选择输出文件夹。")
            return
        # 冻结本批输入与设置：运行中界面上的任何改动都不影响这一批
        files = list(self.files)
        snapshot = {
            "files": files,
            "out_mode": out_mode,
            "out_dir": out_dir,
            "deep": self.deep_var.get(),
            "overwrite": self.overwrite_var.get(),
            "tags": self.tags_var.get(),
            "lyric": self.lyric_var.get(),
            "local_first": self.lyric_src.get().startswith("本地"),
            "rename": self.rename_var.get(),
            "jobs": max(1, int(self.jobs_var.get())),
        }
        self._batch_snapshot = snapshot
        self._path_by_key = {path_key(p): p for p in files}
        self.running = True
        self._closing = False
        self.start_btn_disabled(True)
        self._set_batch_controls(True)
        self._set_vu(0)
        self._batch_total = len(files)
        for p in files:
            self._set_chip(path_key(p), "排队", MUTED)
        self._set_readout(0, self._batch_total)
        self.prog_right.configure(text="")
        self._last_inputs = files
        self._last_results = []
        with self._state_lock:
            self._prog_bytes = {}
            self._active = {}
        self._n_done = 0
        self._done_bytes = 0
        self.report_btn.configure(state="disabled")
        self._cancel_event.clear()
        self._cancel_btn.configure(state="normal", text="取消")
        self._save_settings()
        self._worker_thread = threading.Thread(target=self._worker, args=(snapshot,),
                                               daemon=True)
        self._worker_thread.start()

    def start_btn_disabled(self, off: bool):
        if off:
            self._start_btn.configure(state="disabled", text="正在转换…",
                                      fg_color=SURFACE2, text_color_disabled=MUTED)
            self._cancel_btn.pack(side="right", padx=(10, 0))
        else:
            self._start_btn.configure(state="normal", text="▶  开始解密",
                                      fg_color=ACCENT, hover_color=ACCENT_HI,
                                      text_color=ON_ACCENT, text_color_disabled=ON_ACCENT)
            self._cancel_btn.pack_forget()

    def _worker(self, snap):
        files = snap["files"]
        out_mode = snap["out_mode"]
        out_dir = snap["out_dir"]
        deep = snap["deep"]
        overwrite = snap["overwrite"]
        embed_tags = snap["tags"]
        embed_lyric = snap["lyric"]
        local_first = snap["local_first"]
        rename = snap["rename"]
        jobs = snap["jobs"]

        t0 = time.time()
        total = len(files)
        protected = list(files)
        registry = TargetRegistry()
        self.q.put(("log", f"—— 开始转换，共 {total} 个文件"
                           + (f"，并行 {jobs}" if jobs > 1 else "") + " ——"))
        n_ok = 0

        def do_one(p):
            key = path_key(p)
            target = out_dir if out_mode == "folder" else os.path.dirname(os.path.abspath(p))
            name = os.path.basename(p)

            def prog(done, tot, key=key):
                with self._state_lock:
                    self._prog_bytes[key] = (done, tot)
                self.q.put(("agg",))

            def stage_cb(s, key=key, name=name):
                with self._state_lock:
                    self._active[key] = (name, s)
                self.q.put(("agg",))

            with self._state_lock:
                self._active[key] = (name, "排队/解析")
            self.q.put(("agg",))
            try:
                return convert(p, target, overwrite=overwrite, deep_check=deep,
                               embed_tags=embed_tags, embed_lyric=embed_lyric,
                               local_lyric_first=local_first, rename_by_meta=rename,
                               cancel_check=self._cancel_event.is_set, progress=prog,
                               stage=stage_cb, protected_inputs=protected,
                               registry=registry)
            finally:
                with self._state_lock:
                    self._active.pop(key, None)
                    self._prog_bytes.pop(key, None)
                self.q.put(("agg",))

        def log_result(idx, p, r):
            nonlocal n_ok
            key = path_key(p)
            if r.status == "not_started":
                self.q.put(("chip", key, "未开始", MUTED))
                self.q.put(("log", f"[{idx + 1}/{total}] {os.path.basename(p)}  未开始（已取消）",
                            "warn"))
                return
            if r.cancelled:
                self.q.put(("chip", key, "已取消", WARN))
                self.q.put(("log", f"[{idx + 1}/{total}] {os.path.basename(p)}  已取消",
                            "warn"))
                return
            if r.ok:
                n_ok += 1
                detail = []
                if r.duration:
                    detail.append(r.duration)
                if r.struct_ok:
                    detail.append(r.struct_detail)
                if r.meta_status and r.meta_status != "无元数据可写入":
                    detail.append(r.meta_status)
                if r.lyric_status:
                    detail.append(r.lyric_status)
                detail.append(describe_check(r))
                if r.warning:
                    detail.append("⚠ " + r.warning)
                self.q.put(("log",
                            f"[{idx + 1}/{total}] {r.title} — {r.artist}"
                            f" → {os.path.basename(r.dst)}"
                            + (f"  ({r.album}, " if r.album else "  (")
                            + ", ".join(detail) + ")",
                            "warn" if r.status == "warning" else "ok"))
                if r.verified:
                    self.q.put(("chip", key, "无损 ✓", OK))
                elif r.status == "warning":
                    self.q.put(("chip", key, "警告 ⚠", WARN))
                else:
                    self.q.put(("chip", key, "完成 ✓", OK))
                self.q.put(("filemeta", key, r.size / 1048576, r.fmt.upper(), r.duration))
            else:
                self.q.put(("log", f"[{idx + 1}/{total}] {os.path.basename(p)}  失败：{r.error}",
                            "bad"))
                self.q.put(("chip", key, "失败", BAD))

        def on_result(idx, p, r):
            log_result(idx, p, r)
            self.q.put(("result", r))
            with self._state_lock:
                self._tally += 1
                done_n = self._tally
            self.q.put(("tally", done_n))
            self.q.put(("agg",))

        def on_skip(idx, p, r):
            log_result(idx, p, r)
            self.q.put(("result", r))
            with self._state_lock:
                self._tally += 1
                done_n = self._tally
            self.q.put(("tally", done_n))

        with self._state_lock:
            self._tally = 0
        results = run_batch(files, jobs, do_one, cancel_check=self._cancel_event.is_set,
                            on_result=on_result, on_skip=on_skip)
        self.q.put(("results_all", results))
        self.q.put(("done", n_ok, total, time.time() - t0))

    def _refresh_agg(self):
        """聚合进度：已完成文件数 + 在转文件的字节分数；状态行列出活跃文件与阶段。"""
        if not self.running:
            return
        with self._state_lock:  # worker 线程可能同时增删，遍历必须持锁
            frac = sum(d / t for d, t in self._prog_bytes.values() if t)
            active = list(self._active.items())
            live_bytes = sum(d for d, _ in self._prog_bytes.values())
        overall = (self._n_done + frac) / max(1, self._batch_total)
        self._set_vu(overall)
        self._set_readout(self._n_done, self._batch_total)
        for key, (nm, st) in active:
            self._set_chip(key, st, ACCENT_INK)
        self.prog_right.configure(
            text=f"{(self._done_bytes + live_bytes) / 1048576:.1f} MB")
        if active:
            parts = [f"{name}·{s}" for name, s in active[:2]]
            more = len(active) - len(parts)
            self.status.configure(
                text=f"已完成 {self._n_done}/{self._batch_total} · "
                     + "；".join(parts) + (f"；另 {more} 个在转" if more > 0 else ""))

    def _first_success_dir(self):
        for r in self._last_results:
            if r.ok and r.dst:
                return os.path.dirname(os.path.abspath(r.dst))
        return ""

    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                try:
                    kind = item[0]
                    if kind == "log":
                        self.log_line(item[1], item[2] if len(item) > 2 else "info")
                    elif kind == "agg":
                        self._refresh_agg()
                    elif kind == "tally":
                        self._n_done = item[1]
                    elif kind == "result":
                        r = item[1]
                        self._last_results.append(r)
                        if r.ok and r.size:
                            self._done_bytes += r.size
                    elif kind == "results_all":
                        self._last_results = list(item[1])
                    elif kind == "chip":
                        _, key, text, lvl = item
                        self._set_chip(key, text,
                                       {"ok": OK, "warn": WARN, "bad": BAD}.get(lvl, MUTED))
                    elif kind == "filemeta":
                        _, key, mb, fmt, dur = item
                        self._file_meta[key] = (mb, fmt, dur)
                        lbl = self._row_subs.get(key)
                        if lbl is not None:
                            path = (self._path_by_key.get(key)
                                    or next((f for f in self.files
                                             if path_key(f) == key), key))
                            lbl.configure(text=self._row_sub_text(path))
                    elif kind == "done":
                        self._handle_done(*item[1:])
                except Exception:
                    import traceback as _tb
                    _cprint("UI 消息处理异常：\n" + _tb.format_exc())
        except queue.Empty:
            pass
        finally:
            if not self._closing:
                self.after(80, self._poll)

    def _handle_done(self, n_ok, total, secs):
        cancelled = self._cancel_event.is_set()
        self.running = False
        self.start_btn_disabled(False)
        self._set_batch_controls(False)
        if self._last_results:
            self.report_btn.configure(state="normal")
        if self._closing:
            return  # 正在退出：不再弹任何对话框，交给 _await_close 销毁窗口
        if cancelled:
            n_started = sum(1 for r in self._last_results if not r.cancelled)
            self._set_vu(self._n_done / max(1, total))
            self._set_readout(n_ok, total)
            self.prog_right.configure(text=f"已取消 · {secs:.1f}s")
            self.status.configure(
                text=f"已取消 · 成功 {n_ok} · 未完成 {total - n_ok}")
            self.log_line(f"—— 已取消：成功 {n_ok}，未完成 {total - n_ok}"
                          f"（已开始的 {n_started} 项已收尾）——", "warn")
            return
        self._set_vu(1)
        self._set_readout(n_ok, total)
        self.prog_right.configure(text=f"耗时 {secs:.1f}s")
        self.status.configure(text=f"完成 · 成功 {n_ok} / 失败 {total - n_ok}")
        self.log_line(f"—— 全部完成：成功 {n_ok}，失败 {total - n_ok}，"
                      f"耗时 {secs:.1f} 秒 ——")
        first_dir = self._first_success_dir()
        if first_dir:
            out_desc = ("你选择的输出文件夹。" if self._batch_snapshot.get("out_mode") == "folder"
                        else "各 NCM 所在目录。")
            if messagebox.askyesno("完成", f"成功 {n_ok} 个，失败 {total - n_ok} 个。\n"
                                           f"输出到{out_desc}\n是否打开输出所在文件夹？"):
                try:
                    os.startfile(first_dir)
                except Exception:
                    pass
        elif total:
            messagebox.showerror("失败", "全部转换失败，请查看日志中的错误信息。")

    def export_report(self):
        if not self._last_results:
            return
        p = filedialog.asksaveasfilename(
            title="导出转换报告", defaultextension=".csv",
            initialfile=time.strftime("NCM转换报告_%Y%m%d_%H%M%S.csv"),
            filetypes=[("CSV 报告", "*.csv")])
        if not p:
            return
        try:
            write_report(p, self._last_results, protected_paths=self._last_inputs)
            self.log_line(f"报告已导出：{p}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _on_close(self):
        if self.running:
            if self._closing:
                return
            ok = messagebox.askyesno(
                "确认退出",
                "正在转换中，退出将中止剩余任务（只清理本任务自己的临时文件）。\n确定退出吗？")
            if not ok:
                return
            # 不在 Tk 主线程 join：触发取消后禁用按钮，用 after 轮询收尾
            self._closing = True
            self._cancel_event.set()
            self._start_btn.configure(state="disabled", text="正在退出…")
            self._cancel_btn.configure(state="disabled", text="正在取消…")
            self._set_batch_controls(True)
            self.status.configure(text="正在取消并等待在途任务收尾…")
            self.after(120, self._await_close)
            return
        self._save_settings()
        self.destroy()

    def _await_close(self):
        t = self._worker_thread
        if t is not None and t.is_alive():
            self.after(120, self._await_close)
            return
        self._save_settings()
        self.destroy()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "cli":
        sys.exit(run_cli(sys.argv[2:]))
    app = App()
    if "--smoke" in sys.argv:
        app.after(2500, app.destroy)
        app.mainloop()
        _cprint("SMOKE OK")
        sys.exit(0)
    app.mainloop()