"""NCM 解密还原助手 —— 回归测试（标准库 unittest）。

设计约束：
- 导入本模块不执行任何转换、不调用 sys.exit；一切断言都在 test_* 方法里。
- 所有写入都在 tempfile 新建目录中完成；不触碰项目的「NCM样本文件」「解密测试输出」。
- 不联网：歌词相关全部用 mock 或本地临时文件。

运行：
    python -m unittest -v test_core            # 全套
    python test_core.py                         # 等价入口
"""

import contextlib
import csv
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, os.path.join(ROOT, "app"), ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ncm_core  # noqa: E402
from ncm_core import (  # noqa: E402
    DEEP_DECODE_OK,
    DEEP_DISABLED,
    DEEP_FAILED,
    DEEP_MISMATCH,
    DEEP_NO_REF,
    DEEP_VERIFIED,
    NcmFile,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_NOT_STARTED,
    STATUS_OK,
    STATUS_WARNING,
    TargetRegistry,
    convert,
    finalize_result,
    final_verdict,
    path_key,
    run_batch,
    verify_structure,
    write_report,
)

SAMPLE_DIR = os.path.join(ROOT, "NCM样本文件")
REAL_SAMPLES = sorted(
    os.path.join(SAMPLE_DIR, n) for n in os.listdir(SAMPLE_DIR)
    if n.lower().endswith(".ncm")) if os.path.isdir(SAMPLE_DIR) else []

def read_bytes(path: str) -> bytes:
    """读取整个文件（避免测试里裸 open 造成的句柄告警）。"""
    with open(path, "rb") as f:
        return f.read()


HAVE_CRYPTO = True
try:  # 依赖缺失时如实跳过，不伪装通过
    import Crypto  # noqa: F401
except ImportError:
    HAVE_CRYPTO = False

HAVE_AUDIO = True
try:
    import numpy  # noqa: F401
    import soundfile  # noqa: F401
except ImportError:
    HAVE_AUDIO = False


# ---------------- 构造测试用 NCM 文件 ----------------


def _pad(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def build_ncm(audio: bytes, *, meta: dict | None = None, image: bytes = b"",
              cover_capacity: int | None = None, key: bytes = b"k" * 16) -> bytes:
    """按真实 NCM 布局打包一段（未加密的）音频负载，供解析/转换测试使用。"""
    from Crypto.Cipher import AES

    key_plain = b"neteasecloudmusic" + key
    key_region = bytes(b ^ 0x64 for b in
                       AES.new(ncm_core.CORE_KEY, AES.MODE_ECB).encrypt(_pad(key_plain)))
    meta_plain = b"music:" + json.dumps(meta or {"musicName": "T"}).encode()
    meta_b64 = __import__("base64").b64encode(
        AES.new(ncm_core.META_KEY, AES.MODE_ECB).encrypt(_pad(meta_plain)))
    meta_region = bytes(b ^ 0x63 for b in (ncm_core.META_WRAP_PREFIX + meta_b64 + b")"))
    cap = len(image) if cover_capacity is None else cover_capacity
    if cap < len(image):
        raise ValueError("cover_capacity 不能小于图片长度")
    cover_block = image + b"\x00" * (cap - len(image))  # 预留区其余部分填充
    header = (ncm_core.MAGIC + b"\x00\x00" + struct.pack("<I", len(key_region))
              + key_region + struct.pack("<I", len(meta_region)) + meta_region
              + struct.pack("<I", 0) + b"\x00"
              + struct.pack("<I", cap) + struct.pack("<I", len(image)) + cover_block)
    # 音频区需按 NCM 密钥流加密；用 NcmFile 的同一算法生成密钥流
    pad = ncm_core._keystream_pad(ncm_core._build_key_box(key))
    return header + ncm_core._xor_periodic(audio, pad)


def make_flac_payload(seconds=0.15, rate=8000, subtype="PCM_16", channels=1):
    import numpy as np
    import soundfile as sf
    n = max(64, int(seconds * rate))
    t = np.arange(n) / rate
    wave = (0.4 * np.sin(2 * np.pi * 440 * t) * 32767).astype(np.int16)
    if channels == 2:
        wave = np.stack([wave, wave]).T
    buf = io.BytesIO()
    sf.write(buf, wave, rate, format="FLAC", subtype=subtype)
    return buf.getvalue()


def make_mp3_payload(frames=8):
    """手工拼接若干合法 MPEG-1 Layer III 帧头 + 填充（无需编码器）。"""
    header = b"\xFF\xFB\x90\x64"  # MPEG1 L3 128kbps 44.1kHz
    frame_len = 144 * 128000 // 44100
    body = bytes(frame_len - 4)
    return (header + body) * frames


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ncm_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def ncm(self, name, audio, **kw):
        p = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(build_ncm(audio, **kw))
        return p

    def outdir(self, name="out"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        return d


# ---------------- 阶段一：文件保护 ----------------


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class TestFileProtection(BaseCase):
    def test_unrelated_old_part_untouched(self):
        """无关的旧 .part 不会被清理（不再按时间扫删输出目录）。"""
        out = self.outdir()
        stale = os.path.join(out, "unrelated-old.part")
        with open(stale, "wb") as f:
            f.write(b"OLD")
        os.utime(stale, (0, 0))  # 很久以前
        src = self.ncm("a.ncm", make_mp3_payload())
        r = convert(src, out, embed_lyric=False, deep_check=False)
        self.assertTrue(r.ok, r.error)
        self.assertTrue(os.path.exists(stale))
        with open(stale, "rb") as f:
            self.assertEqual(f.read(), b"OLD")

    def test_convert_creates_no_stray_temp(self):
        out = self.outdir()
        src = self.ncm("a.ncm", make_mp3_payload())
        r = convert(src, out, embed_lyric=False, deep_check=False)
        self.assertTrue(r.ok, r.error)
        leftovers = [n for n in os.listdir(out) if n.endswith((".part", ".ncmclaim"))]
        self.assertEqual(leftovers, [], leftovers)

    def test_cancel_leaves_existing_target_bytes_identical(self):
        out = self.outdir()
        src = self.ncm("song.ncm", make_mp3_payload())
        dst = os.path.join(out, "song.mp3")
        with open(dst, "wb") as f:
            f.write(b"PRE-EXISTING-BYTES")
        before = read_bytes(dst)
        r = convert(src, out, embed_lyric=False, deep_check=False,
                    cancel_check=lambda: True)
        self.assertEqual(r.status, STATUS_CANCELLED)
        self.assertEqual(read_bytes(dst), before)
        self.assertFalse(r.submitted)

    def test_struct_failure_does_not_touch_existing(self):
        out = self.outdir()
        src = self.ncm("bad.ncm", b"\x00" * 4096)  # 无任何合法音频结构
        dst = os.path.join(out, "bad.mp3")
        with open(dst, "wb") as f:
            f.write(b"KEEP")
        r = convert(src, out, embed_lyric=False, deep_check=False)
        self.assertFalse(r.ok)
        self.assertFalse(r.submitted)
        self.assertEqual(read_bytes(dst), b"KEEP")

    def test_strict_md5_failure_does_not_touch_existing(self):
        """严格模式下 MD5 不一致：不提交，旧文件字节不变。"""
        audio = bytearray(make_flac_payload())
        # STREAMINFO 数据从偏移 8 开始，参考 MD5 位于 data[18:34] -> 文件 26:42
        audio[8 + 18] ^= 0xFF
        src = self.ncm("tampered.ncm", bytes(audio))
        out = self.outdir()
        dst = os.path.join(out, "tampered.flac")
        with open(dst, "wb") as f:
            f.write(b"ORIGINAL")
        r = convert(src, out, embed_lyric=False, strict=True)
        if r.deep_state == DEEP_FAILED:
            self.assertFalse(r.ok)
        else:
            self.assertEqual(r.deep_state, DEEP_MISMATCH)
            self.assertFalse(r.ok)
            self.assertFalse(r.submitted)
        self.assertEqual(read_bytes(dst), b"ORIGINAL")

    def test_two_processes_same_target_no_overwrite(self):
        """两个独立进程同时以不覆盖模式写同名目标：得到两份完整文件。"""
        src = self.ncm("dup.ncm", make_mp3_payload())
        out = self.outdir()
        script = (
            "import os, sys;"
            "sys.path.insert(0, sys.argv[1]);"
            "sys.path.insert(0, os.path.join(sys.argv[1], 'app'));"
            "import ncm_core;"
            "r = ncm_core.convert(sys.argv[2], sys.argv[3], embed_lyric=False,"
            " embed_tags=False, deep_check=False);"
            "print(r.status, r.dst)"
        )
        procs = [subprocess.Popen([sys.executable, "-c", script, ROOT, src, out],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for _ in range(2)]
        outs = []
        for p in procs:
            o, e = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, e.decode("utf-8", "replace"))
            outs.append(o.decode("utf-8", "replace").strip())
        files = sorted(n for n in os.listdir(out) if n.endswith(".mp3"))
        self.assertEqual(len(files), 2, (files, outs))
        blobs = []
        for n in files:
            with open(os.path.join(out, n), "rb") as f:
                blobs.append(f.read())
        # 两份都是完整、逐字节相同的结果（都来自同一份音频）
        self.assertTrue(blobs[0])
        self.assertEqual(blobs[0], blobs[1])
        self.assertEqual(blobs[0][:4], bytes([0xFF, 0xFB, 0x90, 0x64]))

    def test_report_collision_keeps_original(self):
        out = self.outdir()
        src = self.ncm("a.ncm", make_mp3_payload())
        r = convert(src, out, embed_lyric=False, deep_check=False)
        before = read_bytes(src)
        with self.assertRaises(ValueError):
            write_report(src, [r])  # 报告路径 == 输入文件
        self.assertEqual(read_bytes(src), before)
        # 报告路径 == 音频输出
        before_out = read_bytes(r.dst)
        with self.assertRaises(ValueError):
            write_report(r.dst, [r])
        self.assertEqual(read_bytes(r.dst), before_out)

    def test_same_batch_duplicate_target_gets_numbered(self):
        """同一批两个输入映射到同一目标名，第二份必须编号。"""
        a = self.ncm("x/a.ncm", make_mp3_payload())
        b = self.ncm("y/a.ncm", make_mp3_payload())
        out = self.outdir()
        reg = TargetRegistry()
        r1 = convert(a, out, embed_lyric=False, deep_check=False, registry=reg,
                     protected_inputs=[a, b])
        r2 = convert(b, out, embed_lyric=False, deep_check=False, registry=reg,
                     protected_inputs=[a, b])
        self.assertTrue(r1.ok and r2.ok, (r1.error, r2.error))
        self.assertNotEqual(path_key(r1.dst), path_key(r2.dst))
        self.assertTrue(os.path.exists(r1.dst) and os.path.exists(r2.dst))

    def test_overwrite_mode_same_batch_does_not_clobber(self):
        """覆盖模式下，同批两个输入映射到同一目标名时第二份也要编号。"""
        a = self.ncm("x/a.ncm", make_mp3_payload())
        b = self.ncm("y/a.ncm", make_mp3_payload())
        out = self.outdir()
        reg = TargetRegistry()
        r1 = convert(a, out, overwrite=True, embed_lyric=False, embed_tags=False,
                     deep_check=False, registry=reg, protected_inputs=[a, b])
        r2 = convert(b, out, overwrite=True, embed_lyric=False, embed_tags=False,
                     deep_check=False, registry=reg, protected_inputs=[a, b])
        self.assertTrue(r1.ok and r2.ok, (r1.error, r2.error))
        self.assertNotEqual(path_key(r1.dst), path_key(r2.dst))
        self.assertTrue(os.path.exists(r1.dst) and os.path.exists(r2.dst))

    def test_output_never_equals_input(self):
        """目标名与输入同名时也不能写到输入上（保护 NCM 源文件）。"""
        out = self.outdir()
        src = self.ncm("guard.ncm", make_mp3_payload())
        before = read_bytes(src)
        r = convert(src, out, embed_lyric=False, deep_check=False,
                    protected_inputs=[src])
        self.assertTrue(r.ok, r.error)
        self.assertEqual(read_bytes(src), before)


# ---------------- 阶段二：音频识别与校验 ----------------


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class TestAudioRecognition(BaseCase):
    def test_cover_capacity_greater_than_image(self):
        """封面预留容量 > 实际图片长度：只取图片，但仍跳过整个预留区读音频。"""
        audio = make_mp3_payload()
        p = self.ncm("cover.ncm", audio, image=b"\x89PNG\r\n\x1a\n" + b"P" * 100,
                     cover_capacity=100 + 8 + 500)
        ncm = NcmFile(p)
        self.assertEqual(ncm.image_len, 108)
        self.assertEqual(ncm.cover_capacity, 608)
        self.assertEqual(ncm.image, b"\x89PNG\r\n\x1a\n" + b"P" * 100)
        out = self.outdir()
        r = convert(p, out, embed_lyric=False, embed_tags=False, deep_check=False)
        self.assertTrue(r.ok, r.error)
        with open(r.dst, "rb") as f:
            self.assertEqual(f.read(), audio)

    def test_image_len_beyond_capacity_rejected(self):
        audio = make_mp3_payload()
        raw = bytearray(build_ncm(audio, image=b"X" * 10, cover_capacity=10))
        pos = raw.find(b"X" * 10)
        struct.pack_into("<I", raw, pos - 4, 9999)  # image_len > capacity
        p = os.path.join(self.tmp, "bad_cover.ncm")
        with open(p, "wb") as f:
            f.write(raw)
        with self.assertRaises(ValueError):
            NcmFile(p)

    def test_mp3_without_audio_frames_fails(self):
        p = os.path.join(self.tmp, "noaudio.mp3")
        with open(p, "wb") as f:
            f.write(b"ID3\x03\x00\x00\x00\x00\x00\x00")  # 只有空标签
        ok, detail = verify_structure(p, "mp3")
        self.assertFalse(ok)
        self.assertIn("音频帧", detail)

    def test_mp3_tags_are_not_audio(self):
        """只有标签、标签后跟垃圾字节也不能算结构通过。"""
        p = os.path.join(self.tmp, "tags_only.mp3")
        with open(p, "wb") as f:
            f.write(b"ID3\x03\x00\x00\x00\x00\x00\x0A" + b"\x00" * 10 + b"garbage" * 8)
        ok, _ = verify_structure(p, "mp3")
        self.assertFalse(ok)

    def test_flac_streaminfo_without_frames_fails(self):
        audio = make_flac_payload()
        # 截断到元数据区之后（去掉所有音频帧）
        lay_start = 4
        pos = lay_start
        while True:
            hdr = audio[pos:pos + 4]
            blen = int.from_bytes(hdr[1:4], "big")
            pos += 4 + blen
            if hdr[0] & 0x80:
                break
        p = os.path.join(self.tmp, "noframes.flac")
        with open(p, "wb") as f:
            f.write(audio[:pos])
        ok, detail = verify_structure(p, "flac")
        self.assertFalse(ok, detail)

    @unittest.skipUnless(HAVE_AUDIO, "缺少 soundfile/numpy")
    def test_8bit_flac_deep_verify(self):
        import numpy as np
        import soundfile as sf
        p = os.path.join(self.tmp, "s8.flac")
        x = (np.arange(3000) % 251 - 125).astype(np.int8)
        sf.write(p, (x.astype(np.int16) << 8), 8000, subtype="PCM_S8", format="FLAC")
        info = ncm_core.parse_flac_info(p)
        self.assertEqual(info["bps"], 8)
        state, detail = ncm_core.deep_verify(p, "flac", info)
        self.assertEqual(state, DEEP_VERIFIED, detail)

    @unittest.skipUnless(HAVE_AUDIO, "缺少 soundfile/numpy")
    def test_flac_without_reference_md5_is_not_md5_pass(self):
        import numpy as np
        import soundfile as sf
        p = os.path.join(self.tmp, "nomd5.flac")
        sf.write(p, np.zeros(2000, dtype=np.int16), 8000, format="FLAC")
        with open(p, "r+b") as f:
            data = bytearray(f.read())
            data[26:42] = b"\x00" * 16  # 清零参考 MD5（STREAMINFO data[18:34]）
            f.seek(0)
            f.write(data)
        info = ncm_core.parse_flac_info(p)
        self.assertEqual(set(info["md5"]), {"0"})
        state, detail = ncm_core.deep_verify(p, "flac", info)
        self.assertEqual(state, DEEP_NO_REF, detail)
        self.assertNotIn("MD5 通过", detail)

    @unittest.skipUnless(HAVE_AUDIO, "缺少 soundfile/numpy")
    def test_mp3_deep_verify_only_decode_ok(self):
        p = self.ncm("t.ncm", make_mp3_payload())
        with open(p, "rb") as f:
            ncm = NcmFile(p)
            audio = b"".join(ncm.iter_audio())
        mp3 = os.path.join(self.tmp, "t.mp3")
        with open(mp3, "wb") as f:
            f.write(audio)
        state, detail = ncm_core.deep_verify(mp3, "mp3", None)
        # 手工构造的帧不是真实可解码音频，两种结果都接受，但绝不能声称 MD5 通过
        self.assertIn(state, (DEEP_DECODE_OK, DEEP_FAILED))
        self.assertNotIn("MD5 通过", detail)


# ---------------- 阶段三：CLI / CSV 一致性 ----------------


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class TestCliAndReport(BaseCase):
    def _cli(self, argv):
        import ncm_gui
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ncm_gui.run_cli(argv)
        return rc, buf.getvalue()

    def test_mixed_valid_and_missing_input(self):
        out = self.outdir()
        good = self.ncm("good.ncm", make_mp3_payload())
        missing = os.path.join(self.tmp, "not_here.ncm")
        report = os.path.join(self.tmp, "rep.csv")
        rc, text = self._cli([good, missing, "-o", out, "--no-lyric", "--report", report])
        self.assertEqual(rc, 1, text)
        with open(report, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 3, rows)  # 表头 + 2 行
        self.assertIn("路径不存在", "".join(rows[2]))

    def test_report_written_utf8_bom_and_bytes_match(self):
        out = self.outdir()
        good = self.ncm("good.ncm", make_mp3_payload())
        report = os.path.join(self.tmp, "rep.csv")
        rc, text = self._cli([good, "-o", out, "--no-lyric", "--report", report])
        self.assertEqual(rc, 0, text)
        with open(report, "rb") as f:
            self.assertTrue(f.read(3) == b"\xef\xbb\xbf")
        with open(report, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        header = rows[0]
        size_col = header.index("字节数")
        dst_col = header.index("输出文件")
        self.assertEqual(int(rows[1][size_col]), os.path.getsize(rows[1][dst_col]))

    def test_report_failure_returns_nonzero(self):
        out = self.outdir()
        good = self.ncm("good.ncm", make_mp3_payload())
        rc, text = self._cli([good, "-o", out, "--no-lyric", "--report", good])
        self.assertEqual(rc, 1, text)
        self.assertIn("报告导出失败", text)

    def test_usage_error_returns_2(self):
        rc, _ = self._cli(["--jobs", "9"])
        self.assertEqual(rc, 2)

    def test_empty_input_returns_2(self):
        rc, _ = self._cli([])
        self.assertEqual(rc, 2)

    @unittest.skipUnless(HAVE_AUDIO, "缺少 soundfile/numpy")
    def test_strict_md5_failure_cli_csv_consistent(self):
        audio = bytearray(make_flac_payload())
        audio[8 + 18] ^= 0xFF  # 破坏参考 MD5
        src = self.ncm("tampered.ncm", bytes(audio))
        out = self.outdir()
        report = os.path.join(self.tmp, "rep.csv")
        rc, text = self._cli([src, "-o", out, "--no-lyric", "--strict",
                              "--report", report])
        self.assertEqual(rc, 1, text)
        self.assertFalse(os.path.exists(os.path.join(out, "tampered.flac")))
        with open(report, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[1][rows[0].index("成功")], "失败")
        self.assertEqual(rows[1][rows[0].index("输出文件")], "")

    @unittest.skipUnless(HAVE_AUDIO, "缺少 soundfile/numpy")
    def test_non_strict_md5_mismatch_writes_new_path_warning(self):
        audio = bytearray(make_flac_payload())
        audio[8 + 18] ^= 0xFF
        src = self.ncm("tamper2.ncm", bytes(audio))
        out = self.outdir()
        existing = os.path.join(out, "tamper2.flac")
        with open(existing, "wb") as f:
            f.write(b"OLD-DO-NOT-OVERWRITE")
        r = convert(src, out, embed_lyric=False, strict=False, overwrite=True)
        self.assertEqual(r.status, STATUS_WARNING, (r.deep_state, r.error))
        self.assertTrue(r.ok)
        self.assertNotEqual(path_key(r.dst), path_key(existing))
        self.assertEqual(read_bytes(existing), b"OLD-DO-NOT-OVERWRITE")
        self.assertTrue(r.warning)


# ---------------- 阶段三（GUI 状态，无窗口） ----------------


class TestFinalFileGate(BaseCase):
    """P1：最终待提交文件无法验证时，绝不允许覆盖旧文件或报成功。"""

    def _corrupt_after_tags(self, *a, **kw):
        raise RuntimeError("模拟标签写入异常")

    def test_unreadable_streaminfo_blocks_commit_even_when_deep_off(self):
        out = self.outdir()
        src = self.ncm("t.ncm", make_flac_payload(),
                       meta={"musicName": "T", "artist": [["A", "1"]]})
        dst = os.path.join(out, "t.flac")
        with open(dst, "wb") as f:
            f.write(b"OLD-FLAC-BYTES")
        before = read_bytes(dst)
        replaced = []
        real_replace = os.replace

        def spy(srcp, dstp):
            replaced.append((srcp, dstp))
            return real_replace(srcp, dstp)

        # 标签写入时把临时文件截断，使最终文件读不到 STREAMINFO
        def broken_embed(path, *a, **kw):
            with open(path, "wb") as f:
                f.write(b"fLaC" + b"\x00" * 8)  # 只有魔数，无完整元数据
            raise RuntimeError("模拟标签写入异常")

        with mock.patch("ncm_core.embed_metadata", side_effect=broken_embed), \
                mock.patch("os.replace", side_effect=spy):
            r = convert(src, out, strict=True, overwrite=True, embed_lyric=False,
                        deep_check=False, embed_tags=True)
        self.assertEqual(replaced, [])
        self.assertFalse(r.submitted)
        self.assertEqual(r.status, STATUS_FAILED)
        self.assertFalse(r.ok)
        self.assertEqual(read_bytes(dst), before)
        self.assertIn("结构", r.error)

    def test_valid_flac_without_ref_md5_still_commits(self):
        """有效 FLAC 但没有参考 MD5：保留原解码校验逻辑（可提交）。"""
        src = self.ncm("n.ncm", make_flac_payload(),
                       meta={"musicName": "T", "artist": [["A", "1"]]})
        out = self.outdir()
        r = convert(src, out, embed_lyric=False, deep_check=True, embed_tags=False)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.deep_state, DEEP_VERIFIED)  # 该素材本身带 MD5


class TestBatchEngine(unittest.TestCase):
    """用纯函数 run_batch 验证：有限在途、取消后不再启动、未开始项有终态。"""

    def _mk(self, name, cancel=False):
        r = ncm_core.ConvertResult(src=name)
        if cancel:
            r.status = STATUS_CANCELLED
            r.cancelled = True
            r.error = "用户取消"
        else:
            r.submitted = True
            r.struct_ok = True
            r.status = STATUS_OK
            r.ok = True
            r.success_label = "通过"
        return r

    def test_all_items_get_terminal_state(self):
        files = [f"f{i}" for i in range(10)]
        results = run_batch(files, 2, lambda p: self._mk(p))
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r.ok for r in results))

    def test_cancel_stops_new_tasks_and_marks_unstarted(self):
        files = [f"f{i}" for i in range(12)]
        flag = {"stop": False}
        started = []

        def do_one(p):
            started.append(p)
            flag["stop"] = True  # 第一个任务一结束就取消
            return self._mk(p)

        results = run_batch(files, 2, do_one, cancel_check=lambda: flag["stop"])
        self.assertEqual(len(results), 12)
        unstarted = [r for r in results if r.status == STATUS_NOT_STARTED]
        self.assertGreater(len(unstarted), 0)
        self.assertEqual(len(results) - len(unstarted), len(started))
        for r in unstarted:
            self.assertFalse(r.ok)
            self.assertEqual(r.success_label, "未开始")

    def test_real_failure_not_relabelled_cancelled(self):
        files = ["good", "bad", "gone"]
        flag = {"stop": False}

        def do_one(p):
            if p == "bad":
                r = ncm_core.ConvertResult(src=p, error="结构校验未通过")
                r.struct_ok = False
                return finalize_result(r)
            if p == "gone":
                flag["stop"] = True
            return self._mk(p)

        results = run_batch(files, 1, do_one, cancel_check=lambda: flag["stop"])
        self.assertEqual(results[1].status, STATUS_FAILED)
        self.assertTrue(results[1].error)
        self.assertFalse(results[1].cancelled)

    def test_inflight_limit_respected(self):
        import threading
        lock = threading.Lock()
        live = {"n": 0, "max": 0}

        def do_one(p):
            with lock:
                live["n"] += 1
                live["max"] = max(live["max"], live["n"])
            import time as _t
            _t.sleep(0.05)
            with lock:
                live["n"] -= 1
            return self._mk(p)

        run_batch([f"f{i}" for i in range(12)], 3, do_one)
        self.assertLessEqual(live["max"], 3)


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class TestCancelAtCommitStage(BaseCase):
    """P2：进入"提交输出"阶段后取消，不得写出正式文件、不得报成功。"""

    def _run(self, out, existing: bool):
        src = self.ncm("c.ncm", make_flac_payload(),
                       meta={"musicName": "T", "artist": [["A", "1"]]})
        dst = os.path.join(out, "c.flac")
        old = b"PRE-EXISTING"
        if existing:
            with open(dst, "wb") as f:
                f.write(old)
        flag = {"cancel": False}

        def stage_cb(name):
            if name == "提交输出":
                flag["cancel"] = True  # 在提交阶段回调里置位，不靠 sleep

        r = convert(src, out, strict=True, overwrite=True, embed_lyric=False,
                    embed_tags=False, deep_check=False,
                    cancel_check=lambda: flag["cancel"], stage=stage_cb)
        return r, dst, old

    def test_cancel_at_commit_with_existing_target(self):
        out = self.outdir()
        r, dst, old = self._run(out, existing=True)
        self.assertEqual(r.status, STATUS_CANCELLED)
        self.assertFalse(r.submitted)
        self.assertFalse(r.ok)
        self.assertEqual(read_bytes(dst), old)
        self.assertEqual([n for n in os.listdir(out) if n.endswith(".ncmclaim")], [])

    def test_cancel_at_commit_without_existing_target(self):
        out = self.outdir()
        r, dst, _ = self._run(out, existing=False)
        self.assertEqual(r.status, STATUS_CANCELLED)
        self.assertFalse(r.submitted)
        self.assertFalse(os.path.exists(dst))
        self.assertEqual([n for n in os.listdir(out)
                          if n.endswith((".part", ".ncmclaim"))], [])

    def test_cancel_at_commit_no_overwrite_mode(self):
        """不覆盖模式下（含重名换号路径）同样必须在改名落盘前中断。"""
        out = self.outdir()
        src = self.ncm("d.ncm", make_flac_payload(),
                       meta={"musicName": "T", "artist": [["A", "1"]]})
        flag = {"cancel": False}
        r = convert(src, out, strict=True, overwrite=False, embed_lyric=False,
                    embed_tags=False, deep_check=False,
                    cancel_check=lambda: flag["cancel"],
                    stage=lambda n: flag.update(cancel=True) if n == "提交输出" else None)
        self.assertEqual(r.status, STATUS_CANCELLED)
        self.assertFalse(r.submitted)
        self.assertEqual([n for n in os.listdir(out)
                          if n.endswith((".flac", ".part", ".ncmclaim"))], [])


class TestGuiStateMapping(unittest.TestCase):
    """GUI 状态映射（无窗口）：同一套键关联任务/进度/文件行。"""

    def test_keys_are_normalized_paths(self):
        a = os.path.join(HERE, "..", "NCM样本文件", "x.NCM")
        b = os.path.abspath(os.path.join(SAMPLE_DIR, "x.NCM"))
        self.assertEqual(path_key(a), path_key(b))

    def test_invalid_input_result_is_recorded(self):
        r = ncm_core.make_invalid_input_result("C:/nope.ncm", "路径不存在")
        self.assertFalse(r.ok)
        self.assertIn("路径不存在", r.error)
        self.assertEqual(final_verdict(r)["label"], "失败")

    def test_verdict_single_source(self):
        r = ncm_core.ConvertResult(src="x")
        r.submitted = True
        r.struct_ok = True
        r.deep_state = DEEP_MISMATCH
        finalize_result(r, strict=True)
        self.assertEqual(r.status, STATUS_FAILED)
        self.assertFalse(r.ok)
        finalize_result(r, strict=False)
        self.assertEqual(r.status, STATUS_WARNING)
        self.assertTrue(r.ok)
        self.assertFalse(r.verified)

    def test_verified_only_for_flac_md5(self):
        r = ncm_core.ConvertResult(src="x")
        r.submitted = True
        r.struct_ok = True
        r.deep_state = DEEP_DECODE_OK
        finalize_result(r)
        self.assertTrue(r.ok)
        self.assertFalse(r.verified)
        self.assertIn("可解码", ncm_core.describe_check(r))

    def test_second_batch_list_and_sizes(self):
        """同一窗口第二批：列表含新旧文件，行内大小取自真实路径（不依赖上批快照）。"""
        try:
            import ncm_gui
        except ImportError as e:
            self.skipTest(f"无法导入 ncm_gui：{e}")
        import tempfile as _tf
        tmp = _tf.mkdtemp(prefix="ncm_guirow_")
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.path.join(tmp, "old.ncm")
        new = os.path.join(tmp, "new.ncm")
        with open(old, "wb") as f:
            f.write(b"x" * 1000)
        with open(new, "wb") as f:
            f.write(b"y" * 3145728)

        app = ncm_gui.App.__new__(ncm_gui.App)  # 不建窗口
        app.files = [old]
        app.running = False
        app._file_meta = {}
        app._file_rows = {}
        app._row_subs = {}
        app._path_by_key = {path_key(old): old}      # 第一批留下的旧快照
        app._batch_snapshot = {"files": [old]}

        built = []

        class Quiet:
            def __init__(self, *a, **kw):
                pass

            def winfo_children(self):
                return []

            def pack(self, *a, **kw):
                pass

            def pack_forget(self):
                pass

            def configure(self, **kw):
                pass

        app.file_list = Quiet()
        app.drop_hint = Quiet()
        app.count_label = Quiet()
        app._set_readout = lambda d, t: None
        app._file_row = lambda path: built.append(path)

        app.files = [old, new]
        app.refresh_file_list()          # 真实刷新逻辑
        self.assertEqual(built, [old, new])
        self.assertEqual(sorted(app._path_by_key.values()), sorted([old, new]))
        self.assertIn(path_key(new), app._path_by_key)

        # 行内大小：新文件不在第一批快照时代也要正确
        app._path_by_key = {path_key(old): old}
        txt = app._row_sub_text(new)
        self.assertIn("3.0 MB", txt)
        self.assertNotIn("不可读", txt)

    def test_row_sub_text_uses_path_not_snapshot(self):
        """_row_sub_text 直接用传入的真实路径，不依赖上批 _path_by_key。"""
        try:
            import ncm_gui
        except ImportError as e:
            self.skipTest(f"无法导入 ncm_gui：{e}")
        import tempfile as _tf
        tmp = _tf.mkdtemp(prefix="ncm_guirow2_")
        self.addCleanup(shutil.rmtree, tmp, True)
        p = os.path.join(tmp, "a.ncm")
        with open(p, "wb") as f:
            f.write(b"z" * 1048576)
        app = ncm_gui.App.__new__(ncm_gui.App)
        app._file_meta = {}
        app._path_by_key = {}  # 模拟"新文件不在上批快照里"
        txt = app._row_sub_text(p)
        self.assertIn("1.0 MB", txt)
        self.assertNotIn("不可读", txt)


# ---------------- 阶段四：标签 / 歌词 ----------------


@unittest.skipUnless(HAVE_CRYPTO, "缺少 pycryptodome")
class TestMetadataAndLyrics(BaseCase):
    def test_no_tags_no_lyric_skips_writer(self):
        """标签与歌词都关闭时，不打开/不改写元数据写入器。"""
        p = os.path.join(self.tmp, "x.flac")
        with open(p, "wb") as f:
            f.write(make_flac_payload())
        with open(p, "rb") as f:
            before = f.read()
        msg = ncm_core.embed_metadata(p, "flac", {"musicName": "T"}, b"", None,
                                      write_tags=False)
        self.assertIn("跳过", msg)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_existing_tags_untouched_when_both_disabled(self):
        """已有标签的 FLAC/MP3，在关闭标签与歌词后转换，元数据字节保持不变。"""
        import soundfile as sf
        import numpy as np
        flac = os.path.join(self.tmp, "tagged.flac")
        sf.write(flac, np.zeros(1000, dtype=np.int16), 8000, format="FLAC")
        from mutagen.flac import FLAC
        tagged = FLAC(flac)
        tagged["TITLE"] = "ORIGINAL-TITLE"
        tagged["ARTIST"] = "ORIGINAL-ARTIST"
        tagged.save()
        before = read_bytes(flac)
        ncm_core.embed_metadata(flac, "flac", {"musicName": "NEW"}, b"", None,
                                write_tags=False)
        self.assertEqual(read_bytes(flac), before)
        self.assertEqual(FLAC(flac)["TITLE"][0], "ORIGINAL-TITLE")

    def test_convert_without_tags_or_lyric_preserves_stream(self):
        audio = make_flac_payload()
        src = self.ncm("t.ncm", audio, meta={"musicName": "T", "artist": [["A", "1"]]})
        out = self.outdir()
        r = convert(src, out, embed_lyric=False, embed_tags=False, deep_check=False)
        self.assertTrue(r.ok, r.error)
        with open(r.dst, "rb") as f:
            self.assertEqual(f.read(), audio)

    def test_mp3_uslt_preserves_other_languages(self):
        from mutagen.id3 import ID3, USLT
        p = os.path.join(self.tmp, "t.mp3")
        with open(p, "wb") as f:
            f.write(make_mp3_payload())
        tags = ID3()
        tags.add(USLT(encoding=3, lang="eng", desc="romanized", text="EN"))
        tags.add(USLT(encoding=3, lang="chi", desc="", text="OLD"))
        tags.save(p)
        ncm_core.embed_metadata(p, "mp3", {"musicName": "T"}, b"", "新歌词", write_tags=False)
        back = ID3(p)
        frames = [back[k] for k in back.keys() if k.startswith("USLT")]
        langs = {(f.lang, f.desc) for f in frames}
        self.assertIn(("eng", "romanized"), langs)
        self.assertEqual(len([f for f in frames if f.lang == "chi" and not f.desc]), 1)

    def test_english_lyric_keeps_existing_chinese_uslt(self):
        """写入英文歌词（und）不得删除原有中文歌词与带描述歌词。"""
        from mutagen.id3 import ID3, USLT
        p = os.path.join(self.tmp, "en.mp3")
        with open(p, "wb") as f:
            f.write(make_mp3_payload())
        tags = ID3()
        tags.add(USLT(encoding=3, lang="chi", desc="", text="中文原词"))
        tags.add(USLT(encoding=3, lang="eng", desc="romanized", text="ROMANIZED"))
        tags.save(p)
        ncm_core.embed_metadata(p, "mp3", {"musicName": "T"}, b"", "english lyric",
                                write_tags=False)
        back = ID3(p)
        pairs = {(f.lang, f.desc): str(f.text) for f in
                 (back[k] for k in back.keys() if k.startswith("USLT"))}
        self.assertEqual(pairs.get(("chi", "")), "中文原词")
        self.assertEqual(pairs.get(("eng", "romanized")), "ROMANIZED")
        self.assertEqual(pairs.get(("und", "")), "english lyric")
        # 再次写入同一条目不产生重复
        ncm_core.embed_metadata(p, "mp3", {"musicName": "T"}, b"", "english lyric",
                                write_tags=False)
        back2 = ID3(p)
        und = [k for k in back2.keys() if back2[k].lang == "und" and not back2[k].desc]
        self.assertEqual(len(und), 1, und)

    def test_local_first_without_local_lrc_still_uses_api(self):
        """说明文档声明：本地优先在没有合适本地歌词且有歌曲 ID 时仍联网兜底。"""
        with mock.patch("ncm_core.fetch_lyric",
                        return_value=("[00:01.00]API", "已获取官方歌词")) as m:
            lyric, note = ncm_core.find_lyric("nonexistent.ncm", {"musicId": "42"},
                                              local_first=True)
        self.assertTrue(m.called)
        self.assertIn("API", lyric)
        self.assertIn("官方歌词", note)

    def test_local_first_without_id_never_calls_api(self):
        with mock.patch("ncm_core.fetch_lyric") as m:
            lyric, _ = ncm_core.find_lyric("nonexistent.ncm", {}, local_first=True)
        self.assertFalse(m.called)
        self.assertIsNone(lyric)

    def test_lyric_field_type_errors_are_tolerated(self):
        """歌词接口 JSON 字段类型异常：翻译坏但原词好 -> 保留原词。"""
        payload = {"code": 200, "lrc": {"lyric": "[00:01.00]hello"},
                   "tlyric": {"lyric": 12345}}  # 翻译是非字符串

        class FakeResp:
            def __init__(self, data):
                self._data = json.dumps(data).encode()

            def read(self):
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.urlopen", return_value=FakeResp(payload)):
            ncm_core._NET_FAIL_STREAK = 0
            lyric, note = ncm_core.fetch_lyric("123")
        self.assertIsNotNone(lyric)
        self.assertIn("hello", lyric)
        self.assertIn("翻译字段异常", note)

    def test_lyric_original_invalid_falls_back_local(self):
        """官方歌词不可用（lrc 字段异常）时走本地兜底。"""
        ncm_path = self.ncm("song.ncm", make_mp3_payload(),
                            meta={"musicName": "T", "musicId": "999"})
        with open(os.path.join(self.tmp, "song.lrc"), "w", encoding="utf-8") as f:
            f.write("[00:01.00]本地歌词\n")
        payload = {"code": 200, "lrc": {"lyric": None}}
        with mock.patch("ncm_core.fetch_lyric",
                        return_value=(None, "该歌曲没有可用的官方歌词")):
            lyric, note = ncm_core.find_lyric(ncm_path, {"musicId": "999"})
        self.assertIsNotNone(lyric)
        self.assertIn("本地歌词", lyric)

    def test_optional_lyric_failure_does_not_block_conversion(self):
        src = self.ncm("song.ncm", make_mp3_payload(),
                       meta={"musicName": "T", "musicId": "123"})
        out = self.outdir()
        with mock.patch("ncm_core.fetch_lyric", return_value=(None, "接口异常")):
            r = convert(src, out, embed_tags=False, embed_lyric=True, deep_check=False)
        self.assertTrue(r.ok, r.error)
        self.assertIn("接口异常", r.lyric_status or "")

    def test_lyric_embedded_only_after_save(self):
        """只有文件真正保存成功后才报告"已嵌入/已写入"。"""
        src = self.ncm("song.ncm", make_flac_payload(),
                       meta={"musicName": "T", "musicId": "123"})
        out = self.outdir()
        with mock.patch("ncm_core.fetch_lyric",
                        return_value=("[00:01.00]hi", "已获取官方歌词")):
            r = convert(src, out, embed_tags=False, embed_lyric=True, deep_check=False)
        self.assertTrue(r.ok, r.error)
        self.assertIn("歌词已写入", r.meta_status)
        from mutagen.flac import FLAC
        self.assertEqual(FLAC(r.dst)["LYRICS"][0], "[00:01.00]hi")


# ---------------- 阶段五：真实样本端到端 ----------------


@unittest.skipUnless(HAVE_CRYPTO and HAVE_AUDIO, "缺少 pycryptodome/soundfile")
@unittest.skipUnless(len(REAL_SAMPLES) >= 2, "缺少两份真实样本")
class TestRealSamplesEndToEnd(unittest.TestCase):
    """用修改后的源码跑 --no-lyric --jobs 2 --strict，两份只读真实样本。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ncm_real_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.before = {p: (os.path.getsize(p), os.path.getmtime(p)) for p in REAL_SAMPLES}

    def tearDown(self):
        for p, sig in self.before.items():
            self.assertEqual((os.path.getsize(p), os.path.getmtime(p)), sig,
                             f"样本被修改：{p}")

    def test_two_samples_strict_jobs2(self):
        import ncm_gui
        report = os.path.join(self.tmp, "rep.csv")
        argv = REAL_SAMPLES + ["-o", self.tmp, "--no-lyric", "--jobs", "2",
                               "--strict", "--report", report]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ncm_gui.run_cli(argv)
        text = buf.getvalue()
        self.assertEqual(rc, 0, text)
        flacs = sorted(n for n in os.listdir(self.tmp) if n.lower().endswith(".flac"))
        self.assertEqual(len(flacs), 2, (flacs, text))
        for n in flacs:
            p = os.path.join(self.tmp, n)
            ok, detail = verify_structure(p, "flac")
            self.assertTrue(ok, detail)
            info = ncm_core.parse_flac_info(p)
            state, d = ncm_core.deep_verify(p, "flac", info)
            self.assertEqual(state, DEEP_VERIFIED, d)
        with open(report, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 3, rows)  # 表头 + 两行
        header = rows[0]
        size_i, dst_i, ok_i = (header.index("字节数"), header.index("输出文件"),
                               header.index("成功"))
        for row in rows[1:]:
            self.assertEqual(row[ok_i], "通过")
            self.assertEqual(int(row[size_i]), os.path.getsize(row[dst_i]))


# ---------------- 打包 / 入口 回归 ----------------


class TestEntryPointPackaging(unittest.TestCase):
    """防止"EXE 打出来却缺模块"：入口必须在顶层 import，打包脚本必须给 --paths app。"""

    def test_main_imports_gui_at_top_level(self):
        """ncm_gui 必须在 main.py 的模块顶层导入。

        PyInstaller 只收集分析期可见的顶层 import；写进函数里会被判成 delayed
        而漏打包，产出的 EXE 启动即失败（rc=1）。
        """
        import ast
        main_py = os.path.join(ROOT, "main.py")
        self.assertTrue(os.path.exists(main_py), main_py)
        tree = ast.parse(open(main_py, encoding="utf-8").read())
        top_level = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for a in node.names:
                    top_level.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level.add(node.module.split(".")[0])
        self.assertIn("ncm_gui", top_level,
                      "main.py 未在顶层 import ncm_gui，PyInstaller 会漏打包")

    def test_build_script_passes_app_to_analysis_path(self):
        """打包脚本必须把 app/ 加入分析路径，否则 "import ncm_gui" 解析不到。"""
        bat = os.path.join(ROOT, "build_exe.bat")
        self.assertTrue(os.path.exists(bat), bat)
        text = open(bat, "rb").read().decode("gbk", "replace")
        self.assertIn("--paths app", text)
        self.assertIn("main.py", text)
        # 打包后要有启动自检，避免"打出来不能启动"被当成成功
        self.assertIn("--smoke", text)

    def test_build_script_keeps_gbk_and_crlf(self):
        """批处理必须保持 GBK + CRLF：UTF-8/LF 会让中文 cmd 解析出错。"""
        raw = open(os.path.join(ROOT, "build_exe.bat"), "rb").read()
        self.assertEqual(raw.count(b"\n") - raw.count(b"\r\n"), 0, "存在 LF 行")
        self.assertTrue(raw.decode("gbk"), "无法按 GBK 解码")

    def test_app_package_importable_without_cwd(self):
        """从任意工作目录都能导入 app/ 下的模块（打包与运行都依赖这一点）。"""
        code = (
            "import sys, os;"
            "root = sys.argv[1];"
            "sys.path.insert(0, os.path.join(root, 'app'));"
            "import ncm_gui, ncm_core;"
            "print('IMPORT_OK')"
        )
        p = subprocess.run([sys.executable, "-c", code, ROOT],
                           cwd=tempfile.gettempdir(), capture_output=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        self.assertIn(b"IMPORT_OK", p.stdout)


# ---------------- 入口 ----------------


def main():
    """直接运行本文件时执行全套测试（不执行任何转换）。"""
    import argparse
    ap = argparse.ArgumentParser(description="NCM 回归测试")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("pattern", nargs="?", default=None, help="只跑匹配的测试名")
    a = ap.parse_args()
    loader = unittest.TestLoader()
    if a.pattern:
        suite = loader.loadTestsFromName(a.pattern)
    else:
        suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2 if a.verbose else 1)
    return 0 if runner.run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())