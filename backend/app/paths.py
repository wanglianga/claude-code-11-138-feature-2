"""应用管理目录内的路径安全与可移植碰撞口径。

碰撞身份：NFC 归一化 + casefold（应用内部口径，不依赖底层文件系统是否
大小写敏感）。另拒绝一系列在 Windows / POSIX 间不可移植或危险的写法。
"""
from __future__ import annotations

import unicodedata
from pathlib import Path, PurePosixPath

# Windows 保留设备名（不区分大小写，含带扩展名的形式如 NUL.txt）
_WIN_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class UnsafePathError(ValueError):
    """归档成员路径未通过应用可移植路径校验。"""


def portable_key(rel_posix: str) -> str:
    """本应用的碰撞键：NFC 归一化后做 casefold。"""
    return unicodedata.normalize("NFC", rel_posix).casefold()


def validate_rel_path(raw_name: str) -> str:
    """校验 ZIP 成员名/用户改名后的相对路径，返回规范化的 POSIX 相对路径。

    拒绝：绝对路径、反斜杠、父级/空/`.`/`..` 分量、控制字符、
    Windows 保留设备名、末尾点或空格的分量。
    抛 UnsafePathError。
    """
    if not raw_name or not raw_name.strip():
        raise UnsafePathError("路径为空")
    if "\x00" in raw_name:
        raise UnsafePathError("路径含 NUL 字符")
    if "\\" in raw_name:
        raise UnsafePathError("路径含反斜杠，仅允许 POSIX 正斜杠")
    if raw_name.startswith("/"):
        raise UnsafePathError("拒绝绝对路径")
    # 驱动器号（如 C:）也按不可移植处理
    if len(raw_name) >= 2 and raw_name[1] == ":" and raw_name[0].isalpha():
        raise UnsafePathError("拒绝带驱动器号的路径")
    # 控制字符（含制表/换行之外的全部 C0；DEL 一并拒绝）
    for ch in raw_name:
        if unicodedata.category(ch) == "Cc" or ord(ch) == 0x7F:
            raise UnsafePathError(f"路径含控制字符 U+{ord(ch):04X}")

    parts = raw_name.split("/")
    clean: list[str] = []
    for part in parts:
        if part in ("", ".", ".."):
            raise UnsafePathError("拒绝空路径分量、'.' 或 '..'")
        if part != part.strip():
            raise UnsafePathError("路径分量含首尾空格")
        if part.endswith("."):
            raise UnsafePathError("路径分量以点结尾")
        # 保留设备名：NUL 本身或 NUL.txt 均拒绝
        stem = part.split(".", 1)[0].casefold()
        if stem in _WIN_RESERVED:
            raise UnsafePathError(f"拒绝 Windows 保留设备名: {part}")
        clean.append(part)

    normalized = "/".join(clean)
    # 再用 PurePosixPath 确认它是相对、无根的
    p = PurePosixPath(normalized)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise UnsafePathError("路径规范化后仍非法")
    return normalized


def is_relative_to(child: Path, parent: Path) -> bool:
    """兼容写法的 Path.is_relative_to。"""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def resolve_managed(root: Path, rel_posix: str) -> Path:
    """把已校验的相对 POSIX 路径拼到受管根目录，并再次确认未逃逸。"""
    root = root.resolve()
    target = (root / rel_posix).resolve()
    if not is_relative_to(target, root):
        raise UnsafePathError("解析结果逃逸出受管目录")
    return target
