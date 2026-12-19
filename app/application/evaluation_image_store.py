# app/application/evaluation_image_store.py
"""评估图片证据的短期加密副本存储（plan T2，spec 决策 3）。

受控副本仅服务于评估闭环：采集端仅对已选且授权样本建立副本（授权门在
EvaluationCaptureService 的抽样/策略检查之后），存储层自身不做二次授权、
不重编码（save/load 不携带授权参数，一次捕获一份受控副本）；副本密文
绑定 subject、位置、字节摘要、尺寸与创建时间，TTL 默认 24h，到期由
sweep 清理、load 判定过期。密文副本目录 0700、单文件 0600、文件名为
uuid4 hex；跨 sample 引用（subject 绑定不符）load 拒绝返回 None。

密钥来源（B 类启动期绑定）：``evaluation_image_copy_key`` 配置优先（非法
值 fail-fast，禁止静默降级）；空则生成 Fernet 密钥并持久化到
``{evaluation_ledger_path 所在目录}/evaluation_image.key``（0600），二次
装配复用同一密钥。密钥不落库、不进日志。

T5 受保护内容摘要的 HMAC 密钥与本密钥同源派生（``derive_constraint_
digest_key`` 单一权威公式），消费方禁止复制公式。

快照 images 块中受控引用格式与 marker 条目约定（无副本条目的 ref 哨兵、
占位摘要与 detail_code）由 app/application/evaluation_capture.py 定义。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from cryptography.fernet import Fernet, InvalidToken

# 副本 TTL（spec 决策 3：短期副本 24h 强制清理）
DEFAULT_IMAGE_COPY_TTL_SECONDS = 24 * 3600
# 默认密钥文件名（位于 {evaluation_ledger_path 所在目录} 下）
IMAGE_KEY_FILENAME = "evaluation_image.key"

# 副本 copy_id 格式：uuid4 hex（防路径逃逸；快照受控引用 eimage:{copy_id}
# 的词表更宽，但本存储只创建 hex 文件名，load/release 按最严格式校验）
_COPY_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
# 密文载荷：JSON 头 + 换行分隔符 + 原始字节
_HEADER_SEPARATOR = b"\n"
_PAYLOAD_VERSION = 1


def derive_constraint_digest_key(image_key: bytes) -> bytes:
    """受保护内容摘要（T5 HMAC）的密钥同源派生（单一权威公式）。

    与图片副本 Fernet 密钥同源：``hmac.new(key, b"constraint-digest",
    sha256)``。消费方（T5 约束解析/制品内容摘要）必须经本函数派生，
    禁止自行复制公式导致分叉。
    """
    if not isinstance(image_key, (bytes, bytearray)):
        raise TypeError("image_key 必须是 bytes")
    return hmac.new(bytes(image_key), b"constraint-digest", hashlib.sha256).digest()


def _read_key_file(key_path: Path) -> bytes:
    """读取并校验既有密钥文件；空文件/损坏内容 fail-fast（需人工处理，
    禁止静默重生成覆盖）。"""
    existing = key_path.read_bytes().strip()
    if not existing:
        raise ValueError(
            f"图片副本密钥文件为空（{key_path}），需人工处理"
        )
    try:
        Fernet(existing)
    except Exception as exc:
        raise ValueError(
            f"图片副本密钥文件损坏（{key_path}），需人工处理"
        ) from exc
    return existing


def resolve_image_copy_key(*, configured_key: str, key_path: Path) -> bytes:
    """解析图片副本 Fernet 密钥（B 类 ``evaluation_image_copy_key`` 单一来源）。

    - 配置非空：必须是合法 Fernet 密钥（非法值 fail-fast）；
    - 配置为空：读取 key_path（默认 {账本目录}/evaluation_image.key），
      不存在则生成并持久化（0600）；并发创建经 O_CREAT|O_EXCL 兜底后
      复读既有文件；既有文件损坏（非法密钥/语义损坏的空文件）fail-fast，
      需人工处理，禁止静默重生成覆盖。
    """
    if configured_key:
        try:
            Fernet(configured_key.encode("utf-8"))
        except Exception as exc:
            raise ValueError(
                "evaluation_image_copy_key 必须是合法的 Fernet 密钥"
                f"（装配期 fail-fast）: {type(exc).__name__}"
            ) from exc
        return configured_key.encode("utf-8")
    if key_path.exists():
        return _read_key_file(key_path)
    key = Fernet.generate_key()
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # 并发创建：复读既有文件（内容校验同上）
        return _read_key_file(key_path)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    os.chmod(key_path, 0o600)
    return key


def build_evaluation_image_store(
    *,
    configured_key: str,
    ledger_path: str | Path,
    snapshots_root: str | Path,
    ttl_seconds: int = DEFAULT_IMAGE_COPY_TTL_SECONDS,
    clock: Callable[[], datetime] | None = None,
    counters: Any = None,
) -> EvaluationImageStore:
    """组合根装配入口（T11 接线）：B 类密钥解析 + 副本目录装配。

    副本目录为 ``{evaluation_snapshots_root}/images/``（0700）；密钥文件
    为 ``{evaluation_ledger_path 所在目录}/evaluation_image.key``（0600）。
    """
    ledger_dir = Path(ledger_path).parent
    ledger_dir.mkdir(parents=True, exist_ok=True)
    key = resolve_image_copy_key(
        configured_key=configured_key,
        key_path=ledger_dir / IMAGE_KEY_FILENAME,
    )
    return EvaluationImageStore(
        images_root=Path(snapshots_root) / "images",
        fernet=Fernet(key),
        ttl_seconds=ttl_seconds,
        clock=clock,
        counters=counters,
    )


class EvaluationImageStore:
    """短期加密图片副本存储（Fernet + TTL + 受控引用）。

    TTL 时间戳存于密文载荷头内（不落明文元数据）：sweep/load 必须解密
    才能判定过期，因此 sweep 会解密每个副本文件（损坏即释放）。

    - ``save(subject_digest, ordinal, data) -> (copy_id, created)``：密文
      绑定 subject/位置/摘要/尺寸/创建时间；同一 (subject_digest, ordinal)
      重复保存（重试重捕获）返回 ``(既有 copy_id, False)``，不重复落盘、
      不要求二次授权（无授权参数、无授权回调）。
    - ``load(copy_id, subject_digest)``：subject 绑定不符、TTL 过期、
      尺寸/摘要校验失败与解密失败一律返回 None（绝不抛错泄漏路径）。
    - ``release(copy_id)``：幂等释放；``sweep(now)``：清理过期副本。
    """

    def __init__(
        self,
        *,
        images_root: Path,
        fernet: Fernet,
        ttl_seconds: int = DEFAULT_IMAGE_COPY_TTL_SECONDS,
        clock: Callable[[], datetime] | None = None,
        counters: Any = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须是正整数")
        if not isinstance(fernet, Fernet):
            raise ValueError("fernet 必须是 Fernet 实例")
        self._root = Path(images_root)
        self._root.mkdir(parents=True, exist_ok=True)
        # mkdir 的 mode 受 umask 影响，显式 chmod 兜底
        os.chmod(self._root, 0o700)
        self._fernet = fernet
        self._ttl_seconds = ttl_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # T9（spec-261216）：producer 计数（鸭子类型 EvaluationCaptureCounters；
        # None = 计数未接线）。销毁失败计数 image_release_failed（释放路径
        # 与 TTL sweep 共用，全部为部署级无标签低基数计数）
        self._counters = counters
        # (subject_digest, ordinal) -> copy_id 的进程内索引：重试重捕获
        # 幂等复用既有副本（无二次授权/不重复落盘）。save 在 finalize
        # 线程、release 在后台持久化线程并发执行，索引变更持锁（质量
        # 复审 #4）。进程重启后索引为空，重试会为新捕获建立新副本，
        # 旧副本由 TTL sweep 释放。
        self._index: dict[tuple[str, int], str] = {}
        self._index_lock = threading.Lock()

    # -- 写入 ----------------------------------------------------------------

    def save(self, subject_digest: str, ordinal: int, data: bytes) -> tuple[str, bool]:
        """建立受控加密副本，返回 ``(copy_id, created)``。

        ``created=False`` 表示同一 (subject_digest, ordinal) 已有存活副本
        （重试重捕获），本次复用既有 copy_id、未落盘新文件——调用方只能
        对 ``created=True`` 的句柄做失败释放，否则会删掉先前已接受快照
        仍然引用的副本（质量复审 #2）。索引检查、文件写入与登记持同一
        把锁，保证创建判定原子。
        """
        if not isinstance(subject_digest, str) or not subject_digest:
            raise ValueError("subject_digest 必须是非空字符串")
        if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
            raise ValueError("ordinal 必须是非负整数")
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError("data 必须是非空字节")
        data = bytes(data)
        created_at = self._clock().astimezone(timezone.utc).isoformat()
        header = {
            "version": _PAYLOAD_VERSION,
            "subject_digest": subject_digest,
            "ordinal": ordinal,
            "digest": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "created_at": created_at,
        }
        payload = (
            json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
            + _HEADER_SEPARATOR
            + data
        )
        token = self._fernet.encrypt(payload)
        index_key = (subject_digest, ordinal)
        with self._index_lock:
            existing = self._index.get(index_key)
            if existing is not None and (self._root / existing).exists():
                return existing, False
            copy_id = uuid.uuid4().hex
            path = self._root / copy_id
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(token)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            os.chmod(path, 0o600)
            self._index[index_key] = copy_id
            return copy_id, True

    # -- 读取 ----------------------------------------------------------------

    def load(self, copy_id: str, subject_digest: str) -> bytes | None:
        parsed = self._read_payload(copy_id)
        if parsed is None:
            return None
        header, data = parsed
        if header.get("subject_digest") != subject_digest:
            return None
        if self._is_expired(header.get("created_at")):
            return None
        if header.get("size") != len(data):
            return None
        if header.get("digest") != hashlib.sha256(data).hexdigest():
            return None
        return data

    # -- 释放 ----------------------------------------------------------------

    def _bump_release_failed(self) -> None:
        """销毁失败计数（image_release_failed）；计数器未接线或故障时
        静默（计数绝不放大销毁故障）。"""
        if self._counters is None:
            return
        try:
            self._counters.bump("image_release_failed")
        except Exception:
            pass

    def release(self, copy_id: str) -> None:
        """释放副本（幂等；非法 copy_id 静默返回）。

        文件系统销毁故障（unlink OSError）计数 image_release_failed 后
        向上传播——调用方（删除传播/TTL sweep）负责隔离与重试，绝不因
        单副本销毁失败中断整批回收。"""
        if not _COPY_ID_PATTERN.match(str(copy_id)):
            return
        with self._index_lock:
            try:
                (self._root / copy_id).unlink(missing_ok=True)
            except OSError:
                self._bump_release_failed()
                raise
            self._index = {
                key: value for key, value in self._index.items()
                if value != copy_id
            }

    def sweep(self, now: datetime | None = None) -> int:
        """清理过期副本，返回释放数量；解密失败视为损坏一并释放。

        T9（spec-261216 24h 强制清理）：单副本销毁失败计数
        image_release_failed 后跳过并继续——sweep 绝不因个别销毁故障
        中断，失败副本由下一轮重试收敛。枚举全部目录项（含异常占据项，
        如同名目录）；非法 copy_id 词表外的条目由 release 静默拒绝，
        绝不删除外来文件。"""
        try:
            names = list(self._root.iterdir())
        except OSError:
            return 0
        released = 0
        for path in names:
            copy_id = path.name
            if not _COPY_ID_PATTERN.match(copy_id):
                # 外来条目（非法词表命名）：release 会静默拒绝——这里
                # 直接跳过，绝不删除、绝不计入 released（24 项复审修正：
                # 只计实际删除）
                continue
            try:
                parsed = self._read_payload(copy_id)
                if parsed is None:
                    self.release(copy_id)
                    released += 1
                    continue
                header, _data = parsed
                if self._is_expired(header.get("created_at"), now=now):
                    self.release(copy_id)
                    released += 1
            except Exception:
                # 单副本销毁失败（release 内已计数 image_release_failed）：
                # 跳过并继续（下一轮重试），绝不中断 sweep
                continue
        return released

    # -- 失效原因投影（T9：judge 侧 image_expired 细分） ----------------------

    def status_reason(
        self, copy_id: str, subject_digest: str,
    ) -> str | None:
        """副本失效原因投影（可正常读取返回 None）。

        - ``"expired"``：副本存在且归属相符但 TTL 已到期——judge 侧
          据此落 skipped(evidence_missing, image_expired)；
        - ``"scope_mismatch"``：subject 绑定不符（跨会话引用）；
        - ``"missing"``：文件缺失/损坏/解密失败/内容校验不符（无法判定
          归属，消费方按既有 image_scope_mismatch 收敛）。

        只读投影，绝不修改副本状态；判定口径与 ``load`` 一致。"""
        parsed = self._read_payload(copy_id)
        if parsed is None:
            return "missing"
        header, data = parsed
        if header.get("subject_digest") != subject_digest:
            return "scope_mismatch"
        if self._is_expired(header.get("created_at")):
            return "expired"
        if header.get("size") != len(data) or header.get("digest") != (
            hashlib.sha256(data).hexdigest()
        ):
            return "missing"
        return None

    # -- 内部 ----------------------------------------------------------------

    def _read_payload(self, copy_id: str) -> tuple[Mapping[str, Any], bytes] | None:
        """解密并解析副本载荷；任何失败返回 None（不抛错）。"""
        if not _COPY_ID_PATTERN.match(str(copy_id)):
            return None
        try:
            token = (self._root / copy_id).read_bytes()
        except OSError:
            return None
        try:
            payload = self._fernet.decrypt(token)
        except (InvalidToken, ValueError):
            return None
        separator = payload.find(_HEADER_SEPARATOR)
        if separator <= 0:
            return None
        try:
            header = json.loads(payload[:separator].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(header, Mapping):
            return None
        return header, payload[separator + len(_HEADER_SEPARATOR):]

    def _is_expired(self, created_at: Any, *, now: datetime | None = None) -> bool:
        if not isinstance(created_at, str):
            return True
        try:
            created = datetime.fromisoformat(created_at)
        except ValueError:
            return True
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        current = now or self._clock()
        return (current - created).total_seconds() >= self._ttl_seconds
