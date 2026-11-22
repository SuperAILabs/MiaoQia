"""Tests for migrate_local_objects_to_s3.py and infra-compose.yaml."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

from miaoqia.kernel.objectstore import FilesystemObjectStore, ObjectConflict

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("migrate_local_objects_to_s3", HERE / "migrate_local_objects_to_s3.py")
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def _write_obj(root: Path, rel_key: str, data: bytes) -> str:
    path = root / rel_key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _seed_valid_source(root: Path) -> dict[str, bytes]:
    raw_bytes = b"<html><body>official award notice</body></html>"
    proj_bytes = b'{"blocks":[{"index":0,"kind":"paragraph","text":"projected"}]}'
    disc_bytes = b"<html><body>list page 1</body></html>"
    norm_bytes = b'{"snapshot_ref":"snp_01HAAAAAAAAAAAAAAAAAAAAAAA","blocks":[]}'

    raw_hex = hashlib.sha256(raw_bytes).hexdigest()
    proj_hex = hashlib.sha256(proj_bytes).hexdigest()
    disc_hex = hashlib.sha256(disc_bytes).hexdigest()

    objects = {
        f"raw/{raw_hex}": raw_bytes,
        f"projection/{proj_hex}": proj_bytes,
        f"discovery/official-ccgp/2026-11-22/{disc_hex}": disc_bytes,
        "normalized/doc.html-dev/0.1.0/snp_01HAAAAAAAAAAAAAAAAAAAAAAA.json": norm_bytes,
    }
    for key, data in objects.items():
        _write_obj(root, key, data)
    # Staging .tmp-* file must be cleanly ignored
    (root / "raw" / ".tmp-partial-upload").write_bytes(b"incomplete")
    return objects


def test_dry_run_verifies_digests_without_touching_target(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    objects = _seed_valid_source(src)

    receipt = MOD.migrate_local_objects(src, None, dry_run=True)
    assert receipt["status"] == "ok"
    assert receipt["dry_run"] is True
    assert receipt["migrated"] == 0
    assert receipt["already_present"] == 0
    assert receipt["verified"] == len(objects)
    assert receipt["skipped_temp"] == 1
    assert receipt["total_bytes"] == sum(len(v) for v in objects.values())
    assert receipt["sha256_manifest_digest"].startswith("sha256:")
    assert list(dst.iterdir()) == []


def test_migrate_readback_and_idempotent_rerun(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    objects = _seed_valid_source(src)
    store = FilesystemObjectStore(dst)

    first = MOD.migrate_local_objects(src, store, verify_readback=True)
    assert first["migrated"] == len(objects)
    assert first["already_present"] == 0
    assert first["verified"] == len(objects)
    assert first["skipped_temp"] == 1
    for key, data in objects.items():
        assert store.get(key) == data

    # Re-running against same target is strictly idempotent
    second = MOD.migrate_local_objects(src, store, verify_readback=True)
    assert second["migrated"] == 0
    assert second["already_present"] == len(objects)
    assert second["verified"] == len(objects)
    assert second["sha256_manifest_digest"] == first["sha256_manifest_digest"]


def test_conflict_when_target_holds_different_bytes(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    key = "normalized/doc.html-dev/0.1.0/snp_01HAAAAAAAAAAAAAAAAAAAAAAA.json"
    _write_obj(src, key, b'{"version":1}')

    store = FilesystemObjectStore(dst)
    store.put(key, b'{"version":2}')

    with pytest.raises(ObjectConflict):
        MOD.migrate_local_objects(src, store)

    # CLI must exit non-zero on conflict
    rc = MOD.main(["--source-dir", str(src), "--target-uri", str(dst)])
    assert rc == 1


def test_readback_mismatch_fails_closed(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    payload = b"authentic bytes"
    key = f"raw/{hashlib.sha256(payload).hexdigest()}"
    _write_obj(src, key, payload)

    class CorruptingStore:
        def __init__(self):
            self.saved = {}

        def put(self, k: str, data: bytes) -> None:
            self.saved[k] = data + b"!"  # corrupt stored bytes

        def get(self, k: str, *, max_bytes=None, deadline=None) -> bytes:
            if k not in self.saved:
                raise FileNotFoundError(k)
            return self.saved[k]

        def delete_discovery(self, k: str) -> None:
            self.saved.pop(k, None)

    with pytest.raises(MOD.MigrationError) as exc_info:
        MOD.migrate_local_objects(src, CorruptingStore(), verify_readback=True)
    assert exc_info.value.reason == "readback_mismatch"


def test_rejects_corrupted_digests_invalid_keys_and_symlinks(tmp_path):
    # 1. Corrupted raw/<sha256>
    src_bad_raw = tmp_path / "bad_raw"
    _write_obj(src_bad_raw, "raw/" + "a" * 64, b"does not hash to aaaa")
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_bad_raw, dry_run=True)
    assert exc.value.reason == "digest_mismatch"

    # 2. Corrupted projection/<sha256>
    src_bad_proj = tmp_path / "bad_proj"
    _write_obj(src_bad_proj, "projection/" + "b" * 64, b"wrong projection bytes")
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_bad_proj, dry_run=True)
    assert exc.value.reason == "digest_mismatch"

    # 3. Unknown prefix / invalid key
    src_bad_key = tmp_path / "bad_key"
    _write_obj(src_bad_key, "untrusted/secret.txt", b"nope")
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_bad_key, dry_run=True)
    assert exc.value.reason == "invalid_object_key"

    # 4. Symlink file rejected
    src_symlink = tmp_path / "symlink_file"
    (src_symlink / "raw").mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    link_name = hashlib.sha256(b"secret").hexdigest()
    (src_symlink / "raw" / link_name).symlink_to(outside)
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_symlink, dry_run=True)
    assert exc.value.reason == "symlink_rejected"

    # 5. Symlink directory rejected
    src_symlink_dir = tmp_path / "symlink_dir"
    src_symlink_dir.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (src_symlink_dir / "raw").symlink_to(outside_dir)
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_symlink_dir, dry_run=True)
    assert exc.value.reason == "symlink_rejected"

    # 6. Symlink --source-dir itself rejected
    real_dir = tmp_path / "real_src"
    real_dir.mkdir()
    link_src = tmp_path / "link_src"
    link_src.symlink_to(real_dir)
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(link_src, dry_run=True)
    assert exc.value.reason == "symlink_rejected"

    # 7. Non-hex raw/<name> rejected
    src_nonhex = tmp_path / "raw_nonhex"
    _write_obj(src_nonhex, "raw/not-hex", b"payload")
    with pytest.raises(MOD.MigrationError) as exc:
        MOD.migrate_local_objects(src_nonhex, dry_run=True)
    assert exc.value.reason == "digest_mismatch"

    # 8. Invalid --target-uri (http:// or malformed s3://) exits non-zero
    valid_src = tmp_path / "valid_src"
    valid_src.mkdir()
    _seed_valid_source(valid_src)
    assert MOD.main(["--source-dir", str(valid_src), "--target-uri", "http://127.0.0.1:8333/bucket"]) == 1
    assert MOD.main(["--source-dir", str(valid_src), "--target-uri", "s3://BAD_BUCKET"]) == 1


def test_cli_writes_receipt_file(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    receipt_file = tmp_path / "receipt.json"
    src.mkdir()
    objects = _seed_valid_source(src)

    rc = MOD.main([
        "--source-dir", str(src),
        "--target-uri", str(dst),
        "--receipt-out", str(receipt_file),
    ])
    assert rc == 0
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["status"] == "ok"
    assert receipt["migrated"] == len(objects)
    assert receipt["verified"] == len(objects)


def test_infra_compose_security_and_structure():
    raw = (HERE / "infra-compose.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    services = doc["services"]
    assert set(services) == {"seaweedfs", "kafka", "pgbouncer", "opensearch"}

    # Every published host port must bind exclusively to 127.0.0.1
    for name, svc in services.items():
        ports = svc.get("ports") or []
        assert ports, f"{name} must publish its loopback port"
        for port in ports:
            assert isinstance(port, str) and port.startswith("127.0.0.1:"), (
                f"{name} port {port!r} must bind strictly to 127.0.0.1"
            )
            assert "0.0.0.0" not in port

    # Ensure zero hardcoded default passwords/secrets in environment blocks
    secret_key_re = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY)", re.IGNORECASE)
    for name, svc in services.items():
        env = svc.get("environment") or {}
        assert isinstance(env, dict)
        for key, val in env.items():
            if secret_key_re.search(str(key)):
                val_str = str(val)
                assert val_str.startswith("${") and ":?" in val_str and ":-" not in val_str, (
                    f"{name}.{key} must use required ${{VAR:?...}} env var without default: {val_str!r}"
                )

    # Confirm PgBouncer transaction pool settings and OpenSearch bounded 512m heap
    assert services["pgbouncer"]["environment"]["POOL_MODE"] == "transaction"
    assert str(services["pgbouncer"]["environment"]["MAX_CLIENT_CONN"]) == "120"
    assert str(services["pgbouncer"]["environment"]["DEFAULT_POOL_SIZE"]) == "15"
    assert services["pgbouncer"]["environment"]["IGNORE_STARTUP_PARAMETERS"] == "extra_float_digits"
    assert "-Xms512m" in services["opensearch"]["environment"]["OPENSEARCH_JAVA_OPTS"]
    assert "-Xmx512m" in services["opensearch"]["environment"]["OPENSEARCH_JAVA_OPTS"]
    assert services["opensearch"]["environment"]["plugins.security.disabled"] == "false"
    os_hc = " ".join(services["opensearch"]["healthcheck"]["test"])
    assert "401" in os_hc and "200" in os_hc and "curl -f" not in os_hc
