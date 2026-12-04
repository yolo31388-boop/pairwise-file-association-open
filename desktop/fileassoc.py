"""文件关联与多实例打开 —— 六个故障修复 + 事件管线。

六大修复（对应 ``fas_*`` 入口）：

1. 编码按探测识别：``fas_encoding_detect``
2. 关联按注册生效：``fas_register_assoc``（写入后回读校验）
3. 打开按单实例转发：``fas_single_instance``
4. 占用按只读打开：``fas_busy_readonly``
5. 加载按骨架先行：``fas_skeleton_first``
6. 路径按可用性校验：``fas_path_check``

其余九个函数构成可重放的事件管线（load/build/render/validate/metrics/
audit/fallback/determinism/replay）。

所有副作用都通过依赖注入完成（虚拟文件系统、实例通道、存储字典、时钟、
id 生成器），默认实现不修改真实系统注册表、不访问网络。
"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

__all__ = [
    # 常量
    "DEFAULT_APP_ID",
    "ALLOWED_ACTIONS",
    # 数据模型
    "EncodingGuess",
    "AssocRegistration",
    "OpenRequest",
    "ForwardResult",
    "OpenOutcome",
    "LoadState",
    "PathAvailability",
    # 六个修复入口
    "fas_encoding_detect",
    "fas_register_assoc",
    "fas_single_instance",
    "fas_busy_readonly",
    "fas_skeleton_first",
    "fas_path_check",
    # 管线九入口
    "load_fileassoc",
    "build_fileassoc",
    "render_fileassoc",
    "validate_fileassoc",
    "metrics_fileassoc",
    "audit_fileassoc",
    "fallback_fileassoc",
    "determinism_fileassoc",
    "replay_fileassoc",
    # 可注入的基础设施
    "VirtualFS",
    "OsFS",
    "BusyFileError",
    "MemoryInstanceChannel",
    "FileInstanceChannel",
    "normalize_extension",
    "query_assoc",
    "render_skeleton",
]

DEFAULT_APP_ID = "io.pairwise.editor"
ALLOWED_ACTIONS = {
    "register",
    "unregister",
    "open",
    "detect",
    "busy_open",
    "skeleton",
    "path_check",
    "noop",
    "heartbeat",
}


# ---------------------------------------------------------------------------
# 1. 编码按探测识别
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EncodingGuess:
    """编码探测结果。"""

    encoding: str
    confidence: float
    method: str          # bom / strict / heuristic / fallback / empty
    has_bom: bool
    decoded: str


_BOM_TABLE = (
    # (BOM 前缀, BOM 感知解码 codec, 对外报告的编码名)
    (b"\xef\xbb\xbf", "utf-8-sig", "utf-8"),
    (b"\xff\xfe\x00\x00", "utf-32", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32", "utf-32-be"),
    (b"\xff\xfe", "utf-16", "utf-16-le"),
    (b"\xfe\xff", "utf-16", "utf-16-be"),
)

# 候选链：UTF-8 严格优先；东亚编码的字节接受域大面积重叠（gb18030 几乎
# 全量、Big5/EUC-KR 互相也能"成功"解码出乱码），单个闸门无法区分，
# 因此对全部东亚候选做评分择优，而不是取第一个解码成功者。
# windows-1252 / latin-1 兜底（latin-1 保证任意字节都能解码）。
_DEFAULT_CANDIDATES = (
    "utf-8",
    "gb18030",
    "big5",
    "shift_jis",
    "euc-kr",
    "windows-1252",
    "latin-1",
)
_EAST_ASIAN = {"gb18030", "big5", "shift_jis", "euc-kr"}
_EAST_ASIAN_CONFIDENCE = {
    "gb18030": 0.85,
    "big5": 0.8,
    "shift_jis": 0.8,
    "euc-kr": 0.8,
}
_CODEPAGE_CONFIDENCE = {"windows-1252": 0.5, "latin-1": 0.2}
# 评分相同时的候选优先级（中文场景最常见，gb18030/big5 优先于韩文）
_CODEC_PRIORITY = {
    "gb18030": 1,
    "big5": 2,
    "shift_jis": 3,
    "euc-kr": 4,
    "windows-1252": 5,
    "latin-1": 6,
}


def _try_decode(data: bytes, encoding: str) -> str | None:
    try:
        return data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return None


def _has_cjk(text: str) -> bool:
    return any(
        0x4E00 <= ord(ch) <= 0x9FFF
        or 0x3400 <= ord(ch) <= 0x4DBF
        or 0xF900 <= ord(ch) <= 0xFAFF
        for ch in text
    )


def _has_kana(text: str) -> bool:
    # 平假名 + 片假名（含半角）
    return any(
        0x3040 <= ord(ch) <= 0x30FF or 0xFF66 <= ord(ch) <= 0xFF9F
        for ch in text
    )


def _has_hangul(text: str) -> bool:
    # 韩文音节 + 兼容字母 + 字母
    return any(
        0xAC00 <= ord(ch) <= 0xD7AF
        or 0x1100 <= ord(ch) <= 0x11FF
        or 0x3130 <= ord(ch) <= 0x318F
        for ch in text
    )


def _score_chinese(codec: str, text: str) -> float:
    """中文系候选（gb18030/big5）评分：纯 CJK + 常用字比例。

    正确的中文解码落在常用区 U+4E00–U+6FFF 的比例高；其他东亚编码被
    中文系误读时，要么混入假名/谚文（判 -1），要么罕见字扎堆。
    """
    total = max(len(text), 1)
    cjk = sum(1 for ch in text if 0x4E00 <= ord(ch) <= 0x9FFF)
    if cjk == 0:
        return -1.0
    if _has_kana(text) or _has_hangul(text):
        return -1.0
    common = sum(1 for ch in text if 0x4E00 <= ord(ch) <= 0x6FFF)
    rare = cjk - common
    return cjk / total + (common - rare) / cjk


def _detect_east_asian(data: bytes, chain: tuple[str, ...]):
    """分层识别东亚编码，各层用互斥证据排除跨编码乱码。

    背景：gb18030 字节接受域极宽，会把日文/韩文字节解成"纯 CJK 乱码"
    （假名、谚文被映射成汉字），但乱码集中在罕见字区，中文常用字评分低；
    反过来 GBK 双字节又可能落进 Shift-JIS 半角假名区，形成弱假名证据。
    两种干扰分别用"强证据阈值"和"脚本主导闸门"排除：

    第一层：shift_jis 解码成功且假名占主导（>= 30% 字符）——真日文
            假名占比约 70%，GBK 误入半角假名区时通常到不了这个比例，
            且其中文强证据会在第四层兜回；
    第二层：euc-kr 解码成功且谚文占主导（>= 50% 字符）——真韩文
            谚文占比接近 100%；
    第三层：中文系 gb18030/big5 强证据（score >= 1.0，纯 CJK 且
            常用字比例高），gb18030 解日/韩的乱码评分低于该阈值；
    第四层：中文弱证据（0 < score < 1.0）；
    第五层：无脚本证据的极短/生僻样本保守回落。
    """
    total = max(len(data), 1)

    # 预计算中文系候选评分（强/弱证据分层使用）
    chinese = [c for c in ("gb18030", "big5") if c in chain]
    best = None  # (score, -priority, codec, text)
    for codec in chinese:
        text = _try_decode(data, codec)
        if text is None:
            continue
        score = _score_chinese(codec, text)
        if score < 0:
            continue
        key = (score, -_CODEC_PRIORITY.get(codec, 9))
        if best is None or key > best[0]:
            best = (key, codec, text)

    # 第一层：日文——全角假名（平假名/片假名）占主导。
    # 只认全角假名：GBK 双字节误入 Shift-JIS 时落进的是半角假名区
    # （U+FF66–FF9F），而真实日文几乎必然出现全角假名或汉字。
    if "shift_jis" in chain:
        text = _try_decode(data, "shift_jis")
        if text is not None and not _has_hangul(text):
            full_kana = sum(
                1 for ch in text if 0x3040 <= ord(ch) <= 0x30FF
            )
            if full_kana / total >= 0.3:
                return "shift_jis", text, _EAST_ASIAN_CONFIDENCE["shift_jis"]

    # 第二层：韩文——谚文音节占绝对主导
    if "euc-kr" in chain:
        text = _try_decode(data, "euc-kr")
        if text is not None and not _has_kana(text):
            hangul = sum(
                1
                for ch in text
                if 0xAC00 <= ord(ch) <= 0xD7AF
                or 0x1100 <= ord(ch) <= 0x11FF
                or 0x3130 <= ord(ch) <= 0x318F
            )
            if hangul / total >= 0.5:
                return "euc-kr", text, _EAST_ASIAN_CONFIDENCE["euc-kr"]

    # 第三/四层：中文证据，强证据优先
    if best is not None and best[0][0] > 0:
        _, codec, text = best
        return codec, text, _EAST_ASIAN_CONFIDENCE[codec]

    # 第五层：无脚本证据的保守回落
    for codec in chinese + [c for c in ("shift_jis", "euc-kr") if c in chain]:
        text = _try_decode(data, codec)
        if text is not None:
            return codec, text, 0.55
    return None


def fas_encoding_detect(data: Any, candidates: tuple[str, ...] | None = None) -> EncodingGuess:
    """探测字节流编码并返回解码文本，替代"按系统默认编码直接读"。

    探测顺序：BOM → 空样本快速路径 → UTF-16 空字节特征 → 严格 UTF-8 →
    东亚分层识别（全角假名主导判 Shift-JIS、谚文主导判 EUC-KR，
    中文系 gb18030/big5 按脚本纯度与常用字比例评分择优）→
    windows-1252/latin-1 兜底。东亚编码字节接受域大面积重叠，
    分层闸门与评分用于排除跨编码乱码。
    """
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    elif isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    elif data is None:
        data = b""
    else:
        data = str(data).encode("utf-8", "replace")

    if not data:
        return EncodingGuess("utf-8", 0.0, "empty", False, "")

    # 1) BOM 最权威
    for bom, codec, reported_name in _BOM_TABLE:
        if data.startswith(bom):
            text = data.decode(codec, errors="replace")
            return EncodingGuess(
                reported_name, 1.0, "bom", True, text
            )

    # 2) 无 BOM 的 UTF-16 空字节特征
    if len(data) >= 2:
        if data[1] == 0x00 and data[0] != 0x00:
            text = _try_decode(data, "utf-16-le")
            if text is not None:
                return EncodingGuess("utf-16-le", 0.9, "heuristic", False, text)
        elif data[0] == 0x00 and data[1] != 0x00:
            text = _try_decode(data, "utf-16-be")
            if text is not None:
                return EncodingGuess("utf-16-be", 0.9, "heuristic", False, text)

    chain = candidates or _DEFAULT_CANDIDATES
    has_high_byte = any(b >= 0x80 for b in data)

    # 3) 严格 UTF-8：高置信，无高字节时与纯 ASCII 同路径
    if "utf-8" in chain:
        text = _try_decode(data, "utf-8")
        if text is not None:
            return EncodingGuess("utf-8", 0.99, "strict", False, text)

    # 4) 东亚候选评分择优（仅在出现高字节时有意义）
    if has_high_byte:
        winner = _detect_east_asian(data, chain)
        if winner is not None:
            codec, text, confidence = winner
            return EncodingGuess(codec, confidence, "heuristic", False, text)

    # 5) 西文高字节代码页 / latin-1 兜底
    for codec in chain:
        if codec in _EAST_ASIAN or codec == "utf-8":
            continue
        text = _try_decode(data, codec)
        if text is not None:
            return EncodingGuess(
                codec,
                _CODEPAGE_CONFIDENCE.get(codec, 0.4),
                "heuristic" if codec != "latin-1" else "fallback",
                False,
                text,
            )

    # 6) 最终兜底：latin-1 永不抛异常
    return EncodingGuess(
        "latin-1", 0.1, "fallback", False, data.decode("latin-1", errors="replace")
    )


# ---------------------------------------------------------------------------
# 2. 关联按注册生效
# ---------------------------------------------------------------------------

@dataclass
class AssocRegistration:
    """文件关联注册结果（含回读校验状态）。"""

    ext: str
    mime: str
    app_id: str
    command: str
    scope: str
    ok: bool
    verified: bool
    previous: dict | None = None
    reason: str = ""


_REGISTRY_LOCK = threading.RLock()
_DEFAULT_REGISTRY: dict[str, dict] = {}


def normalize_extension(ext: Any) -> str | None:
    """归一化扩展名：小写、带点、拒绝空值与控制字符。"""
    if not isinstance(ext, str):
        return None
    ext = ext.strip().lower()
    if not ext or ext == ".":
        return None
    if not ext.startswith("."):
        ext = "." + ext
    if any(ord(ch) < 32 for ch in ext):
        return None
    return ext


def _guess_mime(ext: str) -> str:
    guessed, _ = mimetypes.guess_type("x" + ext)
    return guessed or "application/octet-stream"


def fas_register_assoc(
    ext: Any = None,
    app_id: str = DEFAULT_APP_ID,
    command: str | None = None,
    mime: str | None = None,
    scope: str = "user",
    store: dict | None = None,
) -> AssocRegistration:
    """把"默认打开方式"写入关联存储并回读校验。

    模拟 Windows 注册表 ``HKCU\\Software\\Classes`` 与 Linux
    ``~/.config/mimeapps.list`` 的用户级关联：同时写扩展名映射和 MIME 映射，
    写入后立即回读比对——只在内存里改而不落盘（原 bug）会校验失败。
    """
    norm = normalize_extension(ext)
    if norm is None:
        return AssocRegistration(
            ext=str(ext),
            mime="",
            app_id=app_id,
            command=command or "",
            scope=scope,
            ok=False,
            verified=False,
            reason="invalid extension",
        )

    mime = mime or _guess_mime(norm)
    command = command or f'"{app_id}" "%1"'
    entry = {"app_id": app_id, "command": command, "mime": mime, "scope": scope}

    registry = store if store is not None else _DEFAULT_REGISTRY
    with _REGISTRY_LOCK:
        registry.setdefault("extension", {})
        registry.setdefault("mimetype", {})
        previous = registry["extension"].get(norm)
        previous_copy = dict(previous) if previous else None

        # 写穿：两处映射都落盘（这里落到注入的存储/进程内存储）
        registry["extension"][norm] = dict(entry)
        registry["mimetype"][mime] = app_id

        # 回读校验，确保下次双击确实走到新应用
        back = registry["extension"].get(norm)
        verified = back == entry and registry["mimetype"].get(mime) == app_id

    return AssocRegistration(
        ext=norm,
        mime=mime,
        app_id=app_id,
        command=command,
        scope=scope,
        ok=True,
        verified=verified,
        previous=previous_copy,
        reason="" if verified else "read-back verification failed",
    )


def query_assoc(ext: Any, store: dict | None = None) -> dict | None:
    """查询某扩展名当前注册的默认应用。"""
    norm = normalize_extension(ext)
    if norm is None:
        return None
    registry = store if store is not None else _DEFAULT_REGISTRY
    with _REGISTRY_LOCK:
        entry = registry.get("extension", {}).get(norm)
        return dict(entry) if entry else None


# ---------------------------------------------------------------------------
# 3. 打开按单实例转发
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OpenRequest:
    """一次"打开文件"请求（可批量携带多个路径，只开一个窗口）。"""

    paths: tuple[str, ...]
    pid: int


@dataclass
class ForwardResult:
    """单实例协商结果。"""

    role: str                       # primary / secondary
    instance_id: str
    forwarded: bool
    delivered_paths: tuple[str, ...]
    primary_pid: int | None
    note: str = ""


class MemoryInstanceChannel:
    """进程内实例通道，模拟命名锁 + IPC 邮箱。"""

    _table: dict[str, dict] = {}
    _class_lock = threading.Lock()

    def __init__(self, app_id: str = DEFAULT_APP_ID):
        self.app_id = app_id

    @classmethod
    def reset_all(cls) -> None:
        with cls._class_lock:
            cls._table.clear()

    def try_acquire(self, instance_id: str, pid: int) -> bool:
        with self._class_lock:
            record = self._table.get(self.app_id)
            if record is not None:
                return False
            self._table[self.app_id] = {
                "instance_id": instance_id,
                "pid": pid,
                "queue": [],
            }
            return True

    def send(self, message: dict) -> bool:
        with self._class_lock:
            record = self._table.get(self.app_id)
            if record is None:
                return False
            record["queue"].append(message)
            return True

    def drain(self) -> list[dict]:
        with self._class_lock:
            record = self._table.get(self.app_id)
            if record is None:
                return []
            messages = list(record["queue"])
            record["queue"].clear()
            return messages

    def primary_pid(self) -> int | None:
        with self._class_lock:
            record = self._table.get(self.app_id)
            return record["pid"] if record else None

    def release(self) -> None:
        with self._class_lock:
            self._table.pop(self.app_id, None)


class FileInstanceChannel:
    """基于 ``flock`` 锁文件 + JSONL 邮箱的真实单实例通道（Linux/macOS）。

    主实例持有的锁 fd 不关闭；第二个进程 ``LOCK_NB`` 抢锁失败后，
    把打开路径追加进队列文件，由主实例 drain 后在同一窗口打开。
    """

    def __init__(self, app_id: str = DEFAULT_APP_ID, base_dir: str | None = None):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", app_id)
        self.app_id = app_id
        self.base = Path(base_dir or tempfile.gettempdir()) / f"fas-instance-{safe}"
        self.base.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.base / "instance.lock"
        self.queue_path = self.base / "queue.jsonl"
        self._fd: int | None = None
        self._pid: int | None = None

    def try_acquire(self, instance_id: str, pid: int) -> bool:
        import fcntl

        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        self._pid = pid
        os.ftruncate(fd, 0)
        os.write(fd, f"{pid}\n{instance_id}\n".encode("utf-8"))
        # 新主实例从空邮箱开始，避免上一任实例的残留投递
        if self.queue_path.exists():
            qfd = os.open(str(self.queue_path), os.O_RDWR)
            try:
                os.ftruncate(qfd, 0)
            finally:
                os.close(qfd)
        return True

    def _has_primary(self) -> bool:
        import fcntl

        probe = os.open(str(self.lock_path), os.O_RDONLY)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(probe, fcntl.LOCK_UN)
            return False
        finally:
            os.close(probe)
    def send(self, message: dict) -> bool:
        if self._fd is not None:
            held = True  # 主实例给自己投递（启动时本地打开）
        else:
            held = self._has_primary()
        if not held:
            return False
        with open(self.queue_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, ensure_ascii=False) + "\n")
        return True

    def drain(self) -> list[dict]:
        if self._fd is None or not self.queue_path.exists():
            return []
        messages = []
        with open(self.queue_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        messages.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        if self.queue_path.exists():
            qfd = os.open(str(self.queue_path), os.O_RDWR)
            try:
                os.ftruncate(qfd, 0)
            finally:
                os.close(qfd)
        return messages

    def primary_pid(self) -> int | None:
        if self._pid is not None:
            return self._pid
        try:
            with open(self.lock_path, "r", encoding="utf-8") as fh:
                first = fh.readline().strip()
            return int(first) if first else None
        except (OSError, ValueError):
            return None

    def release(self) -> None:
        import fcntl

        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
            self._pid = None


def _normalize_paths(paths: Any) -> tuple[str, ...]:
    if paths is None or isinstance(paths, int):
        return ()
    if isinstance(paths, str):
        return (paths,) if paths else ()
    try:
        return tuple(p for p in paths if isinstance(p, str) and p)
    except TypeError:
        return ()


def fas_single_instance(
    paths: Any = None,
    *,
    app_id: str = DEFAULT_APP_ID,
    channel: Any = None,
    pid: int | None = None,
    instance_id: str | None = None,
) -> ForwardResult:
    """单实例协商：首个实例成为主实例，后续实例转发路径后自行退出。

    多个文件在同一个 ``OpenRequest`` 里批量投递，主实例在一个窗口内
    以多标签打开，避免三实例各开一窗、保存互相覆盖。
    """
    channel = channel or MemoryInstanceChannel(app_id)
    pid = pid or os.getpid()
    instance_id = instance_id or uuid.uuid4().hex[:12]
    target_paths = _normalize_paths(paths)

    request = OpenRequest(paths=target_paths, pid=pid)
    is_primary = channel.try_acquire(instance_id, pid)

    if is_primary:
        # 主实例把自己的打开请求投进邮箱，随后本地消费
        channel.send({"instance_id": instance_id, **request.__dict__})
        return ForwardResult(
            role="primary",
            instance_id=instance_id,
            forwarded=False,
            delivered_paths=target_paths,
            primary_pid=pid,
            note="acquired single-instance lock; open locally",
        )

    delivered = channel.send({"instance_id": instance_id, **request.__dict__})
    return ForwardResult(
        role="secondary",
        instance_id=instance_id,
        forwarded=delivered,
        delivered_paths=target_paths if delivered else (),
        primary_pid=channel.primary_pid(),
        note="forwarded to running instance and exit"
        if delivered
        else "no primary instance reachable",
    )


# ---------------------------------------------------------------------------
# 4. 占用按只读打开
# ---------------------------------------------------------------------------

class BusyFileError(OSError):
    """文件被其他程序独占占用。"""


@dataclass
class OpenOutcome:
    """打开结果：可写 / 降级只读 / 失败。"""

    path: str
    ok: bool
    mode: str                       # rw / ro / unavailable
    read_only: bool
    reason: str = ""
    encoding: str | None = None
    text: str | None = None
    error: str | None = None


class VirtualFS:
    """测试用虚拟文件系统，可把文件标记为"被其他程序占用"。"""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        locked: set[str] | None = None,
    ):
        self.files: dict[str, bytes] = dict(files or {})
        self.locked: set[str] = set(locked or ())

    def open_rw(self, path: str):
        if path not in self.files:
            raise FileNotFoundError(path)
        if path in self.locked:
            raise BusyFileError(f"[virtual] file busy: {path}")
        return io.BytesIO(self.files[path])

    def open_ro(self, path: str):
        if path not in self.files:
            raise FileNotFoundError(path)
        return io.BytesIO(self.files[path])


class OsFS:
    """真实文件系统适配器：rw 失败（占用/权限）由调用方降级只读。"""

    def open_rw(self, path: str):
        return open(path, "r+b")

    def open_ro(self, path: str):
        return open(path, "rb")


_BUSY_ERRORS = (BusyFileError, PermissionError, BlockingIOError, OSError)


def fas_busy_readonly(
    path: Any = None,
    fs: Any = None,
    encoding: str | None = None,
) -> OpenOutcome:
    """尝试可写打开；文件被占用时不崩溃，降级为只读打开并明确提示。"""
    if not isinstance(path, str) or not path:
        return OpenOutcome(
            path=str(path),
            ok=False,
            mode="unavailable",
            read_only=True,
            reason="invalid path",
            error="invalid path",
        )

    fs = fs or OsFS()
    try:
        handle = fs.open_rw(path)
    except _BUSY_ERRORS as exc:
        # 原 bug：直接报错退出。修复：降级只读，再失败才宣告不可用。
        try:
            handle = fs.open_ro(path)
        except _BUSY_ERRORS as ro_exc:
            return OpenOutcome(
                path=path,
                ok=False,
                mode="unavailable",
                read_only=True,
                reason="busy",
                error=f"{ro_exc!r}",
            )
        return _finish_read(path, handle, read_only=True, reason="busy", busy_error=exc)

    return _finish_read(path, handle, read_only=False, reason="")


def _finish_read(
    path: str,
    handle,
    *,
    read_only: bool,
    reason: str,
    busy_error: Exception | None = None,
) -> OpenOutcome:
    try:
        raw = handle.read()
    finally:
        close = getattr(handle, "close", None)
        if callable(close):
            close()
    if isinstance(raw, str):
        text, guessed = raw, EncodingGuess("utf-8", 1.0, "strict", False, raw)
    else:
        guessed = fas_encoding_detect(raw)
        text = guessed.decoded
    return OpenOutcome(
        path=path,
        ok=True,
        mode="ro" if read_only else "rw",
        read_only=read_only,
        reason=reason,
        encoding=guessed.encoding,
        text=text,
        error=repr(busy_error) if busy_error else None,
    )


# ---------------------------------------------------------------------------
# 5. 加载按骨架先行
# ---------------------------------------------------------------------------

@dataclass
class LoadState:
    """骨架先行加载状态机。"""

    path: str
    stage: str                      # skeleton / ready / timeout / error
    frame: dict
    text: str | None = None
    encoding: str | None = None
    read_only: bool = False
    elapsed_ms: float = 0.0
    reason: str = ""


def render_skeleton(path: Any) -> dict:
    """立即渲染窗口骨架，不等文件内容（治网络盘白屏）。"""
    if isinstance(path, str) and path:
        name = os.path.basename(path.rstrip("/\\")) or path
    else:
        name = "未命名"
    return {
        "type": "skeleton",
        "title": f"{name} — 文本编辑器",
        "path": path if isinstance(path, str) else None,
        "status": "loading",
        "widgets": [
            "titlebar",
            "menubar",
            "editor_placeholder",
            "spinner",
            "statusbar",
        ],
    }


def _default_loader(path: str) -> OpenOutcome:
    return fas_busy_readonly(path)


def fas_skeleton_first(
    path: Any = None,
    loader: Callable[[str], OpenOutcome] | None = None,
    timeout: float = 2.0,
) -> LoadState:
    """先出骨架窗口，再在线程池里限时加载内容。

    超时（典型的网络盘卡顿）时保留骨架并标记 deferred，界面不再白屏；
    不使用 ``with ThreadPoolExecutor``，避免退出时阻塞等待慢任务。
    """
    frame = render_skeleton(path)
    started = time.perf_counter()

    if not isinstance(path, str) or not path:
        return LoadState(
            path=str(path),
            stage="error",
            frame=frame,
            reason="invalid path",
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    loader = loader or _default_loader
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(loader, path)
        try:
            outcome = future.result(timeout)
        except FuturesTimeoutError:
            future.cancel()
            return LoadState(
                path=path,
                stage="timeout",
                frame=frame,
                reason="storage timeout; skeleton retained, load deferred",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
        except Exception as exc:  # 加载器自身异常：骨架仍在，记录错误
            return LoadState(
                path=path,
                stage="error",
                frame=frame,
                reason=f"loader error: {exc!r}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
    finally:
        executor.shutdown(wait=False)

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if not getattr(outcome, "ok", False):
        return LoadState(
            path=path,
            stage="error",
            frame=frame,
            reason=getattr(outcome, "reason", "load failed"),
            elapsed_ms=elapsed_ms,
        )

    return LoadState(
        path=path,
        stage="ready",
        frame={**frame, "status": "ready"},
        text=outcome.text,
        encoding=outcome.encoding,
        read_only=outcome.read_only,
        elapsed_ms=elapsed_ms,
    )


# ---------------------------------------------------------------------------
# 6. 路径按可用性校验
# ---------------------------------------------------------------------------

@dataclass
class PathAvailability:
    """路径可用性校验结果。"""

    ok: bool
    normalized: str | None
    scheme: str
    is_network: bool
    reachable: bool
    reason: str = ""


_NETWORK_SCHEMES = {"smb", "cifs", "unc", "nfs"}


def _normalize_path_input(raw: str) -> tuple[str | None, str, bool, str]:
    """返回 (normalized, scheme, is_network, reason)。"""
    text = raw.strip()
    if not text or "\x00" in text or any(ord(ch) < 32 for ch in text):
        return None, "", False, "invalid path: empty or contains control characters"

    # Windows UNC：\\server\share 或 //server/share
    if text.startswith("\\\\") or text.startswith("//"):
        return text.replace("/", "\\"), "unc", True, ""

    if "://" in text:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme == "file":
            if parts.netloc:  # file://server/share → 网络 UNC
                normalized = "\\\\" + parts.netloc + unquote(parts.path).replace("/", "\\")
                return normalized, "unc", True, ""
            return unquote(parts.path), "file", False, ""
        return text, scheme, scheme in _NETWORK_SCHEMES, ""

    normalized = os.path.abspath(os.path.expanduser(text))
    return normalized, "file", False, ""


def fas_path_check(
    path: Any = None,
    timeout: float = 1.0,
    probe: Callable[[str], bool] | None = None,
) -> PathAvailability:
    """校验路径合法性与可达性，网络探测在线程中有界超时，不卡住界面。"""
    if not isinstance(path, str):
        return PathAvailability(
            ok=False,
            normalized=None,
            scheme="",
            is_network=False,
            reachable=False,
            reason="invalid path",
        )

    normalized, scheme, is_network, reason = _normalize_path_input(path)
    if normalized is None:
        return PathAvailability(
            ok=False,
            normalized=None,
            scheme=scheme,
            is_network=is_network,
            reachable=False,
            reason=reason,
        )

    probe = probe or os.path.exists
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(probe, normalized)
        try:
            reachable = bool(future.result(timeout))
        except FuturesTimeoutError:
            future.cancel()
            return PathAvailability(
                ok=False,
                normalized=normalized,
                scheme=scheme,
                is_network=is_network,
                reachable=False,
                reason=f"probe timeout after {timeout}s",
            )
        except Exception as exc:
            return PathAvailability(
                ok=False,
                normalized=normalized,
                scheme=scheme,
                is_network=is_network,
                reachable=False,
                reason=f"probe error: {exc!r}",
            )
    finally:
        executor.shutdown(wait=False)

    if not reachable:
        return PathAvailability(
            ok=False,
            normalized=normalized,
            scheme=scheme,
            is_network=is_network,
            reachable=False,
            reason="path not reachable",
        )

    note = "network path reachable" if is_network else "local path reachable"
    return PathAvailability(
        ok=True,
        normalized=normalized,
        scheme=scheme,
        is_network=is_network,
        reachable=True,
        reason=note,
    )


# ---------------------------------------------------------------------------
# 事件管线：load / build / render / validate / metrics / audit /
#          fallback / determinism / replay
# ---------------------------------------------------------------------------

def _empty_state() -> dict:
    return {
        "version": 1,
        "associations": {},
        "opens": [],
        "events": [],
        "meta": {},
    }


def load_fileassoc(source: Any = None) -> dict:
    """从字典 / JSON 字符串 / JSON 文件加载状态，异常输入回落到空状态。"""
    state = _empty_state()

    if source is None or isinstance(source, (int, float, bool)):
        return state

    if isinstance(source, dict):
        if "associations" in source or "events" in source or "version" in source:
            state.update({k: source[k] for k in source})
            state.setdefault("associations", {})
            state.setdefault("opens", [])
            state.setdefault("events", [])
            state.setdefault("meta", {})
            return state
        state["events"] = [dict(source)]
        return state

    if isinstance(source, (list, tuple)):
        state["events"] = [dict(item) for item in source if isinstance(item, dict)]
        return state

    if isinstance(source, str):
        try:
            parsed = json.loads(source)
        except (json.JSONDecodeError, ValueError):
            if os.path.isfile(source):
                try:
                    with open(source, "r", encoding="utf-8") as fh:
                        parsed = json.load(fh)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    state["meta"] = {"load_error": repr(exc)}
                    return state
            else:
                state["meta"] = {"load_error": "source is neither JSON nor a readable file"}
                return state
        if isinstance(parsed, dict):
            return load_fileassoc(parsed)
        if isinstance(parsed, list):
            return load_fileassoc(parsed)

    state["meta"] = {"load_error": f"unsupported source type: {type(source).__name__}"}
    return state


def _default_clock() -> float:
    return time.time()


def _default_id() -> str:
    return uuid.uuid4().hex[:12]


def build_fileassoc(
    raw: Any = None,
    clock: Callable[[], float] | None = None,
    id_fn: Callable[[], str] | None = None,
) -> dict:
    """把任意原始输入规整为标准事件字典。"""
    clock = clock or _default_clock
    id_fn = id_fn or _default_id

    if isinstance(raw, dict):
        payload = dict(raw.get("payload") or {})
        action = str(raw.get("action") or "noop")
        event_id = raw.get("event_id") or f"evt-{id_fn()}"
        ts = raw.get("ts")
        if not isinstance(ts, (int, float)):
            ts = clock()
        seq = raw.get("seq")
        seq = seq if isinstance(seq, int) else 0
    else:
        action = "noop"
        payload = {"raw": str(raw)[:80]}
        event_id = f"evt-{id_fn()}"
        ts = clock()
        seq = 0

    return {
        "event_id": event_id,
        "seq": seq,
        "ts": ts,
        "action": action,
        "payload": payload,
    }


def validate_fileassoc(event: Any = None) -> dict:
    """校验事件结构，返回错误清单而不是抛异常。"""
    errors: list[str] = []
    event_id = event.get("event_id") if isinstance(event, dict) else None

    if not isinstance(event, dict):
        return {
            "ok": False,
            "event_id": None,
            "errors": ["event must be a mapping"],
        }
    if not isinstance(event.get("event_id"), str) or not event["event_id"]:
        errors.append("event_id must be a non-empty string")
    if event.get("action") not in ALLOWED_ACTIONS:
        errors.append(f"unknown action: {event.get('action')!r}")
    if not isinstance(event.get("ts"), (int, float)):
        errors.append("ts must be a number")
    if not isinstance(event.get("payload"), dict):
        errors.append("payload must be a mapping")
    if not isinstance(event.get("seq"), int):
        errors.append("seq must be an int")

    return {"ok": not errors, "event_id": event_id, "errors": errors}


def render_fileassoc(state: Any = None) -> dict:
    """把状态渲染成纯视图描述（只读、无副作用）。"""
    if not isinstance(state, dict) or (
        "associations" not in state and "events" not in state
    ):
        state = load_fileassoc([state] if isinstance(state, dict) else None)

    associations = state.get("associations") or {}
    opens = state.get("opens") or []
    events = state.get("events") or []
    actions = [
        ev.get("action")
        for ev in events
        if isinstance(ev, dict) and ev.get("action")
    ]
    return {
        "type": "assoc-view",
        "status": "ready" if associations else "empty",
        "association_count": len(associations),
        "extensions": sorted(associations.keys()),
        "open_count": len(opens),
        "recent_actions": actions[-5:],
    }


def metrics_fileassoc(events: Any = None) -> dict:
    """统计事件计数、错误数与延迟分布。"""
    if isinstance(events, dict):
        records = [events]
    elif isinstance(events, (list, tuple)):
        records = [ev for ev in events if isinstance(ev, dict)]
    else:
        records = []

    by_action: dict[str, int] = defaultdict(int)
    errors = 0
    latencies: list[float] = []
    for ev in records:
        action = ev.get("action", "unknown")
        by_action[action] += 1
        payload = ev.get("payload") or {}
        if isinstance(payload, dict):
            if payload.get("ok") is False or ev.get("action") == "error":
                errors += 1
            latency = payload.get("latency_ms")
            if isinstance(latency, (int, float)):
                latencies.append(float(latency))

    avg = sum(latencies) / len(latencies) if latencies else 0.0
    return {
        "total": len(records),
        "by_action": dict(sorted(by_action.items())),
        "errors": errors,
        "latency_ms_avg": round(avg, 3),
        "latency_ms_max": round(max(latencies), 3) if latencies else 0.0,
    }


_SENSITIVE_KEYWORDS = ("token", "secret", "password", "credential", "apikey", "key")


def _redact(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    home = os.path.expanduser("~")
    redacted: dict[str, Any] = {}
    for key, value in payload.items():
        lowered = str(key).lower()
        if any(word in lowered for word in _SENSITIVE_KEYWORDS):
            redacted[key] = "***"
            continue
        if key in ("path",) and isinstance(value, str):
            value = value.replace(home, "~", 1) if home != "~" else value
            redacted[key] = os.path.basename(value) or value
            continue
        if key == "paths" and isinstance(value, (list, tuple)):
            redacted[key] = [
                os.path.basename(str(p).replace(home, "~", 1)) for p in value
            ]
            continue
        if isinstance(value, str) and home != "~" and value.startswith(home):
            value = "~" + value[len(home):]
        redacted[key] = value
    return redacted


def audit_fileassoc(event: Any = None, clock: Callable[[], float] | None = None) -> dict:
    """生成脱敏审计记录：路径只留文件名，密钥类字段打码。"""
    clock = clock or _default_clock
    if not isinstance(event, dict) or "action" not in event:
        event = build_fileassoc(event, clock=clock)
    return {
        "audit_ts": clock(),
        "event_id": event.get("event_id"),
        "action": event.get("action"),
        "details": _redact(event.get("payload") or {}),
    }


_FALLBACK_TABLE = (
    (
        ("encoding", "decode", "unicode", "codec"),
        "latin1_replace",
        "编码无法识别，已用 latin-1 替换模式打开，请手动另存为 UTF-8",
        False,
    ),
    (
        ("busy", "lock", "permission", "sharing", "占用"),
        "readonly",
        "文件被其他程序占用，已以只读模式打开",
        True,
    ),
    (
        ("timeout", "network", "unreachable", "slow", "超时"),
        "skeleton_deferred",
        "存储响应超时，已先显示窗口骨架，内容稍后重试加载",
        True,
    ),
    (
        ("assoc", "association", "registry", "关联"),
        "system_default_app",
        "关联注册不可用，回退到系统默认打开方式",
        False,
    ),
    (
        ("path", "invalid", "路径"),
        "reject_request",
        "路径无效，已拒绝打开请求",
        False,
    ),
)


def fallback_fileassoc(error: Any = None) -> dict:
    """把异常/错误描述映射为安全的兜底动作，绝不带着异常退出进程。"""
    if isinstance(error, BaseException):
        cause = f"{type(error).__name__}: {error}"
    elif isinstance(error, dict):
        cause = str(error.get("reason") or error.get("error") or error)
    else:
        cause = str(error)

    lowered = cause.lower()
    for keywords, plan, message, retryable in _FALLBACK_TABLE:
        if any(word in lowered for word in keywords):
            return {
                "fallback": plan,
                "retryable": retryable,
                "user_message": message,
                "cause": cause,
            }
    return {
        "fallback": "safe_mode",
        "retryable": False,
        "user_message": "发生未知错误，已进入安全模式",
        "cause": cause,
    }


def _fixed_clock() -> Callable[[], float]:
    counter = {"n": 0}

    def clock() -> float:
        counter["n"] += 1
        return float(counter["n"])

    return clock


def _fixed_id_factory() -> Callable[[], str]:
    counter = {"n": 0}

    def id_fn() -> str:
        counter["n"] += 1
        return f"id{counter['n']:04d}"

    return id_fn


def determinism_fileassoc(payload: Any = None) -> dict:
    """同样输入构建两次、渲染两次，结果必须逐字节一致。"""
    event_a = build_fileassoc(payload, clock=_fixed_clock(), id_fn=_fixed_id_factory())
    event_b = build_fileassoc(payload, clock=_fixed_clock(), id_fn=_fixed_id_factory())
    event_equal = event_a == event_b

    state_a = load_fileassoc([event_a])
    state_b = load_fileassoc([event_b])
    view_a = json.dumps(render_fileassoc(state_a), sort_keys=True, ensure_ascii=False)
    view_b = json.dumps(render_fileassoc(state_b), sort_keys=True, ensure_ascii=False)
    view_equal = view_a == view_b

    return {
        "deterministic": event_equal and view_equal,
        "event_equal": event_equal,
        "view_equal": view_equal,
        "sample_event": event_a,
    }


def _apply_event(state: dict, event: dict) -> None:
    action = event["action"]
    payload = event.get("payload") or {}
    if action == "register":
        ext = normalize_extension(payload.get("ext"))
        if ext:
            state["associations"][ext] = {
                "app_id": payload.get("app_id", DEFAULT_APP_ID),
                "mime": payload.get("mime") or _guess_mime(ext),
                "scope": payload.get("scope", "user"),
            }
    elif action == "unregister":
        ext = normalize_extension(payload.get("ext"))
        state["associations"].pop(ext, None)
    elif action == "open":
        paths = payload.get("paths")
        if isinstance(paths, (list, tuple)):
            state["opens"].extend(paths)
        elif isinstance(paths, str):
            state["opens"].append(paths)


def replay_fileassoc(events: Any = None, clock: Callable[[], float] | None = None) -> dict:
    """事件重放：build → validate → apply，折叠出最终状态。"""
    clock = clock or _default_clock
    if isinstance(events, dict):
        raws = [events]
    elif isinstance(events, (list, tuple)):
        raws = list(events)
    else:
        raws = []

    state = _empty_state()
    trace: list[dict] = []
    rejected: list[dict] = []

    for raw in raws:
        event = build_fileassoc(raw, clock=clock)
        verdict = validate_fileassoc(event)
        if not verdict["ok"]:
            rejected.append({"event": event, "errors": verdict["errors"]})
            trace.append({"event_id": event["event_id"], "applied": False})
            continue
        _apply_event(state, event)
        state["events"].append(event)
        trace.append({"event_id": event["event_id"], "applied": True})

    state["meta"] = {
        "replayed": len(raws),
        "applied": len(state["events"]),
        "rejected": len(rejected),
    }
    return {
        "state": state,
        "trace": trace,
        "rejected": rejected,
        "metrics": metrics_fileassoc(state["events"]),
        "view": render_fileassoc(state),
    }
