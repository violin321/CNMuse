"""Produce a source-only CNMuse ZIP; never package a working installation."""

from __future__ import annotations

import datetime as dt
import os
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROOT_FILES = {
    ".env.example", ".gitignore", ".dockerignore", "Dockerfile",
    "docker-compose.yml", "README.md", "requirements.txt",
    "requirements-dev.txt", "run.py", "package.json", "pnpm-lock.yaml",
    "tailwind.config.cjs", "cnmuse_mcp.py", "requirements-mcp.txt", ".mcp.env.example",
}
# Include this project's maintained skill only, not locally installed third-party skills.
MCP_SKILL_FILES = {
    ".agents/skills/cnmuse/SKILL.md",
    ".agents/skills/cnmuse/agents/openai.yaml",
}
ALLOWED_SUFFIXES = {".py", ".html", ".js", ".cjs", ".css", ".svg", ".woff2", ".md", ".sh"}
FORBIDDEN_PARTS = {"__pycache__", "data", "backups", "node_modules", ".venv", ".git"}
PRIVATE_PATTERNS = (
    re.compile(rb"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(rb"\b192\.168\.\d{1,3}\.\d{1,3}\b"),
    re.compile(rb"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    re.compile(rb"\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(rb"\b(?:[A-Za-z0-9-]+\.)+qzz\.io\b", re.I),
)
KEY_PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    re.compile(rb"\b(?:sk-[A-Za-z0-9_-]{20,}|\d{8,10}:[A-Za-z0-9_-]{35,})\b"),
)


def source_files() -> list[Path]:
    files = [ROOT / name for name in sorted(ROOT_FILES)]
    files.extend(ROOT / name for name in sorted(MCP_SKILL_FILES))
    files.extend([ROOT / "docs/mcp.md", ROOT / "docs/mcp-codex.example.toml",
                  ROOT / "tests/fixtures/cnmuse_mcp_evaluation.xml"])
    for directory in ("app", "scripts", "tests"):
        files.extend(
            p for p in (ROOT / directory).rglob("*")
            if p.is_file() and p.suffix in ALLOWED_SUFFIXES and p.name != "byte_muse.py"
        )
    for path in files:
        rel = path.relative_to(ROOT)
        if not path.exists() or path.is_symlink() or FORBIDDEN_PARTS.intersection(rel.parts):
            raise RuntimeError(f"文件缺失或不可安全打包：{rel}")
    return sorted(files)


def private_values() -> list[bytes]:
    """Compare against the *local* .env, without printing its contents."""
    env_path = ROOT / ".env"
    if not env_path.exists():
        return []
    values = []
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        if any(word in key.upper() for word in ("PASSWORD", "TOKEN", "SECRET", "KEY")):
            value = value.strip().strip("\"'")
            if len(value) >= 12 and value != "replace-with-a-long-random-password":
                values.append(value.encode("utf-8"))
    return values


def check_file(path: Path, secrets: list[bytes]) -> bytes:
    rel = path.relative_to(ROOT)
    body = path.read_bytes()
    if any(secret in body for secret in secrets) or any(pattern.search(body) for pattern in PRIVATE_PATTERNS):
        raise RuntimeError(f"发现本机凭据或私人地址，请先核对：{rel}")
    if any(pattern.search(body) for pattern in KEY_PATTERNS):
        raise RuntimeError(f"疑似硬编码密钥，请先核对：{rel}")
    if rel.name in {".env.example", ".mcp.env.example"}:
        for line in body.decode("utf-8").splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, value = line.split("=", 1)
            if any(word in key.upper() for word in ("PASSWORD", "TOKEN", "SECRET", "KEY")):
                if value.strip() not in ("", "replace-with-a-long-random-password"):
                    raise RuntimeError(".env.example 含有非示例凭据，请先核对")
    return body


def main() -> None:
    secrets = private_values()
    entries = [(p.relative_to(ROOT), check_file(p, secrets)) for p in source_files()]
    out_dir = ROOT / "dist"
    out_dir.mkdir(exist_ok=True)
    target = out_dir / f"CNMuse-source-{dt.date.today().isoformat()}.zip"
    # Write temporary file first, then replace; failures never leave a partial deliverable.
    temp = target.with_suffix(".zip.tmp")
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for rel, body in entries:
                info = zipfile.ZipInfo(f"CNMuse/{rel.as_posix()}")
                info.date_time = (2020, 1, 1, 0, 0, 0)
                info.external_attr = (0o644 << 16)
                archive.writestr(info, body, compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(temp) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("ZIP 校验失败")
            names = archive.namelist()
            if any(name.startswith(("CNMuse/data/", "CNMuse/.git/")) or name == "CNMuse/.env" for name in names):
                raise RuntimeError("ZIP 包含禁止分享的文件")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    print(f"已生成：{target}（{len(entries)} 个文件）")


if __name__ == "__main__":
    main()
