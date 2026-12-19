"""评估采集：图片证据绑定与短期加密副本（plan T2 S1）。

覆盖：
- extract_image_parts：data URL 解码、外链拒绝采集、交错文本位置、
  编码长度上限（解码前先限编码长度）
- freeze_request_media：预处理前冻结原图数/位置/逐项摘要；verify_boundary
  在模型实际提交边界按序核验（调序/边界丢图 -> boundary_mismatched）
- capture_agent_run request_media：
  - 2 图请求 -> 快照 images 块保序、含重复图（独立 ordinal/受控引用），
    副本可按 subject 绑定解密回原字节；
  - 纯文本轮显式 count=0（空列表）；request_media 未传入时不新增键
    （向后兼容）；
  - 外链/丢图保留原数记 image_missing；边界调序记 image_digest_mismatch；
  - 单图/数量/合计超限保留拒绝标记（image_limit_exceeded），不留副本、
    不降级；
- 无二次授权：同一 (subject, ordinal) 重复捕获返回既有副本，不重复落盘、
  不要求任何授权回调；
- CaptureEnvelope 携带受控句柄；采集保存失败与持久化失败清理部分副本。
"""
from __future__ import annotations

import base64
import asyncio
import hashlib
import time
from pathlib import Path

from cryptography.fernet import Fernet

from app.application.evaluation_capture import (
    IMAGE_MAX_BYTES_PER_IMAGE,
    IMAGE_MAX_BYTES_TOTAL,
    IMAGE_MAX_PER_TURN,
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
    RequestMediaHandover,
    freeze_request_media,
)
from app.application.evaluation_image_store import EvaluationImageStore
from app.utils.content_utils import extract_image_parts

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def png_bytes(size: int = 64) -> bytes:
    """合法 PNG 头部 + 填充（采集端不解码像素，Judge 侧才校验）。"""
    return PNG_MAGIC + b"0" * max(0, size - len(PNG_MAGIC))


def data_url_for(data: bytes, media_type: str = "image/png") -> str:
    return f"data:{media_type};base64," + base64.b64encode(data).decode("ascii")


def image_part(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def make_service(tmp_path: Path, *, rate: float = 1.0, image_store=None,
                 evidence_store=None, queue_maxsize: int = 100
                 ) -> tuple[EvaluationCaptureService, EvaluationImageStore]:
    store = image_store or EvaluationImageStore(
        images_root=tmp_path / "images",
        fernet=Fernet(Fernet.generate_key()),
    )
    service = EvaluationCaptureService(
        policy=EvaluationSamplingPolicy(rate=rate),
        queue_maxsize=queue_maxsize,
        image_store=store,
        evidence_store=evidence_store,
    )
    return service, store


def capture(service: EvaluationCaptureService, *,
            request_media: RequestMediaHandover | None = None,
            subject_id: str = "sess-1:abcd", **overrides) -> None:
    kwargs = dict(
        subject_id=subject_id,
        session_id="sess-1",
        run_id="run-1",
        query="describe the chart",
        final_answer="it shows a rise",
        model="test-model",
        finish_reason="stop",
    )
    kwargs.update(overrides)
    if request_media is not None:
        kwargs["request_media"] = request_media
    service.capture_agent_run(**kwargs)


def binding_for(subject_id: str = "sess-1:abcd") -> str:
    return hashlib.sha256(subject_id.encode("utf-8")).hexdigest()


def handover_for(content: list[dict]) -> RequestMediaHandover:
    return freeze_request_media([
        {"role": "user", "content": content},
    ])


def copy_files(tmp_path: Path) -> list[str]:
    images_dir = tmp_path / "images"
    if not images_dir.exists():
        return []
    return sorted(p.name for p in images_dir.iterdir() if p.is_file())


async def wait_until(condition, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


# ---------------------------------------------------------------------------
# extract_image_parts
# ---------------------------------------------------------------------------


class TestExtractImageParts:
    def test_decodes_data_url_images_with_content_ordinal(self):
        data = png_bytes(32)
        content = [
            text_part("look at this"),
            image_part(data_url_for(data)),
            text_part("and this"),
        ]
        parts = extract_image_parts(content)
        assert parts == ((1, "image/png", data),)

    def test_external_link_rejected_for_collection(self):
        content = [
            image_part("https://example.com/a.png"),
            image_part(data_url_for(png_bytes(16))),
        ]
        parts = extract_image_parts(content)
        # 外链图拒绝采集（保留位置），内嵌 data 图解码
        assert parts == ((0, None, None), (1, "image/png", png_bytes(16)))

    def test_invalid_or_undecodable_parts_rejected(self):
        bad_base64 = "data:image/png;base64,%%%not-base64%%%"
        bad_mime = "data:text/plain;base64,aGVsbG8="
        parts = extract_image_parts([
            image_part(bad_base64),
            image_part(bad_mime),
            image_part({"type": "image_url"}),  # 非法结构
        ])
        assert parts == ((0, None, None), (1, None, None), (2, None, None))

    def test_encoded_length_limited_before_decode(self):
        # 超编码上限的 data URL 拒绝采集（不解码），保留位置
        huge = "data:image/png;base64," + "A" * (21 * 1024 * 1024)
        parts = extract_image_parts([image_part(huge)])
        assert parts == ((0, None, None),)

    def test_non_list_content_returns_empty(self):
        assert extract_image_parts("plain text") == ()
        assert extract_image_parts(None) == ()

    def test_non_bitmap_mime_rejected_by_allowlist(self):
        """质量复审 #8：非位图模态（如 image/svg+xml）拒绝采集
        （与入站校验同一 ALLOWED_IMAGE_MIME 白名单）。"""
        svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode()
        parts = extract_image_parts([image_part(svg)])
        assert parts == ((0, None, None),)


# ---------------------------------------------------------------------------
# freeze_request_media / verify_boundary
# ---------------------------------------------------------------------------


class TestFreezeRequestMedia:
    def test_freezes_count_positions_and_digests(self):
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = handover_for([
            text_part("intro"),
            image_part(data_url_for(d1)),
            image_part(data_url_for(d2)),
            text_part("outro"),
        ])
        assert handover.total_images == 2
        assert [p[0] for p in handover.parts] == [1, 2]  # 交错文本位置保留
        assert [p[1] for p in handover.parts] == ["image/png", "image/png"]
        assert [p[2] for p in handover.parts] == [d1, d2]
        assert handover.digests == (
            hashlib.sha256(d1).hexdigest(),
            hashlib.sha256(d2).hexdigest(),
        )

    def test_freeze_rejects_external_link_bytes(self):
        handover = handover_for([image_part("https://example.com/a.png")])
        assert handover.total_images == 1
        assert handover.parts[0] == (0, None, None)
        assert handover.digests == (None,)

    def test_text_only_run_freezes_zero_images(self):
        handover = handover_for([text_part("just text")])
        assert handover.total_images == 0
        assert handover.parts == ()

    def test_verify_boundary_accepts_in_order_submission(self):
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = handover_for([
            text_part("intro"),
            image_part(data_url_for(d1)),
            image_part(data_url_for(d2)),
        ])
        handover.verify_boundary([
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [
                {"type": "text", "text": "injected context"},
                image_part(data_url_for(d1)),
                image_part(data_url_for(d2)),
            ]},
        ])
        assert handover.boundary_submitted is True
        assert handover.boundary_mismatched == frozenset()

    def test_verify_boundary_detects_reordering(self):
        """调序：提交边界图片摘要序列与冻结序列不符 -> mismatch。"""
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = handover_for([
            image_part(data_url_for(d1)),
            image_part(data_url_for(d2)),
        ])
        handover.verify_boundary([
            {"role": "user", "content": [
                image_part(data_url_for(d2)),
                image_part(data_url_for(d1)),
            ]},
        ])
        assert handover.boundary_submitted is True
        assert handover.boundary_mismatched == frozenset({0, 1})

    def test_verify_boundary_detects_dropped_image(self):
        d1 = png_bytes(16)
        handover = handover_for([
            image_part(data_url_for(d1)),
            image_part(data_url_for(png_bytes(24))),
        ])
        handover.verify_boundary([
            {"role": "user", "content": [image_part(data_url_for(d1))]},
        ])
        assert handover.boundary_mismatched == frozenset({1})

    def test_verify_boundary_never_raises(self):
        handover = handover_for([image_part(data_url_for(png_bytes(16)))])
        handover.verify_boundary("not-a-message-list")
        handover.verify_boundary(None)
        assert handover.boundary_submitted is True

    def test_verify_boundary_spans_multiple_user_messages(self):
        """多 user 消息：与 freeze 的跨消息拼接规则一致（规格修正），
        全部 user 消息的图片摘要序列参与比对，不产生误判。"""
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = freeze_request_media([
            {"role": "user", "content": [
                text_part("first"),
                image_part(data_url_for(d1)),
            ]},
            {"role": "assistant", "content": "ack"},
            {"role": "user", "content": [
                image_part(data_url_for(d2)),
            ]},
        ])
        # 首条消息图片在 content 位置 1（前有文本），跨消息顺延
        assert [p[0] for p in handover.parts] == [1, 2]
        handover.verify_boundary([
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [
                text_part("injected"),
                image_part(data_url_for(d1)),
            ]},
            {"role": "user", "content": [image_part(data_url_for(d2))]},
        ])
        assert handover.boundary_submitted is True
        assert handover.boundary_mismatched == frozenset()

    def test_verify_boundary_detects_reorder_in_later_user_message(self):
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = freeze_request_media([
            {"role": "user", "content": [image_part(data_url_for(d1))]},
            {"role": "user", "content": [image_part(data_url_for(d2))]},
        ])
        # 第二条 user 消息内图片调序 -> 对应冻结条目记 mismatch
        handover.verify_boundary([
            {"role": "user", "content": [image_part(data_url_for(d1))]},
            {"role": "user", "content": [
                image_part(data_url_for(png_bytes(48))),  # 替换为其它图
            ]},
        ])
        assert handover.boundary_mismatched == frozenset({1})

    def test_verify_boundary_aligns_to_current_turn_tail(self):
        """质量复审 #1 回归：历史轮次的图片不得参与本轮比对。turn-1 有
        图 d1，turn-2（当前）有图 d2——提交序列 [system, user(d1), user(d2)]
        只对齐末尾本轮 input 切片，验证干净（此前实现会误判 mismatch）。"""
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = freeze_request_media([
            {"role": "user", "content": [image_part(data_url_for(d2))]},
        ])
        assert handover.input_message_count == 1
        handover.verify_boundary([
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [image_part(data_url_for(d1))]},
            {"role": "user", "content": [image_part(data_url_for(d2))]},
        ])
        assert handover.boundary_submitted is True
        assert handover.boundary_mismatched == frozenset()

    def test_verify_boundary_current_turn_mismatch_still_detected(self):
        """历史轮对齐修复不得放过本轮错位：当前轮提交了错误图片仍记
        mismatch。"""
        d1, d2 = png_bytes(16), png_bytes(24)
        handover = freeze_request_media([
            {"role": "user", "content": [image_part(data_url_for(d2))]},
        ])
        handover.verify_boundary([
            {"role": "user", "content": [image_part(data_url_for(d1))]},
            {"role": "user", "content": [image_part(data_url_for(d1))]},
        ])
        assert handover.boundary_mismatched == frozenset({0})

    def test_verify_boundary_accumulates_mismatches_across_calls(self):
        """质量复审 #5：agentic 循环多次 provider.chat 共享同一 handover，
        mismatch 跨调用累积（任一次提交错位即不可信），不被后一次覆盖。"""
        d1 = png_bytes(16)
        handover = handover_for([image_part(data_url_for(d1))])
        handover.verify_boundary([
            {"role": "user", "content": [image_part(data_url_for(png_bytes(48)))]},
        ])
        assert handover.boundary_mismatched == frozenset({0})
        # 第二次调用提交序列正确：先前 mismatch 保留（并集累积）
        handover.verify_boundary([
            {"role": "user", "content": [image_part(data_url_for(d1))]},
        ])
        assert handover.boundary_mismatched == frozenset({0})


# ---------------------------------------------------------------------------
# capture：images 块与受控副本
# ---------------------------------------------------------------------------


class TestFreezeBudget:
    """质量复审 #3：冻结期内存有界（数量/字节预算，溢出拒绝解码）。"""

    def test_freeze_stops_decoding_beyond_per_turn_count(self):
        handover = handover_for([
            image_part(data_url_for(png_bytes(16))) for _ in range(5)
        ])
        assert handover.total_images == 5
        assert all(p[2] is not None for p in handover.parts[:IMAGE_MAX_PER_TURN])
        assert handover.parts[4][2] is None, "数量超限条目不解码"
        assert handover.budget_exceeded_ordinals == frozenset()

    def test_freeze_byte_budget_marks_overflow(self, tmp_path):
        chunk = png_bytes(6 * 1024 * 1024)  # 单图合规，三图合计超 16MiB 预算
        handover = handover_for([
            image_part(data_url_for(chunk)),
            image_part(data_url_for(chunk)),
            image_part(data_url_for(chunk)),
        ])
        assert handover.budget_exceeded_ordinals == frozenset({2})
        assert handover.parts[0][2] is not None
        assert handover.parts[1][2] is not None
        assert handover.parts[2][2] is None
        # 采集观测结论不变：预算内条目落副本，溢出条目记 image_limit_exceeded
        service, _store = make_service(tmp_path)
        capture(service, request_media=handover)
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert images[0]["ref"].startswith("eimage:")
        assert images[1]["ref"].startswith("eimage:")
        assert images[2]["detail_code"] == "image_limit_exceeded"
        assert images[2]["ref"] == "eimage:missing-2"
        assert len(copy_files(tmp_path)) == 2


class TestCaptureImagesBlock:
    def test_two_image_request_creates_ordered_copies(self, tmp_path):
        data = png_bytes(64)
        service, store = make_service(tmp_path)
        capture(service, request_media=handover_for([
            text_part("chart 1"),
            image_part(data_url_for(data)),
            image_part(data_url_for(data)),  # 重复图：独立副本
        ]))
        items = service.queue.queued_items()
        assert len(items) == 1
        envelope = items[0]
        images = envelope.snapshot.content["images"]
        assert [e["ordinal"] for e in images] == [1, 2]
        for entry in images:
            assert set(entry) == {
                "version", "media_type", "ordinal", "digest", "size", "ref",
            }
            assert entry["version"] == 1
            assert entry["media_type"] == "image/png"
            assert entry["digest"] == hashlib.sha256(data).hexdigest()
            assert entry["size"] == len(data)
            assert entry["ref"].startswith("eimage:")
        assert images[0]["ref"] != images[1]["ref"], "重复图各自独立受控引用"
        # 副本可按 subject 绑定解密回原字节
        binding = binding_for()
        for entry in images:
            copy_id = entry["ref"].split(":", 1)[1]
            assert store.load(copy_id, binding) == data
        # 跨 sample 引用拒绝
        assert store.load(copy_id, binding_for("sess-2:x")) is None
        # CaptureEnvelope 携带受控句柄
        assert envelope.image_copy_ids == tuple(
            e["ref"].split(":", 1)[1] for e in images
        )

    def test_text_only_run_explicit_zero_count(self, tmp_path):
        service, _store = make_service(tmp_path)
        capture(service, request_media=handover_for([text_part("hello")]))
        content = service.queue.queued_items()[0].snapshot.content
        assert content["images"] == []
        assert service.queue.queued_items()[0].image_copy_ids == ()

    def test_no_request_media_keeps_block_absent(self, tmp_path):
        """旧调用方（未传 request_media）快照不新增 images 键（向后兼容）。"""
        service, _store = make_service(tmp_path)
        capture(service)
        content = service.queue.queued_items()[0].snapshot.content
        assert "images" not in content

    def test_external_link_recorded_image_missing(self, tmp_path):
        service, store = make_service(tmp_path)
        capture(service, request_media=handover_for([
            image_part("https://example.com/remote.png"),
        ]))
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert len(images) == 1  # 保留原数
        entry = images[0]
        assert entry["ordinal"] == 0
        assert entry["detail_code"] == "image_missing"
        assert entry["ref"] == f"eimage:missing-{entry['ordinal']}"
        assert service.queue.queued_items()[0].image_copy_ids == ()
        assert copy_files(tmp_path) == [], "外链图不留副本"

    def test_lost_image_preserves_original_count(self, tmp_path):
        data = png_bytes(64)
        handover = RequestMediaHandover(
            parts=((1, "image/png", data), (2, "image/png", None)),
            digests=(hashlib.sha256(data).hexdigest(), None),
        )
        service, store = make_service(tmp_path)
        capture(service, request_media=handover)
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert [e["ordinal"] for e in images] == [1, 2]  # 原数保留
        assert images[0]["ref"].startswith("eimage:")
        assert "detail_code" not in images[0]
        assert images[1]["detail_code"] == "image_missing"
        assert images[1]["ref"] == "eimage:missing-2"
        binding = binding_for()
        assert store.load(images[0]["ref"].split(":", 1)[1], binding) == data

    def test_boundary_digest_mismatch_recorded_without_copy(self, tmp_path):
        data = png_bytes(64)
        handover = RequestMediaHandover(
            parts=((0, "image/png", data), (1, "image/png", png_bytes(32))),
            digests=(
                hashlib.sha256(data).hexdigest(),
                hashlib.sha256(png_bytes(32)).hexdigest(),
            ),
        )
        handover.boundary_submitted = True
        handover.boundary_mismatched = frozenset({0})
        service, store = make_service(tmp_path)
        capture(service, request_media=handover)
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert images[0]["detail_code"] == "image_digest_mismatch"
        assert images[0]["ref"] == "eimage:missing-0"
        assert images[1]["ref"].startswith("eimage:")  # 正常条目不受影响
        assert len(copy_files(tmp_path)) == 1


class TestCaptureImageLimits:
    def test_per_image_oversize_rejected_no_copy_no_degrade(self, tmp_path):
        oversized = png_bytes(IMAGE_MAX_BYTES_PER_IMAGE + 1)
        normal = png_bytes(64)
        service, store = make_service(tmp_path)
        capture(service, request_media=handover_for([
            image_part(data_url_for(oversized)),
            image_part(data_url_for(normal)),
        ]))
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert images[0]["detail_code"] == "image_limit_exceeded"
        assert images[0]["size"] == len(oversized)
        assert images[0]["ref"] == "eimage:missing-0"
        assert images[1]["ref"].startswith("eimage:")
        assert len(copy_files(tmp_path)) == 1

    def test_count_over_limit_rejects_all_without_copies(self, tmp_path):
        service, _store = make_service(tmp_path)
        assert IMAGE_MAX_PER_TURN == 4
        capture(service, request_media=handover_for([
            image_part(data_url_for(png_bytes(16))) for _ in range(5)
        ]))
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert len(images) == 5
        assert all(
            e["detail_code"] == "image_limit_exceeded" for e in images
        )
        assert all(e["ref"].startswith("eimage:missing-") for e in images)
        assert copy_files(tmp_path) == []

    def test_total_bytes_over_limit_rejects_remaining(self, tmp_path):
        """合计超限：预算内条目照常落副本，其后条目保留拒绝标记。"""
        service, store = make_service(tmp_path)
        assert IMAGE_MAX_BYTES_TOTAL == 16 * 1024 * 1024
        chunk = png_bytes(6 * 1024 * 1024)  # 单图合规，三图合计 18MiB 超限
        capture(service, request_media=handover_for([
            image_part(data_url_for(chunk)),
            image_part(data_url_for(chunk)),
            image_part(data_url_for(chunk)),
        ]))
        images = service.queue.queued_items()[0].snapshot.content["images"]
        assert [e["ordinal"] for e in images] == [0, 1, 2]
        assert images[0]["ref"].startswith("eimage:")
        assert images[1]["ref"].startswith("eimage:")
        assert images[2]["detail_code"] == "image_limit_exceeded"
        assert images[2]["ref"] == "eimage:missing-2"
        assert len(copy_files(tmp_path)) == 2


class TestNoSecondAuthorization:
    def test_repeat_capture_reuses_same_copy_without_reauth(self, tmp_path):
        """无二次授权：同一 (subject, ordinal) 重复捕获返回既有副本，
        不重复落盘、不需要任何授权回调（存储 API 无授权参数）；且重试
        不重复登记新建句柄（image_copy_ids 仅含新建副本）。"""
        data = png_bytes(64)
        service, store = make_service(tmp_path)
        handover = handover_for([
            text_part("t"),
            image_part(data_url_for(data)),
        ])
        capture(service, request_media=handover, run_id="run-1")
        first_env = service.queue.queued_items()[0]
        first_refs = [
            e["ref"] for e in
            first_env.snapshot.content["images"]
            if e["ref"].startswith("eimage:") and "missing" not in e["ref"]
        ]
        assert first_env.image_copy_ids == tuple(
            ref.split(":", 1)[1] for ref in first_refs
        )
        capture(service, request_media=handover, run_id="run-2")
        second_env = service.queue.queued_items()[1]
        second_refs = [
            e["ref"] for e in
            second_env.snapshot.content["images"]
            if e["ref"].startswith("eimage:") and "missing" not in e["ref"]
        ]
        assert second_refs == first_refs
        # 复用既有副本：无新建句柄（质量复审 #2）
        assert second_env.image_copy_ids == ()
        assert len(copy_files(tmp_path)) == 1, "重复捕获不重复落盘"
        # 副本直接可读（无任何授权回调）
        binding = binding_for()
        assert store.load(first_refs[0].split(":", 1)[1], binding) == data


# ---------------------------------------------------------------------------
# 失败清理
# ---------------------------------------------------------------------------


class FakeEvidenceStore:
    def __init__(self, fail: bool = False):
        self.fail = fail

    async def save_snapshot(self, target, snapshot):
        if self.fail:
            raise RuntimeError("evidence store down")
        return "snapshots/0.json"


class FlakyImageStore:
    """第二次 save 抛错的注入桩（部分副本失败清理测试）。"""

    def __init__(self, inner: EvaluationImageStore):
        self.inner = inner
        self.calls = 0

    def save(self, subject_digest, ordinal, data):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("disk full")
        return self.inner.save(subject_digest, ordinal, data)

    def release(self, copy_id):
        return self.inner.release(copy_id)


class TestFailureCleanup:
    def test_capture_save_failure_releases_partial_copies(self, tmp_path):
        real_store = EvaluationImageStore(
            images_root=tmp_path / "images",
            fernet=Fernet(Fernet.generate_key()),
        )
        service, _ = make_service(tmp_path, image_store=FlakyImageStore(real_store))
        capture(service, request_media=handover_for([
            image_part(data_url_for(png_bytes(16))),
            image_part(data_url_for(png_bytes(24))),
        ]))
        # 部分副本清理 + 整体隔离（无快照入队）
        assert copy_files(tmp_path) == []
        assert service.counters.snapshot()["capture_error"] == 1
        assert service.queue.queued_items() == []

    async def test_persist_failure_releases_envelope_copies(self, tmp_path):
        service, store = make_service(
            tmp_path, evidence_store=FakeEvidenceStore(fail=True),
        )
        capture(service, request_media=handover_for([
            image_part(data_url_for(png_bytes(16))),
        ]))
        assert service.queue.queued_items(), "样本应先入队"
        assert len(copy_files(tmp_path)) == 1
        await service.queue.start()
        assert await wait_until(
            lambda: service.counters.snapshot()["capture_error"] == 1
        )
        await service.queue.stop()
        assert copy_files(tmp_path) == [], "持久化失败清理受控副本"

    def test_capture_exception_path_releases_copies(self, tmp_path):
        """规格修正：_process_request_media 建立副本之后、入队之前任何
        异常（此处打桩 _build_evidence_targets 抛错）同样释放副本。"""
        service, _store = make_service(tmp_path)

        def _boom(**_kwargs):
            raise RuntimeError("envelope build failed")

        service._build_evidence_targets = _boom
        capture(service, request_media=handover_for([
            image_part(data_url_for(png_bytes(16))),
        ]))
        assert copy_files(tmp_path) == [], "捕获异常路径不留副本"
        assert service.counters.snapshot()["capture_error"] == 1
        assert service.queue.queued_items() == []

    def test_queue_full_releases_only_new_copies(self, tmp_path):
        """规格修正（质量复审 #2）：队列满仅释放本轮【新建】副本。
        run-1（subject A）已接受快照的副本不受 run-2（subject B）拒绝
        影响——重试 subject 稳定，若整表释放会删掉已接受快照的引用。"""
        service, store = make_service(tmp_path, queue_maxsize=1)
        capture(service,
                request_media=handover_for([image_part(data_url_for(png_bytes(16)))]),
                run_id="run-1", subject_id="sess-1:a")
        assert service.counters.snapshot()["captured"] == 1
        accepted_ref = [
            e["ref"] for e in
            service.queue.queued_items()[0].snapshot.content["images"]
        ][0]
        accepted_copy = accepted_ref.split(":", 1)[1]
        accepted_binding = binding_for("sess-1:a")
        # run-2：不同 subject（新建副本）在 queue_full 路径被释放
        capture(service,
                request_media=handover_for([image_part(data_url_for(png_bytes(24)))]),
                run_id="run-2", subject_id="sess-1:b")
        snapshot_ = service.counters.snapshot()
        assert snapshot_["queue_full"] == 1
        remaining = copy_files(tmp_path)
        assert remaining == [accepted_copy], "仅新建副本被释放"
        assert store.load(accepted_copy, accepted_binding) is not None, \
            "已接受快照的副本引用不得悬空"

    def test_retry_rejection_keeps_accepted_snapshot_copy(self, tmp_path):
        """复现质量复审 #2 场景：重试 subject 稳定 → run-2 复用 run-1
        副本（created=False，无新建句柄）；run-2 被拒（queue_full）不得
        释放 run-1 已接受快照引用的文件。"""
        service, store = make_service(tmp_path, queue_maxsize=1)
        handover = handover_for([image_part(data_url_for(png_bytes(16)))])
        capture(service, request_media=handover, run_id="run-1")
        accepted_ref = service.queue.queued_items()[0].snapshot.content["images"][0]["ref"]
        accepted_copy = accepted_ref.split(":", 1)[1]
        binding = binding_for()
        capture(service, request_media=handover, run_id="run-2")
        assert service.counters.snapshot()["queue_full"] == 1
        assert copy_files(tmp_path) == [accepted_copy]
        assert store.load(accepted_copy, binding) is not None

    def test_release_failure_bumps_counter(self, tmp_path):
        """image_release_failed 计数：释放失败计数 + 告警，不阻断。"""
        real_store = EvaluationImageStore(
            images_root=tmp_path / "images",
            fernet=Fernet(Fernet.generate_key()),
        )

        class BrokenReleaseStore:
            def save(self, s, o, d):
                return real_store.save(s, o, d)

            def release(self, copy_id):
                raise RuntimeError("unlink failed")

        service, _ = make_service(tmp_path, image_store=BrokenReleaseStore())
        service._release_image_copies(("a" * 32,))
        assert service.counters.snapshot()["image_release_failed"] == 1
