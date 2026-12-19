"""app/application/evaluation_image_store 单元测试（plan T2 S1）。

覆盖：
- 密文落盘：文件头非原始 PNG/JPEG magic，原图字节不出现在密文文件中
- load(copy_id, subject_digest) 解密等值；跨 sample 引用拒绝（副本绑定
  subject）；TTL 过期 load 返回 None
- release 幂等；sweep 只清理过期副本，存活副本保留
- 目录 0700 / 副本文件 0600 / 密钥文件 0600
- 密钥来源：B 类配置优先（非法 fail-fast）；空则生成并持久化 key 文件，
  二次解析复用同一密钥
- HMAC 约束摘要密钥同源派生（T5 单一权威公式）
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.application.evaluation_image_store import (
    DEFAULT_IMAGE_COPY_TTL_SECONDS,
    IMAGE_KEY_FILENAME,
    EvaluationImageStore,
    derive_constraint_digest_key,
    resolve_image_copy_key,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff\xe0"
SUBJECT = hashlib.sha256(b"sess-1:abcd").hexdigest()


def make_store(
    tmp_path: Path,
    *,
    fernet: Fernet | None = None,
    ttl_seconds: int = DEFAULT_IMAGE_COPY_TTL_SECONDS,
    clock=None,
) -> EvaluationImageStore:
    return EvaluationImageStore(
        images_root=tmp_path / "images",
        fernet=fernet or Fernet(Fernet.generate_key()),
        ttl_seconds=ttl_seconds,
        clock=clock,
    )


class TestSaveLoad:
    def test_save_writes_ciphertext_not_raw_image(self, tmp_path):
        store = make_store(tmp_path)
        data = PNG_MAGIC + b"0" * 64
        copy_id, _created = store.save(SUBJECT, 1, data)
        files = list((tmp_path / "images").iterdir())
        assert files, "副本文件未落盘"
        assert files[0].name == copy_id
        raw = (tmp_path / "images" / copy_id).read_bytes()
        assert not raw.startswith(PNG_MAGIC)
        assert not raw.startswith(JPEG_MAGIC)
        assert data not in raw, "原图明文不得出现在密文文件中"

    def test_load_roundtrip_decrypts_equal_bytes(self, tmp_path):
        store = make_store(tmp_path)
        data = JPEG_MAGIC + b"\xdb" * 128
        copy_id, _created = store.save(SUBJECT, 0, data)
        assert store.load(copy_id, SUBJECT) == data

    def test_load_rejects_cross_sample_reference(self, tmp_path):
        """副本绑定 subject：跨 sample 引用（subject 绑定不符）拒绝。"""
        store = make_store(tmp_path)
        copy_id, _created = store.save(SUBJECT, 0, b"image-bytes")
        other_subject = hashlib.sha256(b"sess-2:other").hexdigest()
        assert store.load(copy_id, other_subject) is None

    def test_load_unknown_or_malformed_copy_id_returns_none(self, tmp_path):
        store = make_store(tmp_path)
        assert store.load("f" * 32, SUBJECT) is None
        # 非法 copy_id（路径逃逸/空串）直接拒绝，不触碰文件系统
        assert store.load("../escape", SUBJECT) is None
        assert store.load("", SUBJECT) is None

    def test_load_tampered_payload_returns_none(self, tmp_path):
        store = make_store(tmp_path)
        copy_id, _created = store.save(SUBJECT, 0, b"image-bytes")
        path = tmp_path / "images" / copy_id
        raw = path.read_bytes()
        # 翻转密文中部一个字节（Fernet 对密文追加尾部字节不敏感，
        # 截内篡改必须触发认证失败）
        mid = len(raw) // 2
        path.write_bytes(raw[:mid] + bytes([raw[mid] ^ 0xFF]) + raw[mid + 1:])
        assert store.load(copy_id, SUBJECT) is None


class TestTtl:
    def test_load_after_ttl_returns_none(self, tmp_path):
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        clock_state = {"t": now}
        store = make_store(
            tmp_path, ttl_seconds=3600, clock=lambda: clock_state["t"],
        )
        copy_id, _created = store.save(SUBJECT, 0, b"image-bytes")
        assert store.load(copy_id, SUBJECT) == b"image-bytes"
        clock_state["t"] = now + timedelta(seconds=3601)
        assert store.load(copy_id, SUBJECT) is None

    def test_sweep_releases_only_expired(self, tmp_path):
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        clock_state = {"t": now}
        store = make_store(
            tmp_path, ttl_seconds=DEFAULT_IMAGE_COPY_TTL_SECONDS,
            clock=lambda: clock_state["t"],
        )
        expired, _created = store.save(SUBJECT, 0, b"old-bytes")
        clock_state["t"] = now + timedelta(
            seconds=DEFAULT_IMAGE_COPY_TTL_SECONDS + 1
        )
        live, _created = store.save(SUBJECT, 1, b"new-bytes")
        assert store.sweep() == 1
        assert store.load(expired, SUBJECT) is None
        assert store.load(live, SUBJECT) == b"new-bytes"
        # 重复 sweep 幂等
        assert store.sweep() == 0


class TestRelease:
    def test_release_idempotent(self, tmp_path):
        store = make_store(tmp_path)
        copy_id, _created = store.save(SUBJECT, 0, b"image-bytes")
        store.release(copy_id)
        assert store.load(copy_id, SUBJECT) is None
        store.release(copy_id)  # 幂等：再次释放不抛错
        assert not list((tmp_path / "images").iterdir())


class TestPermissions:
    def test_copy_directory_is_0700(self, tmp_path):
        make_store(tmp_path)
        mode = (tmp_path / "images").stat().st_mode & 0o777
        assert mode == 0o700

    def test_copy_file_is_0600(self, tmp_path):
        store = make_store(tmp_path)
        copy_id, _created = store.save(SUBJECT, 0, b"image-bytes")
        mode = (tmp_path / "images" / copy_id).stat().st_mode & 0o777
        assert mode == 0o600


class TestSaveCreationReporting:
    def test_repeat_save_reports_reuse_not_creation(self, tmp_path):
        """重试重捕获：created=True 仅首次；复用既有 copy_id（质量复审
        #2 的失败释放只允许针对新建句柄）。"""
        store = make_store(tmp_path)
        first, created = store.save(SUBJECT, 0, b"image-bytes")
        assert created is True
        second, created_again = store.save(SUBJECT, 0, b"image-bytes")
        assert created_again is False
        assert second == first
        assert len(list((tmp_path / "images").iterdir())) == 1


class TestKeyResolution:
    def test_configured_key_wins_and_no_file_created(self, tmp_path):
        configured = Fernet.generate_key()
        key_path = tmp_path / IMAGE_KEY_FILENAME
        resolved = resolve_image_copy_key(
            configured_key=configured.decode("ascii"), key_path=key_path,
        )
        assert resolved == configured
        assert not key_path.exists()

    def test_invalid_configured_key_fails_fast(self, tmp_path):
        with pytest.raises(ValueError):
            resolve_image_copy_key(
                configured_key="not-a-valid-fernet-key", key_path=tmp_path / "k",
            )

    def test_empty_config_generates_and_persists_0600(self, tmp_path):
        key_dir = tmp_path / "locals"
        key_dir.mkdir()
        key_path = key_dir / IMAGE_KEY_FILENAME
        first = resolve_image_copy_key(configured_key="", key_path=key_path)
        assert first
        assert key_path.exists()
        assert key_path.stat().st_mode & 0o777 == 0o600
        Fernet(first)  # 必须是合法 Fernet 密钥
        # 二次解析复用同一密钥（不重新生成）
        second = resolve_image_copy_key(configured_key="", key_path=key_path)
        assert second == first


class TestConstraintDigestKeyDerivation:
    def test_derivation_matches_single_authority_formula(self):
        key = Fernet.generate_key()
        derived = derive_constraint_digest_key(key)
        assert derived == hmac.new(key, b"constraint-digest", hashlib.sha256).digest()
        # 同源派生：确定性且与原密钥不同
        assert derived == derive_constraint_digest_key(key)
        assert derived != key

    def test_derivation_rejects_non_bytes_key(self):
        with pytest.raises((TypeError, ValueError)):
            derive_constraint_digest_key("not-bytes")  # type: ignore[arg-type]
