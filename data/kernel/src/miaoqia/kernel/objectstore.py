"""对象存储端口，供 acquisition 与 evidence 共用文件系统或 S3 兼容存储。

对象一经写入不可变：同一键再次写入相同内容是幂等的，写入不同内容被拒绝（不覆盖已发布的原件或规范化文档）。
文件系统实现用于回放贯通与单机部署（键即相对路径）；生产使用受测 S3 公共子集的实现（技术栈第66行），接口相同。
"""
from __future__ import annotations

import os
import re
import tempfile
import time
from base64 import b64encode
from collections.abc import Sequence
from contextlib import closing
from hashlib import md5, sha256
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

# Keys follow data-architecture 3.2: raw/<sha256>, projection/<sha256>, normalized/<pipeline>/<version>/<snapshot>.json,
# enrichment/<kind>/<name>/<version>/<sha256>.json. A segment never starts with "." (no "."/".." and no clash with the
# ".tmp-" files of the filesystem store).
SEGMENT = r"[A-Za-z0-9_@-][A-Za-z0-9_.@-]{0,199}"
KEY = re.compile(rf"(raw|normalized|enrichment|discovery)(/{SEGMENT}){{1,5}}|projection/[a-f0-9]{{64}}")
_CONTENT_ADDRESSED_SHA256_KEY = re.compile(
    rf"^(?:raw|projection)/(?P<sha>[0-9a-f]{{64}})$|^discovery/{SEGMENT}/sha256/(?P<dsha>[0-9a-f]{{64}})$"
)
_MD5_ETAG_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_KEY = 512


def segment(value: str) -> str:
    """Return value when it is a valid single key segment (used to build versioned keys)."""
    if not re.fullmatch(SEGMENT, value):
        raise ValueError(f"非法对象键片段：{value!r}")
    return value


def versioned(identifier: str) -> str:
    """Turn a versioned identifier ``<name>@<version>`` into the key path ``<name>/<version>``."""
    name, sep, version = identifier.partition("@")
    if not sep:
        raise ValueError(f"缺少版本的标识：{identifier!r}")
    return f"{segment(name)}/{segment(version)}"


class ObjectConflict(RuntimeError):
    """同一对象键已存在不同内容。"""


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...

    def get(self, key: str, *, max_bytes: int | None = None, deadline: float | None = None) -> bytes: ...

    def delete_discovery(self, key: str, *, purge_versions: bool = False) -> None: ...


class _ReadOnlyStore:
    def __init__(self, store: ObjectStore):
        self._store = store

    def get(self, key: str, *, max_bytes: int | None = None, deadline: float | None = None) -> bytes:
        return self._store.get(key, max_bytes=max_bytes, deadline=deadline)

    def put(self, key: str, data: bytes) -> None:
        raise PermissionError("object store is read only")

    def delete_discovery(self, key: str, *, purge_versions: bool = False) -> None:
        raise PermissionError("object store is read only")


def parse_s3_location(location: str) -> tuple[str, str]:
    uri = urlsplit(location)
    if (uri.scheme != "s3" or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", uri.netloc)
            or uri.query or uri.fragment):
        raise ValueError("invalid S3 object store URI")
    prefix = uri.path.removeprefix("/").removesuffix("/")
    if len(prefix) > MAX_KEY:
        raise ValueError("S3 prefix too long")
    if prefix:
        for part in prefix.split("/"):
            segment(part)
    return uri.netloc, prefix


def s3_client(*, profile: str | None = None, read_timeout: float = 2.0, max_attempts: int = 1):
    import boto3
    from botocore.config import Config

    config = Config(connect_timeout=2, read_timeout=read_timeout, retries={"total_max_attempts": max_attempts},
                    request_checksum_calculation="when_required")
    if profile is None:
        return boto3.client("s3", config=config)

    from botocore.session import Session

    if not profile.strip():
        raise ValueError("expected named S3 profile")
    session = Session(profile=profile)
    settings = session.get_scoped_config()
    # Pin connection and signing identity together. In particular, do not fall back
    # to primary credentials, endpoint or region from the process environment.
    endpoint = settings.get("endpoint_url")
    region = settings.get("region")
    address = urlsplit(endpoint or "")
    if (address.scheme not in {"http", "https"} or not address.hostname or address.username is not None
            or address.query or address.fragment or not region):
        raise ValueError("S3 profile requires an explicit endpoint and region")
    if not settings.get("aws_access_key_id") or not settings.get("aws_secret_access_key"):
        raise ValueError("S3 profile requires explicit credentials")
    session.set_credentials(settings["aws_access_key_id"], settings["aws_secret_access_key"],
                            settings.get("aws_session_token"))
    return session.create_client("s3", endpoint_url=endpoint, region_name=region, config=config)


def open_object_store(
    location: str | Path,
    *,
    read_only: bool = False,
    s3_profile: str | None = None,
    read_timeout: float = 2.0,
    max_attempts: int = 1,
) -> ObjectStore:
    store: ObjectStore
    if isinstance(location, str) and "://" in location:
        bucket, prefix = parse_s3_location(location)
        store = S3ObjectStore(
            bucket,
            prefix,
            client=s3_client(profile=s3_profile, read_timeout=read_timeout, max_attempts=max_attempts),
        )
    else:
        if s3_profile is not None:
            raise ValueError("S3 profile requires an S3 location")
        store = FilesystemObjectStore(location, create=not read_only)
    return _ReadOnlyStore(store) if read_only else store


def _validate_key(key: str) -> None:
    if len(key) > MAX_KEY or not KEY.fullmatch(key):
        raise ValueError(f"非法对象键：{key!r}")


def _read_budget(max_bytes: int | None, deadline: float | None) -> None:
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("invalid object size cap")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("object read deadline expired")


def _read_bytes(stream, size: int, *, max_bytes: int | None, deadline: float | None) -> bytes:
    _read_budget(max_bytes, deadline)
    if max_bytes is not None and size > max_bytes:
        raise ValueError("object exceeds bounded read")
    data = bytearray()
    while True:
        _read_budget(max_bytes, deadline)
        chunk = stream.read(min(64 * 1024, max_bytes - len(data) + 1) if max_bytes is not None else 64 * 1024)
        _read_budget(max_bytes, deadline)
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("object exceeds bounded read")


class FilesystemObjectStore:
    def __init__(self, root: str | Path, *, create: bool = True):
        self.root = Path(root).resolve()
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        elif not self.root.is_dir():
            raise FileNotFoundError("object store root does not exist")

    def _path(self, key: str) -> Path:
        _validate_key(key)
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"非法对象键：{key!r}")
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, path)          # 不覆盖：键已存在时失败
            except FileExistsError:
                if path.read_bytes() != data:
                    raise ObjectConflict(key) from None
        finally:
            os.unlink(tmp)

    def get(self, key: str, *, max_bytes: int | None = None, deadline: float | None = None) -> bytes:
        path = self._path(key)
        _read_budget(max_bytes, deadline)
        with path.open("rb") as stream:
            return _read_bytes(stream, os.fstat(stream.fileno()).st_size, max_bytes=max_bytes, deadline=deadline)

    def delete_discovery(self, key: str, *, purge_versions: bool = False) -> None:
        if not key.startswith("discovery/"):
            raise ValueError("only discovery captures may expire")
        self._path(key).unlink(missing_ok=True)


class S3ObjectStore:
    def __init__(self, bucket: str, prefix: str = "", *, client=None):
        self._client = s3_client() if client is None else client
        self._bucket = bucket
        self._prefix = prefix

    def _key(self, key: str) -> str:
        _validate_key(key)
        return f"{self._prefix}/{key}" if self._prefix else key

    def put(self, key: str, data: bytes) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        object_key = self._key(key)
        checksum = b64encode(md5(data, usedforsecurity=False).digest()).decode("ascii")
        for attempt in range(2):
            try:
                self._client.put_object(Bucket=self._bucket, Key=object_key, Body=data,
                                        IfNoneMatch="*", ContentMD5=checksum)
                return
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 409 and attempt == 0:
                    continue
                if status != 412:
                    raise OSError("S3 object write failed") from exc
            except BotoCoreError as exc:
                raise OSError("S3 object write failed") from exc
            matched = _CONTENT_ADDRESSED_SHA256_KEY.fullmatch(key)
            if matched is not None:
                expected_sha = matched.group("sha") or matched.group("dsha")
                if sha256(data).hexdigest() != expected_sha:
                    raise ObjectConflict(key)
                try:
                    head = self._client.head_object(Bucket=self._bucket, Key=object_key)
                except (BotoCoreError, ClientError) as exc:
                    raise OSError("S3 object head failed") from exc
                if int(head.get("ContentLength", -1)) != len(data):
                    raise ObjectConflict(key)
                etag = str(head.get("ETag") or "").strip().strip('"').lower()
                if _MD5_ETAG_RE.fullmatch(etag) and etag != md5(data, usedforsecurity=False).hexdigest():
                    raise ObjectConflict(key)
                return
            try:
                if self.get(key, max_bytes=len(data)) == data:
                    return
            except ValueError:
                pass
            raise ObjectConflict(key)

    def get(self, key: str, *, max_bytes: int | None = None, deadline: float | None = None) -> bytes:
        from botocore.exceptions import BotoCoreError, ClientError

        object_key = self._key(key)
        _read_budget(max_bytes, deadline)
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=object_key)
            with closing(response["Body"]) as stream:
                return _read_bytes(stream, response["ContentLength"], max_bytes=max_bytes, deadline=deadline)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                raise FileNotFoundError(key) from exc
            raise OSError("S3 object read failed") from exc
        except BotoCoreError as exc:
            raise OSError("S3 object read failed") from exc

    def _purge_object_versions(self, object_key: str) -> int:
        from botocore.exceptions import BotoCoreError, ClientError

        removed = 0
        key_marker: str | None = None
        version_marker: str | None = None
        while True:
            params = {"Bucket": self._bucket, "Prefix": object_key}
            if key_marker is not None:
                params["KeyMarker"] = key_marker
            if version_marker is not None:
                params["VersionIdMarker"] = version_marker
            try:
                page = self._client.list_object_versions(**params)
            except (BotoCoreError, ClientError) as exc:
                raise OSError("S3 list_object_versions failed") from exc
            for bucket_list in (page.get("Versions") or (), page.get("DeleteMarkers") or ()):
                for entry in bucket_list:
                    if entry.get("Key") != object_key:
                        continue
                    vid = entry.get("VersionId")
                    if not vid:
                        continue
                    try:
                        self._client.delete_object(Bucket=self._bucket, Key=object_key, VersionId=vid)
                        removed += 1
                    except (BotoCoreError, ClientError) as exc:
                        raise OSError("S3 discovery version purge failed") from exc
            if not page.get("IsTruncated"):
                break
            next_km = page.get("NextKeyMarker")
            next_vm = page.get("NextVersionIdMarker")
            if not next_km and not next_vm:
                break
            key_marker, version_marker = next_km, next_vm
        return removed

    def delete_discovery(self, key: str, *, purge_versions: bool = False) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        if not key.startswith("discovery/"):
            raise ValueError("only discovery captures may expire")
        object_key = self._key(key)
        try:
            resp = self._client.delete_object(Bucket=self._bucket, Key=object_key)
        except (BotoCoreError, ClientError) as exc:
            raise OSError("S3 discovery capture expiry failed") from exc
        if purge_versions or (isinstance(resp, dict) and (resp.get("VersionId") or resp.get("DeleteMarker"))):
            self._purge_object_versions(object_key)

    def delete_discovery_batch(self, keys: Sequence[str], *, purge_versions: bool = False) -> dict[str, int]:
        from botocore.exceptions import BotoCoreError, ClientError

        target_object_keys: set[str] = set()
        for key in keys:
            if not key.startswith("discovery/"):
                raise ValueError("only discovery captures may expire")
            target_object_keys.add(self._key(key))
        if not target_object_keys:
            return {"objects_requested": 0, "entries_deleted": 0, "versions_purged": 0}

        entries_deleted = 0
        versions_purged = 0

        def _delete_objects_chunk(chunk: list[dict[str, str]], *, quiet: bool) -> list[dict]:
            nonlocal entries_deleted
            deleted_out: list[dict] = []
            try:
                resp = self._client.delete_objects(
                    Bucket=self._bucket,
                    Delete={"Objects": chunk, "Quiet": quiet},
                )
            except (BotoCoreError, ClientError):
                for obj in chunk:
                    kw = {"Bucket": self._bucket, "Key": obj["Key"]}
                    if "VersionId" in obj:
                        kw["VersionId"] = obj["VersionId"]
                    try:
                        r = self._client.delete_object(**kw)
                        entries_deleted += 1
                        if isinstance(r, dict) and (r.get("DeleteMarker") or r.get("VersionId")):
                            deleted_out.append({"Key": obj["Key"], **r})
                    except (BotoCoreError, ClientError) as exc:
                        raise OSError("S3 discovery batch delete fallback failed") from exc
                return deleted_out
            if not quiet:
                deleted_items = list(resp.get("Deleted") or ())
                entries_deleted += len(deleted_items)
                deleted_out.extend(deleted_items)
            else:
                errors = list(resp.get("Errors") or ())
                entries_deleted += max(0, len(chunk) - len(errors))
            for err in resp.get("Errors") or ():
                obj_key = err.get("Key")
                if not obj_key:
                    continue
                kw = {"Bucket": self._bucket, "Key": obj_key}
                if err.get("VersionId"):
                    kw["VersionId"] = err["VersionId"]
                try:
                    r = self._client.delete_object(**kw)
                    entries_deleted += 1
                    if isinstance(r, dict) and (r.get("DeleteMarker") or r.get("VersionId")):
                        deleted_out.append({"Key": obj_key, **r})
                except (BotoCoreError, ClientError) as exc:
                    raise OSError("S3 discovery batch delete error retry failed") from exc
            return deleted_out

        if purge_versions:
            prefix = f"{self._prefix}/discovery/" if self._prefix else "discovery/"
            seen_keys: set[str] = set()
            to_delete: list[dict[str, str]] = []
            key_marker: str | None = None
            version_marker: str | None = None
            while True:
                params = {"Bucket": self._bucket, "Prefix": prefix}
                if key_marker is not None:
                    params["KeyMarker"] = key_marker
                if version_marker is not None:
                    params["VersionIdMarker"] = version_marker
                try:
                    page = self._client.list_object_versions(**params)
                except (BotoCoreError, ClientError) as exc:
                    raise OSError("S3 list_object_versions failed") from exc
                for bucket_list in (page.get("Versions") or (), page.get("DeleteMarkers") or ()):
                    for entry in bucket_list:
                        ekey = entry.get("Key")
                        if ekey not in target_object_keys:
                            continue
                        seen_keys.add(ekey)
                        obj = {"Key": ekey}
                        if entry.get("VersionId"):
                            obj["VersionId"] = entry["VersionId"]
                            versions_purged += 1
                        to_delete.append(obj)
                while len(to_delete) >= 500:
                    chunk = to_delete[:500]
                    del to_delete[:500]
                    _delete_objects_chunk(chunk, quiet=True)
                if not page.get("IsTruncated"):
                    break
                next_km = page.get("NextKeyMarker")
                next_vm = page.get("NextVersionIdMarker")
                if not next_km and not next_vm:
                    break
                key_marker, version_marker = next_km, next_vm
            for missing_key in sorted(target_object_keys - seen_keys):
                to_delete.append({"Key": missing_key})
            for idx in range(0, len(to_delete), 500):
                _delete_objects_chunk(to_delete[idx : idx + 500], quiet=True)
        else:
            all_objs = [{"Key": k} for k in sorted(target_object_keys)]
            purge_needed: set[str] = set()
            for idx in range(0, len(all_objs), 500):
                deleted_items = _delete_objects_chunk(all_objs[idx : idx + 500], quiet=False)
                for item in deleted_items:
                    if item.get("DeleteMarker") or item.get("VersionId"):
                        purge_needed.add(item["Key"])
            for obj_key in sorted(purge_needed):
                versions_purged += self._purge_object_versions(obj_key)
        return {
            "objects_requested": len(target_object_keys),
            "entries_deleted": entries_deleted,
            "versions_purged": versions_purged,
        }
