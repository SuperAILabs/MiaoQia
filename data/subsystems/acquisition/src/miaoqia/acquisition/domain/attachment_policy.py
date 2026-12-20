"""Pure-domain attachment admission, URL normalization, and common-template policy."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

COMMON_TEMPLATE_NOTICE_THRESHOLD = 5

BLOCKED_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz",
    ".dwg", ".dxf", ".exe", ".msi", ".dmg", ".iso", ".apk", ".bat", ".sh", ".dll", ".cab",
})

BLOCKED_ATTACHMENT_MEDIA_TYPES: frozenset[str] = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-bzip2",
    "application/x-xz",
    "application/acad",
    "application/x-acad",
    "image/vnd.dwg",
    "image/vnd.dxf",
    "application/x-dosexec",
    "application/x-msdownload",
    "application/x-msi",
})

BLOCKED_MANUAL_TITLE_RE = re.compile(
    r"(?:操作手册|使用手册|用户手册|投标指南|操作指南|供应商手册|CA办理|CA证书|驱动下载|注册指南|平台介绍|公平竞争审查表|响应文件格式)"
)

EPHEMERAL_QUERY_PARAMS: frozenset[str] = frozenset({
    "expires", "expire", "signature", "sig",
    "ossaccesskeyid", "accesskeyid", "awsaccesskeyid",
    "x-amz-algorithm", "x-amz-credential", "x-amz-date", "x-amz-expires",
    "x-amz-signedheaders", "x-amz-signature", "x-amz-security-token", "security-token",
    "q-sign-algorithm", "q-ak", "q-sign-time", "q-key-time",
    "q-header-list", "q-url-param-list", "q-signature",
    "token", "timestamp", "ts", "sign", "nonce", "_t", "t", "auth_key", "e",
})


def normalize_attachment_url(url: str) -> tuple[str, bool]:
    """Strip ephemeral signed-URL query parameters and return (canonical_url, has_non_ephemeral_query)."""
    parts = urlsplit(url)
    kept: list[tuple[str, str]] = []
    if parts.query:
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in EPHEMERAL_QUERY_PARAMS:
                continue
            kept.append((key, value))
        kept.sort()
    canonical = urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path,
        urlencode(kept),
        "",
    ))
    return canonical, bool(kept)


def _suffix_of(candidate: str | None) -> str:
    if not candidate:
        return ""
    cleaned = unquote(candidate).strip()
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).suffix.lower()


def attachment_skip_reason(
    *,
    name: str | None = None,
    url: str | None = None,
    artifact_key: str | None = None,
    media_type: str | None = None,
) -> str | None:
    """Return a non-None skip reason when an attachment violates framework admission policy."""
    if media_type:
        norm_mt = media_type.split(";", 1)[0].strip().lower()
        if norm_mt in BLOCKED_ATTACHMENT_MEDIA_TYPES:
            return "blocked_media_type"

    text_candidates: list[str] = []
    path_candidates: list[str | None] = [name, artifact_key]
    if name:
        text_candidates.append(unquote(name))
    if artifact_key:
        text_candidates.append(unquote(artifact_key))
    if url:
        parts = urlsplit(url)
        decoded_path = unquote(parts.path or "")
        path_candidates.append(decoded_path)
        if decoded_path:
            text_candidates.append(decoded_path)
        if parts.query:
            for k, v in parse_qsl(parts.query, keep_blank_values=False):
                if k.lower() in ("filename", "file_name", "name", "file"):
                    decoded_v = unquote(v)
                    path_candidates.append(decoded_v)
                    text_candidates.append(decoded_v)

    for item in path_candidates:
        if _suffix_of(item) in BLOCKED_ATTACHMENT_EXTENSIONS:
            return "blocked_extension"

    for txt in text_candidates:
        if BLOCKED_MANUAL_TITLE_RE.search(txt):
            return "blocked_manual_template"

    return None
