"""plan T5 S1: 任务约束解析（evaluation_constraints）失败测试。

覆盖：
- 文本规则解析：交付（制品）、字数上限、文件名集合、精确内容摘要
  （HMAC-SHA256，密钥版本随存）、无法解析的显式要求记 unparsed、
  无要求为空。
- 内容摘要归一化：UTF-8、CRLF/CR -> LF、最多剥一个末尾 LF、全串
  HMAC（禁止子串匹配）。
- constraint_summary 投影：只落规则标识 + 计数 + digest 密钥版本，
  不落明文预期内容与路径。
- task-artifact-cmd.json 真实用例 body：括号双文件语法、workspace
  交付（不把 workspace: 当文件名）、精确内容摘要；报告不隐含 Markdown。
- structured 精确字段合并：union / 取更严，工具不得放宽。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest

from app.application.evaluation_constraints import (
    ConstraintParser,
    ParsedConstraints,
    content_digest,
    parse_constraints,
    verify_content_digest,
)
from app.application.evaluation_image_store import derive_constraint_digest_key

# 测试用镜像副本密钥材料（生产为 Fernet 密钥字节；摘要密钥经单一权威公式派生）
KEY = b"test-image-copy-key-material"


def _expected_content_digest(text: str) -> str:
    key = derive_constraint_digest_key(KEY)
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def _rule_kinds(parsed: ParsedConstraints) -> list[str]:
    return [rule["kind"] for rule in parsed.rules]


class TestTextRules:
    def test_delivery_and_word_count(self):
        parsed = parse_constraints(
            "以制品形式交付报告，报告不超过200字",
            key_version=1, digest_key=KEY,
        )
        # 报告不隐含 Markdown：恰两条规则，无文件/格式类规则
        assert _rule_kinds(parsed) == ["delivery", "word_count"]
        wc = parsed.rules[1]
        assert wc["target"] == "report"
        assert wc["max"] == 200

    def test_file_names_set(self):
        parsed = parse_constraints(
            "交付两个文件 a.md 和 b.md",
            key_version=1, digest_key=KEY,
        )
        assert _rule_kinds(parsed) == ["file_names"]
        rule = parsed.rules[0]
        assert set(rule["names"]) == {"a.md", "b.md"}
        assert rule["count"] == 2

    def test_content_digest_rule(self):
        parsed = parse_constraints(
            "文件 x.md 内容必须为 'AB'",
            key_version=3, digest_key=KEY,
        )
        # 命名交付物集合 + 精确内容摘要（content 规则在前）
        assert _rule_kinds(parsed) == ["content", "file_names"]
        rule = parsed.rules[0]
        assert rule["file"] == "x.md"
        assert rule["key_version"] == 3
        assert rule["digest"] == _expected_content_digest("AB")

    def test_unparsed_requirement(self):
        sentence = "输出必须包含表格，其他照常"
        parsed = parse_constraints(sentence, key_version=1, digest_key=KEY)
        assert _rule_kinds(parsed) == ["unparsed"]
        assert parsed.rules[0]["text_digest"] == hashlib.sha256(
            sentence.encode("utf-8")
        ).hexdigest()

    def test_no_requirements_is_empty(self):
        parsed = parse_constraints(
            "帮我看看这段日志为什么报错",
            key_version=1, digest_key=KEY,
        )
        assert parsed.rules == ()
        assert parsed.summary["counts"]["total"] == 0

    def test_analysis_mention_without_cue_yields_no_rules(self):
        # 纯分析语境提及文件名不构成交付约束（质量评审 #2）
        parsed = parse_constraints(
            "分析 config.py 里的报错为什么发生",
            key_version=1, digest_key=KEY,
        )
        assert parsed.rules == ()
        assert parsed.summary["counts"]["file_names"] == 0

    def test_file_mention_with_delivery_cue_preserved(self):
        # 交付语境 + 文件名 -> file_names 规则保留
        parsed = parse_constraints(
            "以制品形式交付 config.py 的修复版本",
            key_version=1, digest_key=KEY,
        )
        kinds = _rule_kinds(parsed)
        assert "delivery" in kinds
        file_rule = next(r for r in parsed.rules if r["kind"] == "file_names")
        assert set(file_rule["names"]) == {"config.py"}

    def test_trailing_english_period_filename_still_parsed(self):
        # 句末单个英文句点不吞文件名（质量评审 #5）
        parsed = parse_constraints(
            "交付两个文件 a.md. 和 b.md",
            key_version=1, digest_key=KEY,
        )
        file_rule = next(r for r in parsed.rules if r["kind"] == "file_names")
        assert set(file_rule["names"]) == {"a.md", "b.md"}

    def test_parse_is_deterministic(self):
        goal = "交付两个文件 a.md 和 b.md，文件 b.md 内容必须为 'hi'"
        a = parse_constraints(goal, key_version=1, digest_key=KEY)
        b = parse_constraints(goal, key_version=1, digest_key=KEY)
        assert a.rules == b.rules
        assert a.summary == b.summary


class TestContentDigest:
    def test_digest_uses_derived_key(self):
        assert content_digest("AB", digest_key=KEY) == _expected_content_digest("AB")

    def test_verify_exact_match(self):
        digest = content_digest("AB", digest_key=KEY)
        assert verify_content_digest("AB", digest, digest_key=KEY) is True

    def test_normalization_crlf_cr_and_single_trailing_lf(self):
        digest = content_digest("A\nB", digest_key=KEY)
        assert verify_content_digest("A\r\nB", digest, digest_key=KEY) is True
        assert verify_content_digest("A\rB", digest, digest_key=KEY) is True
        # 最多剥一个末尾 LF：单个 LF 与原文全串匹配
        assert verify_content_digest("AB\n", content_digest(
            "AB", digest_key=KEY), digest_key=KEY) is True
        # 两个 LF 只剥一个：剩余一个 LF 后不再与 "AB" 全串匹配
        assert verify_content_digest(
            "AB\n\n", content_digest("AB", digest_key=KEY), digest_key=KEY,
        ) is False

    def test_substring_matching_forbidden(self):
        digest = content_digest("AB", digest_key=KEY)
        assert verify_content_digest("XABY", digest, digest_key=KEY) is False
        assert verify_content_digest("ABC", digest, digest_key=KEY) is False
        assert verify_content_digest("", digest, digest_key=KEY) is False

    def test_verify_rejects_malformed_expected_digest(self):
        assert verify_content_digest("AB", "not-hex", digest_key=KEY) is False
        assert verify_content_digest("AB", "", digest_key=KEY) is False

    def test_empty_digest_key_rejected(self):
        # 空密钥静默成功会产出不可核验的摘要（质量评审 #7）
        with pytest.raises(ValueError):
            content_digest("AB", digest_key=b"")
        with pytest.raises(ValueError):
            verify_content_digest("AB", "00" * 32, digest_key=b"")
        with pytest.raises(ValueError):
            parse_constraints("交付两个文件 a.md 和 b.md", digest_key=b"")
        with pytest.raises(ValueError):
            ConstraintParser(digest_key=b"", key_version=1)


class TestSummaryProjection:
    def test_summary_carries_rule_ids_counts_and_key_version(self):
        parsed = parse_constraints(
            "以制品形式交付报告，报告不超过200字",
            key_version=7, digest_key=KEY,
        )
        summary = parsed.summary
        assert summary["schema_version"] == 1
        assert summary["digest_key_version"] == 7
        assert summary["rules"] == [
            {"kind": "delivery"},
            {"kind": "word_count", "target": "report", "max": 200},
        ]
        assert summary["counts"]["delivery"] == 1
        assert summary["counts"]["word_count"] == 1
        assert summary["counts"]["total"] == 2

    def test_summary_never_contains_paths_or_expected_content(self):
        parsed = parse_constraints(
            "交付两个文件 a.md 和 b.md，文件 b.md 内容必须为 'AB'",
            key_version=1, digest_key=KEY,
        )
        summary = json.dumps(parsed.summary, ensure_ascii=False)
        assert "a.md" not in summary
        assert "b.md" not in summary
        assert "AB" not in summary

    def test_content_summary_keeps_only_key_version(self):
        parsed = parse_constraints(
            "文件 x.md 内容必须为 'AB'",
            key_version=2, digest_key=KEY,
        )
        content_rules = [
            r for r in parsed.summary["rules"] if r["kind"] == "content"
        ]
        assert content_rules == [{"kind": "content", "key_version": 2}]
        # 完整规则保留 digest（非明文），供终态核验
        assert parsed.rules[0]["digest"] == _expected_content_digest("AB")

    def test_file_names_summary_only_count(self):
        parsed = parse_constraints(
            "交付两个文件 a.md 和 b.md",
            key_version=1, digest_key=KEY,
        )
        assert parsed.summary["rules"] == [{"kind": "file_names", "count": 2}]
        assert parsed.summary["counts"]["file_names"] == 1
        assert parsed.summary["counts"]["file_count"] == 2


class TestTaskArtifactCmdCorpus:
    def test_corpus_body_bracket_syntax_workspace_and_exact_content(self):
        corpus_path = (
            Path(__file__).resolve().parents[2]
            / "tests/e2e/conversations/task-artifact-cmd.json"
        )
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        body = corpus["messages"][0]["action_params"]["body"]
        parsed = parse_constraints(body, key_version=1, digest_key=KEY)
        kinds = _rule_kinds(parsed)

        file_rule = next(
            r for r in parsed.rules if r["kind"] == "file_names"
        )
        assert set(file_rule["names"]) == {
            "task-output-a.txt", "task-output-b.md",
        }
        # workspace: storage_ref 不是文件名
        assert "workspace" not in set(file_rule["names"])

        contents = [r for r in parsed.rules if r["kind"] == "content"]
        assert {r["file"] for r in contents} == {
            "task-output-a.txt", "task-output-b.md",
        }
        assert {r["digest"] for r in contents} == {
            _expected_content_digest("artifact a"),
            _expected_content_digest("# artifact b"),
        }
        assert "delivery" in kinds
        assert not any(k == "unparsed" for k in kinds)

        summary = json.dumps(parsed.summary, ensure_ascii=False)
        assert "task-output-a.txt" not in summary
        assert "artifact a" not in summary


class TestUpperBoundPhrasings:
    """缺陷 4（P1）：字数上限的常见中文形态必须全部归一为 word_count。

    真实 E2E fixture（task-artifact-chat）使用 "200字以内" 形态；既有
    正则只识别 "不超过 N 字" 家族导致漏解析。下界（至少/超过 N 字）
    保持在 unparsed 通道，不产出 word_count。
    """

    @pytest.mark.parametrize(
        "goal",
        [
            "报告不超过200字",
            "报告不得超过200字",
            "报告不能超过200字",
            "报告至多 200字",
            "报告200字以内",
            "报告200字以下",
            "报告字数限200字",
        ],
    )
    def test_upper_bound_forms_parse_to_single_word_count(self, goal):
        parsed = parse_constraints(goal, key_version=1, digest_key=KEY)
        wc = [r for r in parsed.rules if r["kind"] == "word_count"]
        assert len(wc) == 1
        assert wc[0]["max"] == 200
        assert not any(r["kind"] == "unparsed" for r in parsed.rules)

    def test_lower_bound_stays_in_unparsed_channel(self):
        parsed = parse_constraints(
            "报告至少500字", key_version=1, digest_key=KEY,
        )
        assert _rule_kinds(parsed) == ["unparsed"]

    def test_prose_position_reference_does_not_trigger(self):
        # 复审 1（Medium）："第N字以内" 是散文位置指代，不是字数约束；
        # 裸数字形态不得在散文语境产出 word_count（终态核验 wc 是硬门，
        # 误产出会把含散文指代的任务误判 violated），也不得误标 unparsed
        parsed = parse_constraints(
            "在第200字以内的地方停住", key_version=1, digest_key=KEY,
        )
        assert parsed.rules == ()

    def test_attributive_bare_form_does_not_trigger_word_count(self):
        # 复审 1（Medium）："200字以内的摘要" 是定语描述（描述既有材料），
        # 不是对交付物的字数约束；同句后文的真实要求（交付500字报告）
        # 不在封闭词表内 -> 记 unparsed，绝不误产出 word_count 硬门
        parsed = parse_constraints(
            "请先阅读规格书中200字以内的摘要，再交付500字报告",
            key_version=1, digest_key=KEY,
        )
        assert not any(r["kind"] == "word_count" for r in parsed.rules)

    def test_bare_form_with_cue_still_triggers(self):
        # 交付语境句中裸数字形态照常触发（复审 1 的"cue 存在时触发"反向
        # 验证；真实 fixture "调研报告(200字以内)、以制品形式交付" 同理）
        parsed = parse_constraints(
            "交付报告，200字以内", key_version=1, digest_key=KEY,
        )
        wc = [r for r in parsed.rules if r["kind"] == "word_count"]
        assert len(wc) == 1
        assert wc[0]["max"] == 200
        assert wc[0]["target"] == "report"

    def test_common_control_within_phrasing_still_triggers(self):
        # 常见表达回归钉死："控制在N字以内"（数字前是"在"但无"第"）
        # 不是散文位置指代，必须继续触发
        parsed = parse_constraints(
            "回答控制在200字以内", key_version=1, digest_key=KEY,
        )
        wc = [r for r in parsed.rules if r["kind"] == "word_count"]
        assert len(wc) == 1
        assert wc[0]["max"] == 200

    def test_mixed_sentence_partial_recognition_keeps_unparsed(self):
        # 部分识别的混合句：已识别出 word_count，未被识别的要求语气
        # （"必须包含数据来源"）不得被静默丢弃
        parsed = parse_constraints(
            "报告200字以内，且必须包含数据来源",
            key_version=1, digest_key=KEY,
        )
        kinds = _rule_kinds(parsed)
        assert "word_count" in kinds
        assert "unparsed" in kinds

    def test_cue_modifying_parsed_constraint_does_not_over_trigger(self):
        # 防过触发：语气词直接修饰已解析约束（"必须不超过200字"）时
        # 整句已确定性解析，不得追加 unparsed
        parsed = parse_constraints(
            "报告必须不超过200字", key_version=1, digest_key=KEY,
        )
        assert _rule_kinds(parsed) == ["word_count"]


class TestTaskArtifactChatCorpus:
    """真实 E2E fixture 约束串（tests/e2e/conversations/task-artifact-chat.json）：
    必须解析出 {delivery, word_count(200)} 且无 unparsed——漏解析
    word_count 时终态核验对任意制品放行（500 字报告判 task_success）。"""

    def test_fixture_goal_parses_delivery_and_word_count_200(self):
        corpus_path = (
            Path(__file__).resolve().parents[2]
            / "tests/e2e/conversations/task-artifact-chat.json"
        )
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        goal = corpus["messages"][0]["content"]
        parsed = parse_constraints(goal, key_version=1, digest_key=KEY)
        kinds = _rule_kinds(parsed)
        assert kinds == ["delivery", "word_count"]
        wc = parsed.rules[1]
        assert wc["target"] == "report"
        assert wc["max"] == 200
        assert "unparsed" not in kinds


class TestStructuredMerge:
    def test_structured_file_names_union_and_delivery(self):
        parsed = parse_constraints(
            "交付 a.md",
            structured={"file_names": ["b.md"], "delivery": True},
            key_version=1, digest_key=KEY,
        )
        file_rule = next(r for r in parsed.rules if r["kind"] == "file_names")
        assert set(file_rule["names"]) == {"a.md", "b.md"}
        assert "delivery" in _rule_kinds(parsed)

    def test_structured_word_count_takes_stricter(self):
        parsed = parse_constraints(
            "报告不超过200字",
            structured={"word_count_max": 100},
            key_version=1, digest_key=KEY,
        )
        wc = [r for r in parsed.rules if r["kind"] == "word_count"]
        assert len(wc) == 1
        assert wc[0]["max"] == 100

    def test_structured_content_does_not_weaken_text_rule(self):
        parsed = parse_constraints(
            "文件 x.md 内容必须为 'AB'",
            structured={"content_expectations": {"x.md": "OTHER"}},
            key_version=1, digest_key=KEY,
        )
        contents = [r for r in parsed.rules if r["kind"] == "content"]
        assert len(contents) == 1
        assert contents[0]["digest"] == _expected_content_digest("AB")

    def test_structured_content_for_other_file_adds(self):
        parsed = parse_constraints(
            "交付 a.md",
            structured={"content_expectations": {"c.txt": "X"}},
            key_version=1, digest_key=KEY,
        )
        contents = [r for r in parsed.rules if r["kind"] == "content"]
        assert len(contents) == 1
        assert contents[0]["file"] == "c.txt"
        assert contents[0]["digest"] == _expected_content_digest("X")


class TestConstraintParser:
    def test_parser_binds_key_and_version(self):
        parser = ConstraintParser(digest_key=KEY, key_version=5)
        parsed = parser.parse("文件 x.md 内容必须为 'AB'")
        assert parsed.rules[0]["key_version"] == 5
        assert parsed.rules[0]["digest"] == content_digest(
            "AB", digest_key=KEY,
        )

    def test_parser_structured_passthrough(self):
        parser = ConstraintParser(digest_key=KEY, key_version=1)
        parsed = parser.parse("交付 a.md", structured={"delivery": True})
        assert "delivery" in _rule_kinds(parsed)

    def test_empty_goal_is_empty(self):
        parser = ConstraintParser(digest_key=KEY, key_version=1)
        assert parser.parse("").rules == ()
        assert parser.parse(None).rules == ()
