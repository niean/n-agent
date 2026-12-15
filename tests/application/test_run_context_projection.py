# tests/application/test_run_context_projection.py
"""run_context 投影测试：工具字段白名单、候选材料投影与共用脱敏函数。

覆盖：白名单初始为空、注册校验（空名/空路径/保留根/畸形路径）、
project_tool_result 仅按注册路径提取字符串叶子并生成位置（规范 JSON
UTF-8 字节偏移）、长度（码点）与运行内摘要（SHA-256）；JSON 转义、
非 ASCII 兄弟节点不漂移、同文不同路径、未注册、缺字段、非字符串、
映射失败与参数/附件/截图禁止采集；共用脱敏函数的 精确值 -> 内建
凭据 -> 鉴权链接 -> 邮箱/电话/账户标识次序。
"""
from __future__ import annotations

import hashlib
import json
from types import MappingProxyType

import pytest

from app.application import run_context_projection as projection_module
from app.application.run_context_projection import (
    ProjectedToolField,
    project_tool_result,
    redact_candidate_text,
    register_tool_fields,
)
from app.domain.evaluation.models import canonical_json_bytes


# ---------------------------------------------------------------------------
# S3.1 / S3.3：白名单与注册校验
# ---------------------------------------------------------------------------

class TestAllowlistRegistry:
    def test_initial_allowlist_is_empty(self):
        """生产初始集为空：白名单只经显式注册增长。"""
        assert projection_module.TOOL_RESULT_FIELD_ALLOWLIST == {}

    def test_register_rejects_invalid_names_and_paths(self):
        with pytest.raises(ValueError):
            register_tool_fields("", ("result.summary",))
        with pytest.raises(ValueError):
            register_tool_fields("   ", ("result.summary",))
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", ())
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", None)
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", ("result.summary", ""))
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", ("a..b",))
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", (123,))  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            register_tool_fields("tool_a", "result.summary")  # str 不是路径集合
        # 校验失败不得污染全局状态
        assert projection_module.TOOL_RESULT_FIELD_ALLOWLIST == {}

    def test_register_rejects_reserved_roots(self):
        """参数/附件/截图根路径禁止注册采集。"""
        for path in (
            "arguments.x",
            "params.query",
            "attachments.0.name",
            "screenshot.path",
        ):
            with pytest.raises(ValueError):
                register_tool_fields("tool_a", (path,))
        assert projection_module.TOOL_RESULT_FIELD_ALLOWLIST == {}

    def test_register_merges_and_replaces_via_local_table(self, monkeypatch):
        monkeypatch.setattr(
            projection_module, "TOOL_RESULT_FIELD_ALLOWLIST", {},
        )
        register_tool_fields("eval_probe", ("result.summary",))
        register_tool_fields("eval_probe", ("result.summary", "result.error"))
        assert projection_module.TOOL_RESULT_FIELD_ALLOWLIST["eval_probe"] == (
            "result.summary",
            "result.error",
        )
        register_tool_fields(
            "eval_probe", ("result.detail",), replace=True,
        )
        assert projection_module.TOOL_RESULT_FIELD_ALLOWLIST["eval_probe"] == ("result.detail",)


# ---------------------------------------------------------------------------
# S3.2 / S3.4：project_tool_result 投影
# ---------------------------------------------------------------------------

_LOCAL_ALLOWLIST = MappingProxyType({
    "eval_probe": ("result.summary", "result.detail.note"),
    "plain_tool": ("text",),
})


class TestProjectToolResult:
    def _assert_span(self, payload, projected: ProjectedToolField) -> None:
        canonical = canonical_json_bytes(payload)
        token = json.dumps(projected.text, ensure_ascii=False).encode("utf-8")
        assert canonical[
            projected.position : projected.position + len(token)
        ] == token

    def test_registered_paths_projected_with_position_length_digest(self):
        payload = {"result": {"summary": "hello world"}}
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )

        assert len(fields) == 1
        field = fields[0]
        assert isinstance(field, ProjectedToolField)
        assert field.tool_name == "eval_probe"
        assert field.field_path == "result.summary"
        assert field.text == "hello world"
        assert field.length == len("hello world")
        assert field.digest == hashlib.sha256(b"hello world").hexdigest()
        self._assert_span(payload, field)

    def test_json_escaped_text_position_matches_canonical_bytes(self):
        text = 'he said "hi"\n第二行\tok'
        payload = {"result": {"summary": text}}
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )

        assert len(fields) == 1
        field = fields[0]
        assert field.text == text
        assert field.length == len(text)  # 码点数，非字节
        self._assert_span(payload, field)

    def test_non_ascii_sibling_does_not_drift_byte_offset(self):
        """目标叶子之前存在非 ASCII 兄弟键/值：偏移必须按 UTF-8 字节
        计，不得随字符数漂移（审查实测漂移用例锁定）。"""
        payload = {"result": {"a": "中", "summary": "hello"}}
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )

        assert len(fields) == 1
        field = fields[0]
        # 字节算术：{ =1, "result"=8, :=1, { =1, "a"=3, :=1, "中"=5（引号+3字节），
        # , =1, "summary"=9, :=1 -> "hello" token 起始于字节 31
        assert field.position == 31
        self._assert_span(payload, field)

    def test_same_text_on_two_registered_paths_each_projected(self):
        payload = {"result": {"summary": "same", "detail": {"note": "same"}}}
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )

        assert [f.field_path for f in fields] == [
            "result.summary",
            "result.detail.note",
        ]
        assert fields[0].position != fields[1].position
        for field in fields:
            self._assert_span(payload, field)

    def test_unregistered_tool_yields_nothing(self):
        payload = {"result": {"summary": "hello"}}
        assert project_tool_result(
            "unknown_tool", payload, allowlist=_LOCAL_ALLOWLIST,
        ) == ()

    def test_missing_field_and_non_string_leaf_rejected(self):
        payload = {"result": {"summary": 42}, "text": {"nested": "deep"}}
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )
        # result.summary 非字符串叶子拒绝；result.detail.note 缺字段拒绝
        assert fields == ()

        payload = {"text": "plain"}
        fields = project_tool_result(
            "plain_tool", payload, allowlist=_LOCAL_ALLOWLIST,
        )
        assert [f.text for f in fields] == ["plain"]

    def test_mapping_failure_rejected(self):
        assert project_tool_result(
            "eval_probe", "not a mapping", allowlist=_LOCAL_ALLOWLIST,
        ) == ()
        assert project_tool_result(
            "eval_probe", None, allowlist=_LOCAL_ALLOWLIST,
        ) == ()
        assert project_tool_result(
            "eval_probe", ["list"], allowlist=_LOCAL_ALLOWLIST,
        ) == ()

    def test_arguments_attachments_screenshot_never_collected(self):
        """参数/附件/截图键存在于载荷也绝不采集：未注册即拒绝，
        局部表显式登记保留根同样拒绝（双保险）。"""
        payload = {
            "arguments": {"cmd": "rm -rf /"},
            "attachments": [{"name": "a.png"}],
            "screenshot": "base64...",
            "result": {"summary": "safe"},
        }
        fields = project_tool_result(
            "eval_probe", payload, allowlist=_LOCAL_ALLOWLIST,
        )
        assert [f.field_path for f in fields] == ["result.summary"]

        poisoned = MappingProxyType({
            "eval_probe": ("arguments.cmd", "screenshot"),
        })
        assert project_tool_result(
            "eval_probe", payload, allowlist=poisoned,
        ) == ()


# ---------------------------------------------------------------------------
# S2.3（投影侧）：共用脱敏函数
# ---------------------------------------------------------------------------

class TestRedactCandidateText:
    def test_builtin_credentials_masked(self):
        text = "token sk-abcdefghijklmnopqrst in logs"
        out = redact_candidate_text(text)
        assert "sk-abcdefghijklmnopqrst" not in out
        assert "[redacted]" in out

    def test_email_masked(self):
        out = redact_candidate_text("mail alice@example.com now")
        assert "alice@example.com" not in out
        assert "[redacted]" in out

    def test_phone_masked(self):
        out = redact_candidate_text("call 13812345678 now")
        assert "13812345678" not in out
        assert "[redacted]" in out

    def test_account_identifier_value_masked_key_kept(self):
        out = redact_candidate_text("user_id=U123456 signed in")
        assert "U123456" not in out
        assert "user_id=" in out

    def test_auth_link_masked_plain_link_kept(self):
        text = (
            "see https://api.example.com/x?access_token=abc123&x=1 "
            "and https://example.com/a?b=1 done"
        )
        out = redact_candidate_text(text)
        assert "access_token=abc123" not in out
        assert "https://example.com/a?b=1" in out

    def test_precise_redactor_applied_before_builtin_rules(self):
        out = redact_candidate_text(
            "Alice paid with sk-abcdefghijklmnopqrst today",
            precise_redactor=lambda t: t.replace("Alice", "[Alice]"),
        )
        assert "Alice paid" not in out
        assert "[Alice] paid" in out
        assert "sk-abcdefghijklmnopqrst" not in out

    def test_plain_text_untouched(self):
        text = "ordinary deployment note without sensitive shapes"
        assert redact_candidate_text(text) == text

    def test_full_mask_output_for_mask_only_inputs(self):
        assert redact_candidate_text("sk-abcdefghijklmnopqrst") == "[redacted]"
