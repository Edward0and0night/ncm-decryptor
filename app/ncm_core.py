"""NCM 文件解密核心模块。

NCM 是网易云音乐的音频封装格式，加密仅为一层可逆的字节混淆：
解密即把原始音频字节流（FLAC/MP3）原样取出，不做任何转码，
因此结果与 NCM 内封装的原始音频逐字节一致。

文件结构：
    8B 魔数 "CTENFDAM"
    2B 间隔
    4B 密钥区长度 + 密钥区（XOR 0x64，AES-128-ECB，去 17B 前缀得音频密钥）
    4B 元数据区长度 + 元数据区（XOR 0x63，"163 key(...):" 包裹的 Base64，内层 AES-ECB 为 JSON）
    4B 音频 CRC32（网易在封装流水线另一阶段计算，仅作展示，不能与解密结果直接比对）
    1B 间隔 + 4B 冗余字段
    4B 封面预留容量 + 4B 实际图片长度 + 封面（JPEG/PNG）+ 预留区剩余填充
    其余 = 加密音频流（RC4 变体：KSA 生成 keybox，密钥流以 256B 为周期逐字节异或）

无损校验方案：FLAC 流内 STREAMINFO 块自带解码后 PCM 的 MD5，
将解出的 FLAC 完整解码并比对 MD5，一致即证明音频流完整无损。
MP3 没有内嵌参考哈希，深度校验只能确认"可解码"。

仅用于个人已下载文件的本地备份。
"""

import base64
import hashlib
import json
import os
import re
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field

from Crypto.Cipher import AES

MAGIC = b"CTENFDAM"
CORE_KEY = base64.b64decode("aHpIUkFtc281a0luYmF4Vw==")
META_KEY = b"#14ljk_!\\]&0U<'("
KEY_PREFIX = b"neteasecloudmusic"
META_WRAP_PREFIX = b"163 key(Don't modify):"
CHUNK = 1 << 20  # 1 MiB，256 的倍数，保证密钥流跨块对齐

# 各区长度上限（真实文件远小于此，仅用于拦截损坏文件导致的巨型内存申请）
MAX_KEY_REGION = 1 << 20      # 1 MiB
MAX_META_REGION = 1 << 26     # 64 MiB
MAX_COVER = 1 << 27           # 128 MiB

CLAIM_SUFFIX = ".ncmclaim"
CANCEL_MESSAGE = "用户取消"


class Cancelled(Exception):
    """任务被用户取消。与真实失败严格区分，取消不提交正式文件。"""


def _cancel_now(cancel_check) -> bool:
    return bool(cancel_check is not None and cancel_check())


def _raise_if_cancelled(cancel_check):
    if _cancel_now(cancel_check):
        raise Cancelled(CANCEL_MESSAGE)


# ---------------- 路径与保护 ----------------

def path_key(path: str) -> str:
    """用于任务/界面/报表关联的规范化绝对路径键（Windows 下大小写不敏感）。"""
    try:
        return os.path.normcase(os.path.abspath(os.path.realpath(path)))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def paths_alias(a: str, b: str) -> bool:
    """判断两个路径是否指向同一对象：先比规范化绝对路径，都存在时再比 samefile。"""
    try:
        if path_key(a) == path_key(b):
            return True
    except (OSError, ValueError):
        pass
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return False


def _hits_protected(candidate: str, protected) -> bool:
    return any(paths_alias(candidate, p) for p in (protected or ()))


class TargetRegistry:
    """同批次目标名占位（进程内）；跨实例排他由操作系统级 O_EXCL 占位文件保证。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._used = set()

    def reserve(self, path: str) -> bool:
        k = path_key(path)
        with self._lock:
            if k in self._used:
                return False
            self._used.add(k)
            return True

    def release(self, path: str) -> None:
        k = path_key(path)
        with self._lock:
            self._used.discard(k)


def _candidate_names(base: str):
    """从目标名开始的重名编号序列：name.ext, name (1).ext, name (2).ext ..."""
    stem, ext = os.path.splitext(base)
    yield base
    n = 1
    while n < 10000:
        yield f"{stem} ({n}){ext}"
        n += 1


def _create_claim(final: str) -> str | None:
    """操作系统级排他创建占位文件；已存在（别的任务/实例持有）则返回 None。"""
    claim = final + CLAIM_SUFFIX
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(claim, flags, 0o666)
    except (FileExistsError, PermissionError, OSError):
        return None
    try:
        os.write(fd, b"ncm-claim")
    except OSError:
        pass
    finally:
        os.close(fd)
    return claim


def _drop_claim(claim: str | None) -> None:
    """只清理本任务亲自创建的占位文件。"""
    if not claim:
        return
    try:
        os.remove(claim)
    except OSError:
        pass


def _pick_destination(base: str, overwrite: bool, protected, registry):
    """按编号找到可提交的目标名并取得排他占位，返回 (final, claim)。"""
    for cand in _candidate_names(base):
        if _hits_protected(cand, protected):
            continue  # 绝不把输出写到任何输入文件上
        if registry is not None and not registry.reserve(cand):
            continue  # 同批次已被别的输入占用，第二份必须编号
        claim = _create_claim(cand)
        if claim is None:
            if registry is not None:
                registry.release(cand)
            continue  # 别的实例正持有该候选名，换下一个编号
        if not overwrite and os.path.exists(cand):
            _drop_claim(claim)
            if registry is not None:
                registry.release(cand)
            continue
        return cand, claim
    raise RuntimeError("输出目录中找不到可用的文件名（候选名均被占用）")


def _commit_no_overwrite(temp: str, dst: str) -> None:
    """不覆盖提交。Windows 用同卷 rename（目标已存在即失败）；POSIX 用 link+unlink。"""
    if os.name == "nt":
        os.rename(temp, dst)  # 目标存在 -> FileExistsError
    else:
        # POSIX rename 会静默覆盖，绝不能直接假定；os.link 目标存在即失败
        os.link(temp, dst)
        os.unlink(temp)


# ---------------- NCM 解析 ----------------

def _unpad(data: bytes) -> bytes:
    if not data or not (1 <= data[-1] <= 16):
        raise ValueError("AES 解密失败（PKCS7 填充异常）")
    n = data[-1]
    if data[-n:] != bytes([n]) * n:  # 填充字节必须逐个等于填充长度
        raise ValueError("AES 解密失败（填充校验不符）")
    return data[:-n]


def _read_exact(f, n: int, what: str) -> bytes:
    b = f.read(n)
    if len(b) != n:
        raise ValueError(f"文件不完整或已损坏（{what}被截断）")
    return b


def _build_key_box(key: bytes) -> list:
    box = list(range(256))
    c = last = off = 0
    for i in range(256):
        swap = box[i]
        c = (swap + last + key[off]) & 0xFF
        off = (off + 1) % len(key)
        box[i] = box[c]
        box[c] = swap
        last = c
    return box


def _keystream_pad(key_box: list) -> bytes:
    """异或密钥流以 256 字节为周期，预生成一个周期。"""
    pad = bytearray(256)
    for i in range(256):
        j = (i + 1) & 0xFF
        pad[i] = key_box[(key_box[j] + key_box[(key_box[j] + j) & 0xFF]) & 0xFF]
    return bytes(pad)


def _xor_periodic(data: bytes, pad: bytes) -> bytes:
    """data 与周期 256 的 pad 异或；用大整数异或获得 C 级速度。"""
    n = len(data)
    reps = (n + 255) // 256
    stream = (pad * reps)[:n]
    return (
        int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")
    ).to_bytes(n, "little")


def _parse_meta(meta_xor: bytes) -> dict | None:
    if not meta_xor:
        return None
    s = meta_xor
    if s.startswith(META_WRAP_PREFIX):
        s = s[len(META_WRAP_PREFIX):]
    if s.endswith(b")"):
        s = s[:-1]
    s += b"=" * (-len(s) % 4)
    try:
        plain = _unpad(AES.new(META_KEY, AES.MODE_ECB).decrypt(base64.b64decode(s)))
        txt = plain.decode("utf-8")
        if txt.startswith("music:"):
            txt = txt[len("music:"):]
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _artist_names(meta: dict | None) -> str:
    if not meta:
        return ""
    a = meta.get("artist")
    names = []
    if isinstance(a, list):
        for it in a:
            if isinstance(it, (list, tuple)) and it:
                # 数组元素形如 [名字, ID]，取非纯数字的元素作名字
                name = next(
                    (str(x) for x in it if isinstance(x, str) and not str(x).isdigit()),
                    "",
                )
                names.append(name or str(it[0]))
            elif isinstance(it, str):
                names.append(it)
    return "/".join(n for n in names if n)


def detect_ext(head: bytes, meta: dict | None) -> str:
    """按解出内容的魔数判断真实格式，元数据仅作后备。"""
    if head[:4] == b"fLaC":
        return "flac"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    if meta and meta.get("format"):
        fmt = str(meta["format"]).lower()
        return "flac" if fmt == "flac" else "mp3"
    return "mp3"


@dataclass
class NcmFile:
    path: str
    crc32: int = 0
    image: bytes = b""
    meta: dict | None = None
    audio_offset: int = 0
    audio_size: int = 0
    fmt: str = ""
    cover_capacity: int = 0
    image_len: int = 0
    pad: bytes = field(default=b"", repr=False)

    def __post_init__(self):
        file_size = os.path.getsize(self.path)
        with open(self.path, "rb") as f:
            if _read_exact(f, 8, "文件头") != MAGIC:
                raise ValueError("不是有效的 NCM 文件（魔数不符）")
            f.seek(2, 1)
            (klen,) = struct.unpack("<I", _read_exact(f, 4, "密钥区长度"))
            if klen <= 0:
                raise ValueError("密钥区为空，不是标准的 NCM 文件")
            if klen > MAX_KEY_REGION:
                raise ValueError("密钥区长度异常（文件可能已损坏）")
            try:
                key = _unpad(AES.new(CORE_KEY, AES.MODE_ECB).decrypt(
                    bytes(b ^ 0x64 for b in _read_exact(f, klen, "密钥区"))))
            except ValueError as e:
                if str(e).startswith("AES 解密失败"):
                    raise
                raise ValueError("密钥区数据异常（长度非 AES 块对齐或已损坏）") from e
            if not key.startswith(KEY_PREFIX):
                raise ValueError("密钥区解密失败")
            key = key[len(KEY_PREFIX):]
            if not key:
                raise ValueError("音频密钥为空")

            (mlen,) = struct.unpack("<I", _read_exact(f, 4, "元数据区长度"))
            if mlen > MAX_META_REGION:
                raise ValueError("元数据区长度异常（文件可能已损坏）")
            self.meta = _parse_meta(
                bytes(b ^ 0x63 for b in _read_exact(f, mlen, "元数据区")))

            (self.crc32,) = struct.unpack("<I", _read_exact(f, 4, "CRC 字段"))
            f.seek(1, 1)  # 1 字节间隔
            # 4B 封面预留容量 + 4B 实际图片长度：只读实际图片，再跳过整个预留区
            (self.cover_capacity,) = struct.unpack("<I", _read_exact(f, 4, "封面容量"))
            (self.image_len,) = struct.unpack("<I", _read_exact(f, 4, "封面长度"))
            if self.cover_capacity > MAX_COVER or self.image_len > MAX_COVER:
                raise ValueError("封面长度异常（文件可能已损坏）")
            if self.image_len > self.cover_capacity:
                raise ValueError("封面长度大于预留容量（文件可能已损坏）")
            # 只取实际图片；随后必须跳过整个预留区，音频起点在预留区之后
            self.image = _read_exact(f, self.image_len, "封面") if self.image_len else b""
            skip = self.cover_capacity - self.image_len
            if skip:
                f.seek(skip, 1)
            self.audio_offset = f.tell()
            if self.audio_offset > file_size:
                raise ValueError("封面预留区被截断（文件可能未下载完整）")
            self.audio_size = file_size - self.audio_offset

        if self.audio_size <= 0:
            raise ValueError("音频数据为空（文件可能未下载完整）")

        self.pad = _keystream_pad(_build_key_box(key))
        head = _xor_periodic(self._peek(16), self.pad)
        self.fmt = detect_ext(head, self.meta)

    def _peek(self, n: int) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(self.audio_offset)
            return f.read(n)

    def iter_audio(self):
        """逐块产出解密后的音频字节。"""
        with open(self.path, "rb") as f:
            f.seek(self.audio_offset)
            remaining = self.audio_size
            while remaining:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    raise ValueError("文件读取中断（文件可能已损坏）")
                remaining -= len(chunk)
                yield _xor_periodic(chunk, self.pad)


# ---------------- FLAC / MP3 结构识别 ----------------

def _flac_layout(path: str) -> dict | None:
    """遍历 FLAC 元数据块，返回 STREAMINFO、元数据区结束位置与文件大小。"""
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            if f.read(4) != b"fLaC":
                return None
            pos = 4
            info = None
            for _ in range(256):
                if pos + 4 > file_size:
                    return None
                hdr = f.read(4)
                if len(hdr) < 4:
                    return None
                is_last = bool(hdr[0] & 0x80)
                btype = hdr[0] & 0x7F
                blen = int.from_bytes(hdr[1:4], "big")
                if btype == 127 or pos + 4 + blen > file_size:
                    return None
                data = f.read(blen)
                if len(data) < blen:
                    return None
                pos += 4 + blen
                if btype == 0 and info is None:
                    if len(data) < 34:
                        return None
                    n = int.from_bytes(data[10:18], "big")
                    info = {
                        "sample_rate": n >> 44,
                        "channels": ((n >> 41) & 0x7) + 1,
                        "bps": ((n >> 36) & 0x1F) + 1,
                        "total_samples": n & ((1 << 36) - 1),
                        "md5": data[18:34].hex(),
                    }
                if is_last:
                    break
            else:
                return None
            return {
                "info": info,
                "audio_offset": pos,
                "audio_bytes": file_size - pos,
                "file_size": file_size,
            }
    except OSError:
        return None


def parse_flac_info(path: str) -> dict | None:
    """解析 FLAC 的 STREAMINFO 块，返回采样率/位深/声道/MD5 等；非 FLAC 返回 None。"""
    lay = _flac_layout(path)
    if not lay or not lay["info"]:
        return None
    info = dict(lay["info"])
    info["audio_offset"] = lay["audio_offset"]
    info["audio_bytes"] = lay["audio_bytes"]
    info["file_size"] = lay["file_size"]
    return info


def _flac_audio_sync(path: str, offset: int) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            head = f.read(2)
    except OSError:
        return False
    # FLAC 帧同步码 14bit：0xFFF8 / 0xFFF9
    return len(head) == 2 and head[0] == 0xFF and (head[1] & 0xFE) == 0xF8


# MP3 比特率表（kbps）：键 = (MPEG 版本组, 层)。版本组 1=MPEG1，2=MPEG2/2.5
_MP3_BITRATES = {
    (1, 1): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (1, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (1, 3): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 1): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 3): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000),
              0: (11025, 12000, 8000)}  # 键 = MPEG 版本位（3=1, 2=2, 0=2.5）


def _mp3_frame_length(header: bytes) -> tuple[int, int] | None:
    """校验 4 字节 MPEG 帧头，返回 (帧长, 采样率)；非法返回 None。"""
    if len(header) < 4:
        return None
    if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return None
    ver_bits = (header[1] >> 3) & 0x3   # 3=MPEG1, 2=MPEG2, 0=MPEG2.5, 1=保留
    layer_bits = (header[1] >> 1) & 0x3  # 3=I, 2=II, 1=III, 0=保留
    if ver_bits == 1 or layer_bits == 0:
        return None
    layer = {3: 1, 2: 2, 1: 3}[layer_bits]
    br_idx = (header[2] >> 4) & 0xF
    sr_idx = (header[2] >> 2) & 0x3
    if br_idx == 0 or br_idx == 15 or sr_idx == 3:
        return None
    ver_group = 1 if ver_bits == 3 else 2
    bitrate = _MP3_BITRATES[(ver_group, layer)][br_idx] * 1000
    rate = _MP3_RATES[ver_bits][sr_idx]
    padding = (header[2] >> 1) & 0x1
    if layer == 1:
        length = (12 * bitrate // rate + padding) * 4
    elif layer == 3 and ver_group == 2:
        length = 72 * bitrate // rate + padding
    else:
        length = 144 * bitrate // rate + padding
    if length < 24:
        return None
    return length, rate


def _mp3_audio_start(path: str) -> int | None:
    """跳过完整 ID3v2 标签，返回其后音频起点；标签损坏返回 None。"""
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(10)
            start = 0
            if head[:3] == b"ID3" and len(head) >= 10:
                size = ((head[6] & 0x7F) << 21) | ((head[7] & 0x7F) << 14) \
                       | ((head[8] & 0x7F) << 7) | (head[9] & 0x7F)
                start = 10 + size + (10 if head[5] & 0x10 else 0)
                if start > file_size:
                    return None
        return start
    except OSError:
        return None


def _mp3_first_frame(path: str) -> tuple[int, int, int] | None:
    """返回 (帧偏移, 帧长, 采样率)，要求帧完整落在文件内。"""
    start = _mp3_audio_start(path)
    if start is None:
        return None
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(start)
            base = start
            buf = f.read(min(1 << 20, max(0, file_size - start)))
        limit = min(len(buf) - 3, 1 << 20)
        for i in range(max(0, limit)):
            if buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
                continue
            parsed = _mp3_frame_length(buf[i:i + 4])
            if not parsed:
                continue
            flen, rate = parsed
            if base + i + flen <= file_size:
                return base + i, flen, rate
    except OSError:
        return None
    return None


def verify_structure(path: str, fmt: str) -> tuple[bool | None, str]:
    """轻量结构校验（不解码）：必须存在真实音频数据，标签/STREAMINFO 本身不算音频。"""
    if fmt == "flac":
        lay = _flac_layout(path)
        if not lay or not lay["info"]:
            return False, "未找到 FLAC STREAMINFO 块"
        if lay["audio_bytes"] <= 0:
            return False, "STREAMINFO 之后没有音频数据"
        if not _flac_audio_sync(path, lay["audio_offset"]):
            return False, "STREAMINFO 之后缺少合法 FLAC 音频帧"
        info = lay["info"]
        detail = "%s · %dbit · %s" % (
            _fmt_rate(info["sample_rate"]),
            info["bps"],
            {1: "单声道", 2: "立体声"}.get(info["channels"], f"{info['channels']}声道"),
        )
        return True, detail + " · 音频帧存在"
    frame = _mp3_first_frame(path)
    if frame is None:
        return False, "跳过 ID3 标签后未找到合法且长度完整的 MPEG 音频帧"
    return True, "MP3 · 标签之外存在合法音频帧"


def _fmt_rate(rate: int) -> str:
    return f"{rate / 1000:g}kHz" if rate else "?"


def _flac_duration(info: dict) -> str:
    if not info or not info["sample_rate"] or not info["total_samples"]:
        return ""
    sec = info["total_samples"] / info["sample_rate"]
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


# ---------------- 深度校验 ----------------

# 深度校验状态（单一来源，供 GUI/CLI/CSV/退出码使用）
DEEP_VERIFIED = "verified_lossless"      # FLAC 实际 PCM MD5 与参考值一致
DEEP_DECODE_OK = "decode_ok"             # MP3 解码通过（无参考哈希）
DEEP_NO_REF = "no_ref_md5"               # FLAC 可解码，但源未记录 MD5
DEEP_DISABLED = "disabled"               # 用户关闭深检
DEEP_NO_DECODER = "no_decoder"           # 缺少解码组件
DEEP_NO_INFO = "no_info"                 # 无法解析 STREAMINFO
DEEP_UNSUPPORTED = "unsupported_bps"     # 位深暂不支持
DEEP_MISMATCH = "md5_mismatch"
DEEP_FAILED = "decode_failed"
DEEP_NOT_RUN = "not_run"


def deep_verify(path: str, fmt: str, flac_info: dict | None,
                cancel_check=None) -> tuple[str, str]:
    """完整解码音频，返回 (状态, 说明)。

    FLAC 有参考 MD5：解码 PCM 的 MD5 与 STREAMINFO 一致 -> verified_lossless。
    FLAC 无参考 MD5：仍完整解码并核对采样数 -> no_ref_md5（绝不是"MD5 通过"）。
    MP3：完整解码 -> decode_ok（该格式没有内嵌参考哈希）。
    """
    try:
        import numpy as np
        import soundfile as sf
    except ImportError:
        return DEEP_NO_DECODER, "未安装解码组件，已跳过深度校验"

    if fmt == "flac" and not flac_info:
        return DEEP_NO_INFO, "无法解析 STREAMINFO，跳过比对"

    bps = flac_info["bps"] if fmt == "flac" else None
    dtype = None
    if fmt == "flac":
        # 8bit 用 SoundFile 支持的 int16 读取，再还原为有符号 8bit PCM 计算 MD5
        dtype = {8: "int16", 16: "int16", 24: "int32"}.get(bps)
        if dtype is None:
            return DEEP_UNSUPPORTED, f"{bps}bit 暂不支持深度校验"

    try:
        h = hashlib.md5()
        frames = 0
        with sf.SoundFile(path) as f:
            while True:
                _raise_if_cancelled(cancel_check)
                block = f.read(1 << 18, dtype=dtype, always_2d=True)
                n = len(block)
                if not n:
                    break
                frames += n
                if dtype == "int16" and bps == 8:
                    raw8 = (block.astype("<i2", copy=False) >> 8).astype("i1")
                    h.update(raw8.tobytes())
                elif dtype == "int16":
                    h.update(block.astype("<i2", copy=False).tobytes())
                elif dtype == "int32":
                    # libsndfile 将 24bit 左对齐进 int32，右移还原后按 3 字节小端拼接
                    raw = (block.astype("<i4", copy=False) >> 8).view(np.uint8)
                    h.update(raw.reshape(-1, 4)[:, :3].tobytes())
        if frames <= 0:
            return DEEP_FAILED, "解码后没有任何音频采样"

        if fmt != "flac":
            return DEEP_DECODE_OK, "可解码（MP3 无内嵌参考哈希，未比对 MD5）"

        declared = flac_info.get("total_samples") or 0
        if declared and frames != declared:
            return DEEP_FAILED, (f"解码采样数 {frames} 与 STREAMINFO 声明值 "
                                 f"{declared} 不一致")

        if set(flac_info["md5"]) == {"0"}:
            return DEEP_NO_REF, "可解码，无参考 MD5（源文件未记录哈希，未做 MD5 比对）"
        actual = h.hexdigest()
        if actual == flac_info["md5"]:
            return DEEP_VERIFIED, "解码 MD5 与源内嵌哈希一致，确认无损"
        return DEEP_MISMATCH, (f"MD5 不一致（期望 {flac_info['md5'][:8]}…，"
                               f"实际 {actual[:8]}…）")
    except Cancelled:
        raise
    except Exception as e:
        return DEEP_FAILED, f"解码失败：{e}"


# ---------------- 最终判定（唯一来源） ----------------

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_NOT_STARTED = "not_started"
STATUS_INVALID_INPUT = "invalid_input"


def make_unstarted_result(src: str, reason: str = "批次取消，未开始转换") -> "ConvertResult":
    """未开始的任务也要有明确终态（CSV 不漏项）。"""
    r = ConvertResult(src=src)
    r.status = STATUS_NOT_STARTED
    r.success_label = "未开始"
    r.ok = False
    r.error = reason
    r.cancelled = True
    return r


def make_invalid_input_result(src: str, reason: str) -> "ConvertResult":
    """用户明确指定但无效的输入：记录路径和原因，而不是静默忽略。"""
    r = ConvertResult(src=src)
    r.status = STATUS_INVALID_INPUT
    r.success_label = "失败"
    r.ok = False
    r.error = reason
    return r


def commit_allowed(r: "ConvertResult", strict: bool) -> bool:
    """是否允许提交正式文件。结构无效/不可解码/取消一律不提交。

    struct_ok 必须是"最终待提交文件"的复检结果，不是写标签前的旧结论。
    """
    if r.cancelled:
        return False
    if r.struct_ok is not True:  # 未校验（None）同样不允许提交
        return False
    if r.deep_state == DEEP_FAILED:
        return False
    if r.deep_state == DEEP_MISMATCH and strict:
        return False
    return True


def final_verdict(r: "ConvertResult", strict: bool | None = None) -> dict:
    """把转换结果与校验结果合并为唯一判定；GUI/CLI/CSV/汇总/退出码共用。"""
    use_strict = r.strict if strict is None else strict
    if r.status == STATUS_NOT_STARTED:
        return {"status": STATUS_NOT_STARTED, "ok": False, "exit_fail": True,
                "label": "未开始", "verified": False}
    if r.status == STATUS_INVALID_INPUT:
        return {"status": STATUS_INVALID_INPUT, "ok": False, "exit_fail": True,
                "label": "失败", "verified": False}
    if r.cancelled:
        return {"status": STATUS_CANCELLED, "ok": False, "exit_fail": True,
                "label": "已取消", "verified": False}
    if not r.submitted:
        return {"status": STATUS_FAILED, "ok": False, "exit_fail": True,
                "label": "失败", "verified": False}
    if r.deep_state == DEEP_MISMATCH:
        if use_strict:
            return {"status": STATUS_FAILED, "ok": False, "exit_fail": True,
                    "label": "失败", "verified": False}
        return {"status": STATUS_WARNING, "ok": True, "exit_fail": False,
                "label": "警告", "verified": False}
    return {"status": STATUS_OK, "ok": True, "exit_fail": False,
            "label": "通过", "verified": r.deep_state == DEEP_VERIFIED}


def finalize_result(r: "ConvertResult", strict: bool | None = None) -> "ConvertResult":
    use_strict = r.strict if strict is None else strict
    r.strict = use_strict
    v = final_verdict(r, use_strict)
    r.status = v["status"]
    r.ok = v["ok"]
    r.verified = v["verified"]
    r.success_label = v["label"]
    return r


def csv_success_text(r: "ConvertResult") -> str:
    """CSV「成功」列：与最终判定完全一致。"""
    return final_verdict(r, r.strict)["label"]


def describe_check(r: "ConvertResult") -> str:
    """校验结论（给日志/界面/CSV 的“校验结论”列）。"""
    if r.status == STATUS_NOT_STARTED:
        return "未开始转换"
    if r.status == STATUS_INVALID_INPUT:
        return "输入无效"
    if r.cancelled:
        return "已取消，未校验"
    if not r.submitted:
        return r.deep_detail or r.struct_detail or r.error or "未通过"
    if r.deep_state == DEEP_VERIFIED:
        return "已验证无损（FLAC PCM MD5 一致）"
    if r.deep_state == DEEP_DECODE_OK:
        return "可解码（无参考哈希）"
    if r.deep_state == DEEP_NO_REF:
        return "可解码，无参考 MD5"
    if r.deep_state == DEEP_DISABLED:
        return "已关闭深度校验"
    if r.deep_state == DEEP_NO_DECODER:
        return "解码组件缺失，未校验"
    if r.deep_state == DEEP_UNSUPPORTED:
        return r.deep_detail or "位深暂不支持深度校验"
    if r.deep_state == DEEP_MISMATCH:
        return "MD5 不一致" + (f"（{r.deep_detail}）" if r.deep_detail else "")
    if r.deep_state == DEEP_FAILED:
        return r.deep_detail or "解码失败"
    return r.deep_detail or "未运行深度校验"


# ---------------- 元数据：标签 / 封面 / 歌词 ----------------

_LRC_TIME = re.compile(r"^\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _ts_to_ms(groups) -> int:
    mm, ss, frac = groups
    return int(mm) * 60000 + int(ss) * 1000 + int((frac or "0").ljust(3, "0")[:3])


def _lrc_lines(text: str):
    out = []
    for line in text.splitlines():
        s = line.strip()
        first_ms = None
        while True:  # 吃掉一行内所有前导时间戳（如 [00:01.0][00:10.0]hello）
            m = _LRC_TIME.match(s)
            if not m:
                break
            if first_ms is None:
                first_ms = _ts_to_ms(m.groups())
            s = s[m.end():]
        if first_ms is not None and s.strip():
            out.append((first_ms, s.strip()))
    return out


def _fmt_ms(ms: int) -> str:
    return f"{ms // 60000:02d}:{(ms % 60000) // 1000:02d}.{ms % 1000:03d}"


def merge_lrc(orig: str, trans: str) -> str:
    """原文与翻译按时间戳逐行合并：每行原文下面紧跟其翻译。"""
    tmap = {}
    for ms, txt in _lrc_lines(trans):
        tmap.setdefault(ms, []).append(txt)  # 同时刻可能有多段翻译，全部保留
    lines = []
    for ms, txt in _lrc_lines(orig):
        lines.append(f"[{_fmt_ms(ms)}]{txt}")
        for t in tmap.get(ms, []):
            if t and t != txt:
                lines.append(f"[{_fmt_ms(ms)}]{t}")
    return "\n".join(lines)


_NET_FAIL_STREAK = 0        # 联网失败计数（成功后清零，即"自上次成功以来"）
_NET_LAST_FAIL_TS = 0.0     # 最近一次联网失败的时刻
_NET_FAIL_LIMIT = 3         # 连续失败达到该次数后进入冷却
_NET_RETRY_INTERVAL = 120   # 冷却秒数，超过后自动重试联网
_NET_LOCK = threading.Lock()  # 并行转换时保护上述冷却状态


def _lyric_field(data: dict, key: str) -> tuple[str | None, bool]:
    """逐字段校验接口 JSON：只接受 dict 且 lyric 为 str；类型异常返回 (None, False)。"""
    block = data.get(key)
    if not isinstance(block, dict):
        return None, False
    val = block.get("lyric")
    if not isinstance(val, str):
        return None, False
    return val, True


def fetch_lyric(music_id: str, timeout: int = 8) -> tuple[str | None, str]:
    """按歌曲 ID 从网易云公开接口获取歌词（含翻译），返回 (合并LRC, 状态说明)。

    批量场景下累计多次联网失败（期间无一次成功，如断网）时进入冷却期，
    期间直接跳过联网，避免每个文件都白等超时；冷却结束后自动重试，网络恢复即自愈。
    """
    if not music_id.isdigit():
        return None, "歌词获取失败（元数据歌曲 ID 异常）"
    global _NET_FAIL_STREAK, _NET_LAST_FAIL_TS
    with _NET_LOCK:
        if (_NET_FAIL_STREAK >= _NET_FAIL_LIMIT
                and time.time() - _NET_LAST_FAIL_TS < _NET_RETRY_INTERVAL):
            return None, "歌词获取失败（多次联网失败，冷却中已跳过联网）"
    from urllib.request import Request, urlopen

    url = "https://music.163.com/api/song/lyric?id=%s&lv=1&kv=1&tv=-1" % music_id
    try:
        req = Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://music.163.com/",
        })
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        with _NET_LOCK:
            _NET_FAIL_STREAK = 0
    except Exception as e:
        with _NET_LOCK:
            _NET_FAIL_STREAK += 1
            _NET_LAST_FAIL_TS = time.time()
        return None, f"歌词获取失败（{e.__class__.__name__}，离线？）"

    if not isinstance(data, dict) or data.get("code") != 200:
        return None, "歌词获取失败（接口返回异常）"
    orig, orig_ok = _lyric_field(data, "lrc")
    if not orig_ok or not orig.strip():
        return None, "该歌曲没有可用的官方歌词"
    trans, trans_ok = _lyric_field(data, "tlyric")
    if trans_ok and trans.strip():
        return merge_lrc(orig, trans), "已获取官方歌词（含翻译）"
    note = "已获取官方歌词"
    if not trans_ok:
        note += "（翻译字段异常，已忽略翻译，保留原词）"
    return merge_lrc(orig, "" if not trans_ok else trans), note


LRC_OVERSHOOT_MS = 3000  # 本地 lrc 时间轴允许超出歌曲时长的余量


def _normalize_local_lrc(text: str) -> tuple[str, bool]:
    """把网易云客户端缓存格式的行（整行 JSON：{"t":毫秒,"c":[{"tx":..}]}）
    规范化为标准 LRC 行；普通行原样保留。返回 (规范化文本, 是否有转换)。"""
    out = []
    converted = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                ms = int(obj.get("t", 0))
                txt = "".join(
                    seg.get("tx", "") for seg in obj.get("c", []) if isinstance(seg, dict)
                ).strip()
                converted = True
                if txt:
                    out.append(f"[{_fmt_ms(ms)}]{txt}")
                continue
            except (ValueError, TypeError):
                pass
        out.append(line)
    return "\n".join(out), converted


def read_local_lrc(src: str, meta: dict | None) -> tuple[str | None, str]:
    """查找 NCM 同目录下同名的 .lrc（仅精确同名，不做模糊匹配）。

    带时间轴的做两项版本校验：时间轴超出歌曲时长、或远短于歌曲时长，
    都视为其他版本的歌词，拒绝使用（由调用方转用官方接口兜底）。
    """
    stem = os.path.splitext(src)[0]
    lrc_path = None
    for ext in (".lrc", ".LRC"):
        p = stem + ext
        if os.path.exists(p):
            lrc_path = p
            break
    if not lrc_path:
        return None, ""

    try:
        with open(lrc_path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return None, f"本地 lrc 读取失败（{e.__class__.__name__}）"
    # 依次严格尝试 utf-8-sig / gb18030 / utf-16（按 BOM）；全部失败宁可不用，
    # 也不做 replace 兜底——那会把乱码当"纯文本歌词"静默嵌进文件
    text = None
    for enc in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            cand = raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
        # 解出的 NUL/替换符说明选错编码（如 GB18030 四字节区吞掉 UTF-16 字节），拒用
        bad = sum(c in "\x00\ufffd" for c in cand)
        if bad and bad * 10 >= len(cand):
            return None, "本地 lrc 编码无法识别（解码结果含大量乱码），已跳过"
        text = cand
        break
    if text is None:
        return None, "本地 lrc 编码无法识别（非 UTF-8/GBK/UTF-16），已跳过"
    text, converted = _normalize_local_lrc(text)
    if not text.strip():
        return None, ""

    lines = _lrc_lines(text)
    if not lines:
        return text, "已找到本地 lrc（纯文本，无时间轴）"

    dur_ms = None
    try:
        dur_ms = int(meta.get("duration")) if meta and meta.get("duration") else None
    except (TypeError, ValueError):
        dur_ms = None
    lrc_ms = max(ms for ms, _ in lines)
    if dur_ms:
        if lrc_ms > dur_ms + LRC_OVERSHOOT_MS:
            return None, (f"本地 lrc 时间轴（{lrc_ms // 1000} 秒）超出歌曲时长"
                          f"（{dur_ms // 1000} 秒），疑似其他版本")
        if len(lines) >= 8 and lrc_ms < dur_ms * 0.4:
            return None, (f"本地 lrc 时间轴（{lrc_ms // 1000} 秒）远短于歌曲时长"
                          f"（{dur_ms // 1000} 秒），疑似其他版本")
    return text, "已找到本地同名 lrc" + ("（已规范化网易客户端格式）" if converted else "")


def find_lyric(src: str, meta: dict | None,
               local_first: bool = False) -> tuple[str | None, str]:
    """获取歌词。默认官方优先：按歌曲 ID 精确匹配，联网失败再用本地同名 lrc；
    local_first=True 时反过来，本地 lrc 优先。"""
    mid = str(meta.get("musicId") or "").strip() if meta else ""
    if local_first:
        lyric, note = read_local_lrc(src, meta)
        if lyric:
            return lyric, note
        if not mid:
            return None, (f"{note}；元数据中无歌曲 ID，无法联网兜底" if note
                          else "未找到歌词（无本地 lrc，元数据中也无歌曲 ID）")
        lyric, api_note = fetch_lyric(mid)
        return lyric, (f"{note}，已改用官方歌词：{api_note}" if note else api_note)
    # 官方优先
    if mid:
        lyric, api_note = fetch_lyric(mid)
        if lyric:
            return lyric, api_note
        lyric, note = read_local_lrc(src, meta)
        if lyric:
            return lyric, f"{api_note}，已改用本地同名 lrc"
        return None, (f"{api_note}；{note}" if note else api_note)
    lyric, note = read_local_lrc(src, meta)
    return lyric, note or "未找到歌词（元数据中无歌曲 ID，也无本地同名 lrc）"


_HAS_CJK = re.compile(r"[\u3400-\u9fff]")


def embed_metadata(dst: str, fmt: str, meta: dict | None, image: bytes,
                   lyric: str | None, write_tags: bool = True) -> str:
    """写入标签/封面/歌词。只增改元数据块，不动音频流，不影响无损校验。

    标签与歌词都不需要写入时直接跳过写入器（不打开、不重写文件）。
    """
    parts = []
    title = str(meta.get("musicName", "")) if meta else ""
    artist = _artist_names(meta)
    album = str(meta.get("album", "")) if meta else ""
    pic_mime = "image/png" if image[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    tags_needed = bool(write_tags and (title or artist or album or image))

    if not tags_needed and not lyric:
        return "无元数据可写入（已跳过写入器）"

    if fmt == "flac":
        from mutagen.flac import FLAC, Picture

        fl = FLAC(dst)
        if tags_needed:
            if title:
                fl["TITLE"] = title
            if artist:
                fl["ARTIST"] = artist
            if album:
                fl["ALBUM"] = album
            if title or artist or album:
                parts.append("标签已写入")
            if image and not fl.pictures:
                pic = Picture()
                pic.data = image
                pic.type = 3  # front cover
                pic.mime = pic_mime
                pic.desc = "Cover"
                fl.add_picture(pic)
                parts.append("封面已嵌入")
        if lyric:
            fl["LYRICS"] = lyric
        fl.save()
    else:
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TIT2, TPE1, USLT

        try:
            tags = ID3(dst)
        except ID3NoHeaderError:
            tags = ID3()
        if tags_needed:
            if title:
                tags.add(TIT2(encoding=3, text=title))
            if artist:
                tags.add(TPE1(encoding=3, text=artist))
            if album:
                tags.add(TALB(encoding=3, text=album))
            if title or artist or album:
                parts.append("标签已写入")
            if image and not any(k.startswith("APIC") for k in tags.keys()):
                tags.add(APIC(encoding=0, mime=pic_mime, type=3, desc="Cover", data=image))
                parts.append("封面已嵌入")
        if lyric:
            # 先确定新歌词实际使用的 (lang, desc)，只替换与它完全相同的条目，
            # 其他语言/描述的 USLT 一律保留；语言无法确定时用 und（不做语言识别）。
            lang = "chi" if _HAS_CJK.search(lyric) else "und"
            for k in list(tags.keys()):
                if not k.startswith("USLT"):
                    continue
                frame = tags[k]
                if (getattr(frame, "lang", "") == lang
                        and not getattr(frame, "desc", "")):
                    del tags[k]  # 同 (lang, desc) 的旧条目：替换而非叠加
            tags.add(USLT(encoding=3, lang=lang, desc="", text=lyric))
            parts.append("歌词已写入")
        tags.save(dst, v2_version=3)
    if lyric and "歌词已写入" not in parts:
        parts.append("歌词已写入")
    return "、".join(parts) if parts else "无元数据可写入"


# ---------------- 转换 ----------------


_INVALID_FN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_stem(artist: str, title: str) -> str:
    """按元数据生成「歌手 - 歌名」文件名主干：清洗非法字符，过长/为空返回 ""。

    多歌手在文件名内用 ", " 连接（标签内的 "/" 是播放器惯例，保持不变）。
    """
    artist = artist.replace("/", ", ")
    parts = [p for p in (_INVALID_FN.sub("", artist).strip(" ."),
                         _INVALID_FN.sub("", title).strip(" .")) if p]
    stem = " - ".join(parts).strip(" .")  # Windows 文件名不能以点/空格结尾
    if not stem or len(stem) > 120:  # 留出目录与后缀余量，避免逼近 MAX_PATH
        return ""
    return stem


@dataclass
class ConvertResult:
    src: str
    dst: str = ""
    ok: bool = False
    fmt: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    size: int = 0
    ncm_crc: int | None = None  # NCM 内记录的 CRC，仅展示
    struct_ok: bool | None = None
    struct_detail: str = ""
    deep_ok: bool | None = None  # True 仅代表 FLAC 参考 MD5 一致
    deep_detail: str = ""
    deep_state: str = DEEP_NOT_RUN
    duration: str = ""
    meta_status: str = ""  # 标签/封面写入情况
    lyric_status: str = ""  # 歌词获取情况
    error: str = ""
    warning: str = ""
    cancelled: bool = False
    submitted: bool = False
    verified: bool = False
    status: str = STATUS_FAILED
    success_label: str = "失败"
    strict: bool = False


def _convert_temp_path(out_dir: str) -> str:
    fd, p = tempfile.mkstemp(prefix=".ncm_tmp_", suffix=".part", dir=out_dir)
    os.close(fd)
    return p


def convert(
    src: str,
    out_dir: str,
    overwrite: bool = False,
    deep_check: bool = True,
    embed_tags: bool = True,
    embed_lyric: bool = True,
    local_lyric_first: bool = False,
    rename_by_meta: bool = False,
    cancel_check=None,
    progress=None,
    stage=None,
    strict: bool = False,
    protected_inputs=None,
    registry: TargetRegistry | None = None,
) -> ConvertResult:
    """解密单个 NCM 文件到 out_dir。

    安全顺序：写私有临时音频 → 结构校验 → 标签/歌词 → 深度校验 → 取消检查
    → 关闭句柄 → 一次性提交正式文件。失败/取消只清理本任务自己的临时文件。
    """
    r = ConvertResult(src=src)
    r.strict = strict
    temp = ""
    claim = ""
    final = ""
    registered: list[str] = []
    protected = list(protected_inputs or [])
    if not any(paths_alias(src, p) for p in protected):
        protected.append(src)

    try:
        ncm = NcmFile(src)
        r.fmt = ncm.fmt
        r.title = str(ncm.meta.get("musicName", "")) if ncm.meta else ""
        r.artist = _artist_names(ncm.meta)
        r.album = str(ncm.meta.get("album", "")) if ncm.meta else ""
        r.ncm_crc = ncm.crc32 or None

        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(src))[0]
        if rename_by_meta:
            stem = safe_stem(r.artist, r.title) or stem
        base = os.path.join(out_dir, stem + "." + r.fmt)

        # 1) 任务独占的临时音频（mkstemp 已用 O_EXCL 创建，不会与他人共用）
        temp = _convert_temp_path(out_dir)

        # 2) 写临时音频
        if stage:
            stage("解密写出")
        done = 0
        last_cb = 0
        with open(temp, "wb") as out:
            for chunk in ncm.iter_audio():
                _raise_if_cancelled(cancel_check)
                out.write(chunk)
                done += len(chunk)
                if progress and (done - last_cb >= (1 << 18) or done >= ncm.audio_size):
                    last_cb = done
                    progress(done, ncm.audio_size)
        _raise_if_cancelled(cancel_check)

        # 3) 先确认原始音频结构（在写任何标签之前）
        if stage:
            stage("结构校验")
        r.struct_ok, r.struct_detail = verify_structure(temp, r.fmt)
        if not r.struct_ok:
            r.error = f"输出结构校验未通过：{r.struct_detail}"
            finalize_result(r)
            return r

        if r.fmt == "flac":
            info = parse_flac_info(temp)
            r.duration = _flac_duration(info)

        # 4) 歌词（网络/本地）+ 标签/封面，只写临时文件
        lyric = None
        if embed_lyric:
            if stage:
                stage("获取歌词")
            _raise_if_cancelled(cancel_check)
            lyric, r.lyric_status = find_lyric(src, ncm.meta,
                                               local_first=local_lyric_first)
            _raise_if_cancelled(cancel_check)
        if embed_tags or lyric:
            if stage:
                stage("写入标签/封面")
            try:
                r.meta_status = embed_metadata(temp, r.fmt, ncm.meta, ncm.image, lyric,
                                               write_tags=embed_tags)
            except Exception as e:
                r.meta_status = f"元数据写入失败：{e}"
        else:
            r.meta_status = "无元数据可写入（已跳过写入器）"

        # 5) 写标签/歌词之后，重新确认"实际准备提交的最终文件"仍然有合法音频结构。
        #    不能沿用写标签前的结果：标签写入失败/损坏会让文件读不到 STREAMINFO，
        #    这属于结构错误，必须在提交前失败，即使关闭了深检也不能放行。
        if stage:
            stage("结构复检")
        _raise_if_cancelled(cancel_check)
        r.struct_ok, r.struct_detail = verify_structure(temp, r.fmt)
        if not r.struct_ok:
            r.error = (f"最终输出结构校验未通过：{r.struct_detail}"
                       f"（标签/歌词写入后文件已损坏，未提交）")
            finalize_result(r)
            return r

        info2 = None
        if r.fmt == "flac":
            info2 = parse_flac_info(temp)
            r.duration = _flac_duration(info2)
            if not info2:
                r.struct_ok = False
                r.struct_detail = "最终文件读不到 STREAMINFO"
                r.error = "最终输出结构校验未通过：读不到 STREAMINFO（未提交）"
                finalize_result(r)
                return r

        # 6) 深度校验最终临时音频（含刚写入的标签后的整体可解码性）
        if deep_check:
            if stage:
                stage("深度无损校验")
            r.deep_state, r.deep_detail = deep_verify(temp, r.fmt, info2, cancel_check)
        else:
            r.deep_state, r.deep_detail = DEEP_DISABLED, "已关闭深度校验（未做解码验证）"
        if r.deep_state == DEEP_VERIFIED:
            r.deep_ok = True
        elif r.deep_state in (DEEP_MISMATCH, DEEP_FAILED):
            r.deep_ok = False
        else:
            r.deep_ok = None

        # 7) 提交前最后一次取消检查
        _raise_if_cancelled(cancel_check)

        if r.deep_state == DEEP_FAILED:
            r.error = f"音频不可解码：{r.deep_detail}"
            finalize_result(r)
            return r
        if r.deep_state == DEEP_MISMATCH and strict:
            r.error = f"严格模式下深度校验失败，未提交文件：{r.deep_detail}"
            finalize_result(r)
            return r
        if not commit_allowed(r, strict):
            r.error = r.error or "未通过最终判定，未提交文件"
            finalize_result(r)
            return r

        # 8) 关闭句柄（with 已关闭）后一次性提交。每一次真正落盘前都必须再检查取消，
        #    重名换号重试时同样检查；一旦发现取消就放弃提交，旧目标与占位都不留痕迹。
        force_new = r.deep_state == DEEP_MISMATCH  # 警告结果不得覆盖旧文件
        if not force_new:
            final, claim = _pick_destination(base, overwrite, protected, registry)
        else:
            final, claim = _pick_destination(base, False, protected, registry)
        if registry is not None:
            registered.append(final)

        if stage:
            stage("提交输出")

        def _abort_if_cancelled():
            """提交前取消：释放占位与注册，按"已取消"收尾（不提交、不动旧目标）。"""
            if _cancel_now(cancel_check):
                raise Cancelled(CANCEL_MESSAGE)

        _abort_if_cancelled()
        if overwrite and not force_new:
            os.replace(temp, final)  # 用户允许覆盖，且已通过当前策略
            temp = ""
        else:
            while True:
                _abort_if_cancelled()
                try:
                    _commit_no_overwrite(temp, final)
                    temp = ""
                    break
                except FileExistsError:
                    # 别的实例刚提交同名文件：换下一个编号重试（仍不覆盖）
                    _abort_if_cancelled()
                    _drop_claim(claim)
                    claim = ""
                    if registry is not None:
                        registry.release(final)
                        registered.remove(final)
                    final, claim = _pick_destination(base, False, protected, registry)
                    if registry is not None:
                        registered.append(final)
                except OSError as e:
                    if getattr(e, "winerror", None) == 183 or e.errno == 17:
                        continue
                    raise

        r.dst = final
        r.submitted = True
        if r.deep_state == DEEP_MISMATCH:
            r.warning = ("音频可解码但 MD5 不一致；文件已保留在不覆盖旧文件的新路径，"
                         "此结果仅为警告")
        r.size = os.stat(final).st_size
        if r.fmt == "flac":
            r.duration = _flac_duration(parse_flac_info(final))
    except Cancelled:
        r.cancelled = True
        r.error = CANCEL_MESSAGE
    except Exception as e:
        r.error = str(e)
    finally:
        # 只清理本任务亲自创建、且尚未被提交消耗的东西
        if temp:
            try:
                os.remove(temp)
            except OSError:
                pass
        _drop_claim(claim)
        if registry is not None:
            # 成功提交的目标名保留到整批结束，确保同批后续输入必须编号、
            # 不能把刚写好的结果当"同批另一份"再覆盖一次；失败/取消的目标名立即释放。
            keep = path_key(r.dst) if r.submitted else None
            for p in registered:
                if keep is None or path_key(p) != keep:
                    registry.release(p)

    finalize_result(r)
    return r


# ---------------- 批处理引擎（GUI/CLI 共用，可无窗口测试） ----------------


def run_batch(files, jobs: int, do_one, cancel_check=None, on_result=None,
              on_skip=None):
    """按并行数维持有限数量的在途任务；取消后停止补充，未开始项补记终态。

    do_one(path) -> ConvertResult。返回按输入顺序排列的完整结果列表（每项都有终态）。
    """
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    total = len(files)
    results: dict[int, ConvertResult] = {}
    limit = max(1, int(jobs))
    pool = ThreadPoolExecutor(max_workers=limit)
    pending: dict = {}
    next_i = 0
    cancelled = lambda: bool(cancel_check is not None and cancel_check())

    def submit_one(i):
        p = files[i]
        try:
            return do_one(p)
        except Exception as e:  # 防御：调用方实现不应抛出
            return finalize_result(ConvertResult(src=p, error=str(e)))

    try:
        while next_i < total and len(pending) < limit and not cancelled():
            pending[pool.submit(submit_one, next_i)] = next_i
            next_i += 1
        while pending:
            done_set, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for fu in done_set:
                i = pending.pop(fu)
                r = fu.result()
                results[i] = r
                if on_result:
                    on_result(i, files[i], r)
            while next_i < total and len(pending) < limit and not cancelled():
                pending[pool.submit(submit_one, next_i)] = next_i
                next_i += 1
    finally:
        for fu in pending:  # 异常退出时不丢在途结果
            i = pending[fu]
            try:
                results[i] = fu.result()
            except Exception as e:
                results[i] = finalize_result(ConvertResult(src=files[i], error=str(e)))
        pool.shutdown(wait=True)

    for i in range(total):
        if i not in results:
            r = make_unstarted_result(files[i])
            results[i] = r
            if on_skip:
                on_skip(i, files[i], r)
    return [results[i] for i in range(total)]


# ---------------- CSV 报告 ----------------


def write_report(path: str, results: list, protected_paths=None) -> None:
    """导出 CSV（utf-8-sig）。先写同目录临时文件，完成后再原子提交。"""
    import csv

    target = os.path.abspath(path)
    protect = list(protected_paths or [])
    protect += [r.src for r in results if r.src]
    protect += [r.dst for r in results if r.dst]
    for p in protect:
        if paths_alias(target, p):
            raise ValueError(f"报告路径与输入/输出文件冲突，拒绝写入：{p}")

    folder = os.path.dirname(target) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ncm_report_", suffix=".csvtmp", dir=folder)
    cols = [
        ("src", "源文件"), ("dst", "输出文件"), ("__success__", "成功"),
        ("fmt", "格式"), ("title", "歌名"), ("artist", "歌手"), ("album", "专辑"),
        ("duration", "时长"), ("size", "字节数"), ("struct_ok", "结构校验"),
        ("struct_detail", "结构详情"), ("deep_ok", "深度校验"),
        ("deep_detail", "深度详情"), ("__check__", "校验结论"),
        ("meta_status", "元数据状态"), ("lyric_status", "歌词状态"),
        ("warning", "警告"), ("error", "错误"),
    ]
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow([h for _, h in cols])
            for r in results:
                row = []
                for k, _ in cols:
                    if k == "__success__":
                        v = csv_success_text(r)
                    elif k == "__check__":
                        v = describe_check(r)
                    else:
                        v = getattr(r, k)
                        if v is True:
                            v = "通过"
                        elif v is False:
                            v = "失败"
                        elif v is None:
                            v = "跳过" if k in ("struct_ok", "deep_ok") else ""
                    row.append(v)
                w.writerow(row)
        os.replace(tmp, target)
        tmp = ""
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass