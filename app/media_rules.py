"""Pure deterministic media, download-link, path, and naming rules.

Extracted from ``app.cd2_client.CD2Client`` so read-only projections, schema
backfills, and domain services can validate links, normalize candidate paths,
and compute stable magnet/ED2K identities without importing the gRPC client or
the database layer.
"""
from __future__ import annotations

import base64
import re
from typing import Optional
from urllib.parse import parse_qsl, unquote, urlsplit

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".ts", ".avi", ".wmv", ".mov", ".flv", ".m4v"})


def validate_staging_template(staging: str, final: str, require_code: bool = True) -> None:
    """Reject watcher overlap, path traversal, ambiguous folders and cross-mount moves."""
    staging = (staging or "").strip()
    if not staging:
        return
    final = (final or "").strip()
    if not final.startswith("/") or not staging.startswith("/"):
        raise ValueError("目标路径与暂存路径必须是 CD2 绝对路径")
    if require_code and "{code}" not in staging:
        raise ValueError("暂存路径须包含 {code}，避免不同影片共用目录")
    for path in (staging, final):
        if any(part in (".", "..") for part in path.split("/")) or "\\" in path or "\n" in path:
            raise ValueError("路径不能包含相对目录、反斜杠或换行")
        remaining = re.sub(r"\{(?:actor|code|title)\}", "", path)
        if "{" in remaining or "}" in remaining:
            raise ValueError("路径仅支持 {actor}、{code}、{title} 变量")
    if staging.split("/")[1] != final.split("/")[1]:
        raise ValueError("暂存区与目标目录必须位于同一个 CD2 网盘挂载")
    fixed = final.split("{", 1)[0]
    watch_root = fixed.rstrip("/") if "{" not in final or fixed.endswith("/") else fixed.rsplit("/", 1)[0]
    watch_root = watch_root.rstrip("/")
    if not watch_root or watch_root == "/" or watch_root == "/" + final.split("/")[1]:
        raise ValueError("目标路径必须有明确的媒体库目录，以保证暂存区不在监控范围内")
    stage_fixed = staging.split("{", 1)[0]
    stage_prefix = stage_fixed.rstrip("/") if stage_fixed.endswith("/") else stage_fixed.rsplit("/", 1)[0]
    if (
        stage_prefix == watch_root
        or stage_prefix.startswith(watch_root + "/")
        or watch_root.startswith(stage_prefix + "/")
    ):
        raise ValueError("暂存区必须位于 MDC-NG 监控目录之外")


def normalize_magnet_for_cd2(magnet: str) -> tuple[str, bool]:
    """Normalize valid BTIH magnets for CD2 without mutating stored source data."""
    original = str(magnet or "").strip()
    if not original.lower().startswith("magnet:"):
        return original, False

    try:
        query = urlsplit(original).query
        xt_value = next(
            (
                value
                for key, value in parse_qsl(query, keep_blank_values=True)
                if key.lower() == "xt" and value.lower().startswith("urn:btih:")
            ),
            "",
        )
    except (TypeError, ValueError):
        return original, False

    info_hash = xt_value.rsplit(":", 1)[-1].strip()
    normalized_hash = ""
    if re.fullmatch(r"[0-9A-Fa-f]{40}", info_hash):
        normalized_hash = info_hash.upper()
    elif re.fullmatch(r"[A-Z2-7a-z]{32}", info_hash):
        try:
            decoded = base64.b32decode(info_hash.upper(), casefold=True)
        except (ValueError, TypeError):
            return original, False
        if len(decoded) != 20:
            return original, False
        normalized_hash = decoded.hex().upper()
    else:
        return original, False

    normalized = f"magnet:?xt=urn:btih:{normalized_hash}"
    return normalized, normalized != original


def normalize_download_link(link: str) -> str:
    """Validate one supported download link and return its submission form.

    ED2K file names may contain spaces and Unicode. The file identity is
    its MD4 hash plus byte size; a name or an optional source hint is not
    part of that identity. Keep hints in the submitted link, while checking
    the complete input so an appended second link cannot reach CD2.
    """
    if not isinstance(link, str):
        raise ValueError("请填写有效的 Magnet 或 ED2K 文件链接")
    value = link.strip()
    limit = 16384 if value.lower().startswith("magnet:") else 4096
    if (
        not value
        or len(value) > limit
        or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in link)
    ):
        raise ValueError("请填写单条有效且长度符合上限的 Magnet 或 ED2K 文件链接")
    decoded = unquote(value)
    if (
        any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in decoded)
        or len(re.findall(r"(?:ed2k://|magnet:)", decoded, flags=re.IGNORECASE)) != 1
    ):
        raise ValueError("链接不能包含控制字符或多条下载地址")

    if value.lower().startswith("magnet:"):
        normalized, _ = normalize_magnet_for_cd2(value)
        parts = urlsplit(value)
        unsafe_space = any(char.isspace() for char in value[: value.find("?")])
        for field in parts.query.split("&"):
            key, separator, parameter = field.partition("=")
            if any(char.isspace() for char in field):
                unsafe_space |= (
                    key.casefold() != "dn"
                    or not separator
                    or any(char.isspace() and char != " " for char in parameter)
                    or any(char.isspace() for char in key)
                )
        if (
            unsafe_space
            or parts.fragment
            or not re.fullmatch(r"magnet:\?xt=urn:btih:[0-9A-F]{40}", normalized)
        ):
            raise ValueError("请填写带有效 BTIH 哈希的 Magnet 链接")
        return normalized

    fields = value.split("|")
    if (
        len(fields) < 6
        or fields[0].lower() != "ed2k://"
        or fields[1].lower() != "file"
        or not unquote(fields[2]).strip()
        or not re.fullmatch(r"[0-9]+", fields[3])
        or not re.fullmatch(r"[0-9a-fA-F]{32}", fields[4])
    ):
        raise ValueError("请填写有效的 ED2K 文件链接（文件名、正整数大小及 32 位哈希）")
    size = fields[3].lstrip("0")
    if not size:
        raise ValueError("ED2K 文件大小必须大于 0")

    tail = fields[5:]
    try:
        ending = tail.index("/")
    except ValueError as exc:
        raise ValueError("ED2K 文件链接缺少结束标记 |/") from exc
    options, sources = tail[:ending], tail[ending + 1 :]
    if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*=.+", option) for option in options):
        raise ValueError("ED2K 文件链接的可选字段不完整")
    if sources and (
        len(sources) != 2
        or sources[1] != "/"
        or not re.fullmatch(r"sources(?:@[0-9]{8})?,[^|]+", sources[0], flags=re.IGNORECASE)
    ):
        raise ValueError("ED2K 文件链接的来源字段或结束标记无效")
    return "|".join(["ed2k://", "file", fields[2], size, fields[4].upper(), *tail])


def magnet_identity(magnet: str) -> str:
    """Return a stable resource identity for cross-number protection."""
    value = str(magnet or "").strip()
    if value.lower().startswith("ed2k:"):
        try:
            fields = normalize_download_link(magnet).split("|")
        except ValueError:
            return ""
        return f"ed2k:{fields[4].lower()}:{fields[3]}"
    normalized, _changed = normalize_magnet_for_cd2(magnet)
    return normalized.lower() if normalized.lower().startswith("magnet:") else ""


def logical_video_candidates(files):
    """Collapse strong-hash duplicate copies while preserving distinct videos."""
    groups = {}
    for item in files:
        path, _name, size, hashes = item
        key = ("hash", size, hashes) if hashes else ("path", path)
        groups.setdefault(key, []).append(item)

    logical = []
    duplicate_count = 0
    for grouped in groups.values():
        grouped.sort(
            key=lambda item: (
                bool(re.search(r"\(\d+\)(?=\.[^.]+$)", item[1])),
                item[0].count("/"),
                len(item[1]),
                item[1],
            )
        )
        logical.append(grouped[0])
        duplicate_count += len(grouped) - 1
    logical.sort(key=lambda item: (item[0].count("/"), item[1].lower(), item[0]))
    return logical, duplicate_count


def normalize_candidate_path(value: str) -> str:
    """Normalize one user-selected path without allowing path traversal."""
    candidate = str(value or "").strip().strip("/")
    if (
        not candidate
        or "\\" in candidate
        or "\x00" in candidate
        or any(part in {"", ".", ".."} for part in candidate.split("/"))
    ):
        raise ValueError("主视频候选路径无效，请重新加载候选列表")
    return candidate


def candidate_relative_path(root: str, full_path: str) -> str:
    prefix = root.rstrip("/") + "/"
    if not str(full_path).startswith(prefix):
        raise ValueError("主视频候选不在当前暂存目录内")
    return str(full_path)[len(prefix) :]


def mdc_safe_stem(code: str) -> Optional[str]:
    """Code-only watcher filename proven for ordinary multi-letter numbers.

    Do not pad or guess short source IDs such as TX1/M70: MDC-NG can
    reject them or resolve a different work. Those require manual review.
    """
    match = re.fullmatch(r"([a-z]{2,12})-?(\d{2,8})(?:-(\d{1,3}))?", str(code or ""), re.I)
    if not match:
        return None
    prefix, digits, part = match.groups()
    return f"{prefix.upper()}-{digits}" + (f"-{part}" if part else "")


def format_mdc_main_filename(
    code: str,
    title: str,
    extension: str,
    *,
    code_only: bool = False,
    parser_code: Optional[str] = None,
) -> Optional[str]:
    if code_only:
        stem = mdc_safe_stem(code)
        return stem + extension.lower() if stem else None
    clean_code = re.sub(r'[\/:*?"<>|]', "_", (parser_code if parser_code is not None else code) or "").strip()
    clean_title = re.sub(r'[\/:*?"<>|]', "_", title or "").strip()
    if not clean_code or not clean_title:
        return None
    return f"[{clean_code}] {clean_title}{extension.lower()}"


def part_letter(index: int) -> str:
    """Return spreadsheet-style letters so templates also work past part Z."""
    letters = ""
    value = int(index)
    while value > 0:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters or "A"


def format_part_suffix(template: str, index: int) -> str:
    value = str(template or "-cd{part}").strip()
    if not value or any(char in value for char in ("/", "\\", "\n", "\r", "\x00")):
        raise ValueError("MDC-NG 分集后缀模板无效")
    tokens = set(re.findall(r"\{([^{}]+)\}", value))
    if not tokens or not tokens.issubset({"part", "part_letter"}):
        raise ValueError("MDC-NG 分集后缀仅支持 {part}、{part_letter}")
    rendered = value.replace("{part}", str(index)).replace("{part_letter}", part_letter(index))
    if "{" in rendered or "}" in rendered:
        raise ValueError("MDC-NG 分集后缀包含无效占位符")
    return rendered
