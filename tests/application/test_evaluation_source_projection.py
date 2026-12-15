"""faithfulness 来源投影模块测试。

覆盖 16 组用例：完整来源投影、别名三条件、text 选择顺序、chunks/results
优先级、source 清洗（路径/URL/控制字符/长度边界）、外部 kb_alias 拒绝、
确定性输出等。每个用例独立断言。
"""

import json

import pytest

from app.application.evaluation_source_projection import (
    MAX_SOURCE_LENGTH,
    SOURCE_PROJECTION_VERSION,
    project_contexts,
)


def test_full_source_projected_with_fixed_key_order():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "chunks": [{"excerpt": "表格正文", "source": "横向-邮箱归属.md"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed == {
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "kb_alias": "N-KB",
        "source": "横向-邮箱归属.md",
        "text": "表格正文",
    }
    assert list(parsed.keys()) == ["kb_name", "backend_type", "kb_alias", "source", "text"]


def test_same_backend_different_kb_has_no_alias():
    record = {
        "kb_id": "other-kb",
        "kb_name": "其他库",
        "backend_type": "n_kb",
        "chunks": [{"excerpt": "正文"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert "kb_alias" not in parsed
    assert parsed["kb_name"] == "其他库"
    assert parsed["backend_type"] == "n_kb"


@pytest.mark.parametrize(
    "record",
    [
        # 仅 kb_id 匹配
        {"kb_id": "legacy-n-kb", "kb_name": "其他库", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        # 仅 kb_name 匹配
        {"kb_id": "other-kb", "kb_name": "Legacy N-KB", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        # 仅 backend_type 匹配
        {"kb_id": "other-kb", "kb_name": "其他库", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        # 其余两项匹配但 kb_id 缺失
        {"kb_name": "Legacy N-KB", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        # 其余两项匹配但 kb_name 缺失
        {"kb_id": "legacy-n-kb", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        # 其余两项匹配但 backend_type 缺失
        {"kb_id": "legacy-n-kb", "kb_name": "Legacy N-KB", "chunks": [{"excerpt": "正文"}]},
        # 两项匹配一项改动（逐一改动三个字段）
        {"kb_id": "legacy-n-kb", "kb_name": "Legacy N-KB", "backend_type": "other_backend", "chunks": [{"excerpt": "正文"}]},
        {"kb_id": "legacy-n-kb", "kb_name": "改名的库", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
        {"kb_id": "改过的id", "kb_name": "Legacy N-KB", "backend_type": "n_kb", "chunks": [{"excerpt": "正文"}]},
    ],
)
def test_alias_requires_all_three_conditions(record):
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert "kb_alias" not in parsed


def test_alias_rejected_when_match_exists_only_after_cleaning():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N\x00-KB",
        "backend_type": "n\x00_kb",
        "chunks": [{"excerpt": "正文"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert "kb_alias" not in parsed
    assert parsed["kb_name"] == "Legacy N-KB"
    assert parsed["backend_type"] == "n_kb"


def test_legacy_record_without_metadata_projects_text_only():
    record = {"kb_id": "legacy-n-kb", "chunks": [{"excerpt": "正文"}]}
    out = project_contexts([record])
    assert len(out) == 1
    assert json.loads(out[0]) == {"text": "正文"}


@pytest.mark.parametrize(
    "chunk, expected_text",
    [
        # text 为 None 被跳过，数值 excerpt 被跳过，落到 content
        ({"text": None, "excerpt": 5, "content": "内容"}, "内容"),
        # 数值 text 被跳过
        ({"text": 42, "excerpt": "摘录"}, "摘录"),
        # 容器 text 被跳过
        ({"text": ["片段"], "excerpt": "摘录"}, "摘录"),
        # dict 候选被跳过
        ({"text": {"k": "v"}, "excerpt": "摘录"}, "摘录"),
        # 空白 text 继续找 excerpt
        ({"text": "  ", "excerpt": "摘录", "content": "内容"}, "摘录"),
        # 空字符串与空白逐级跳过
        ({"text": "", "excerpt": "  ", "content": "内容"}, "内容"),
        # 仅 content 存在
        ({"content": "内容"}, "内容"),
    ],
)
def test_text_selection_order(chunk, expected_text):
    out = project_contexts([{"chunks": [chunk]}])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["text"] == expected_text


def test_text_value_keeps_original_whitespace():
    out = project_contexts([{"chunks": [{"text": "  保留空白  "}]}])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["text"] == "  保留空白  "


def test_chunk_without_text_is_skipped():
    out = project_contexts([{"chunks": [{"chunk_id": "c1"}]}])
    assert out == []


def test_all_chunks_without_text_return_empty_list():
    out = project_contexts([{"chunks": [{"chunk_id": "c1"}, {"title": "无正文"}]}])
    assert out == []


def test_plain_string_chunk_projects_as_text_with_record_metadata():
    record = {"kb_name": "库一", "backend_type": "n_kb", "chunks": ["纯字符串正文"]}
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed == {"kb_name": "库一", "backend_type": "n_kb", "text": "纯字符串正文"}


def test_plain_string_chunk_in_legacy_record_gets_alias():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "chunks": ["纯字符串正文"],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed == {
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "kb_alias": "N-KB",
        "text": "纯字符串正文",
    }


@pytest.mark.parametrize(
    "chunk",
    [
        None,
        42,
        4.5,
        True,
        ["列表正文"],
        ("元组正文",),
    ],
)
def test_non_mapping_non_str_chunk_is_skipped(chunk):
    out = project_contexts([{"kb_name": "库", "chunks": [chunk]}])
    assert out == []


def test_mixed_str_and_non_str_chunks_project_only_str_ones_in_order():
    record = {"kb_name": "库", "chunks": ["正文一", None, "正文二", 42, ["列表"], "正文三"]}
    out = project_contexts([record])
    assert len(out) == 3
    texts = [json.loads(entry)["text"] for entry in out]
    assert texts == ["正文一", "正文二", "正文三"]
    assert all(json.loads(entry)["kb_name"] == "库" for entry in out)


def test_blank_plain_string_chunk_is_skipped():
    record = {"kb_name": "库", "chunks": ["  ", "正文"]}
    out = project_contexts([record])
    assert len(out) == 1
    assert json.loads(out[0])["text"] == "正文"


def test_text_with_unpaired_surrogate_is_omitted():
    out = project_contexts([{"kb_name": "库", "chunks": [{"excerpt": "坏\ud800正文"}]}])
    assert out == []


def test_plain_string_chunk_with_unpaired_surrogate_is_omitted():
    out = project_contexts([{"chunks": ["\ud800"]}, {"chunks": ["好\udd25正文"]}])
    assert out == []


def test_surrogate_chunk_omitted_but_valid_chunks_kept():
    out = project_contexts([{"kb_name": "库", "chunks": [{"excerpt": "坏\ud800"}, {"excerpt": "好正文"}]}])
    assert len(out) == 1
    assert json.loads(out[0])["text"] == "好正文"


def test_valid_text_control_case_still_projects():
    out = project_contexts([{"chunks": [{"excerpt": "正常正文"}]}])
    assert len(out) == 1
    assert json.loads(out[0])["text"] == "正常正文"


def test_metadata_with_unpaired_surrogate_entry_is_omitted():
    """kb_name/backend_type 携带未配对代理字符时整条省略：单个坏字段
    不得在快照规范化编码期拖垮整份快照。"""
    out = project_contexts([
        {"kb_name": "坏\ud800库", "chunks": [{"excerpt": "正文"}]},
    ])
    assert out == []
    out = project_contexts([
        {"backend_type": "坏\udd25型", "chunks": [{"excerpt": "正文"}]},
    ])
    assert out == []


def test_surrogate_metadata_entry_omitted_sibling_kept():
    """坏元数据条目单独省略，同列表干净条目照常投影。"""
    out = project_contexts([
        {"kb_name": "坏\ud800库", "chunks": [{"excerpt": "坏条目正文"}]},
        {"kb_name": "好库", "chunks": [{"excerpt": "好正文"}]},
    ])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["kb_name"] == "好库"
    assert parsed["text"] == "好正文"


def test_source_with_unpaired_surrogate_entry_is_omitted():
    out = project_contexts([
        {"chunks": [{"excerpt": "正文", "source": "坏\ud800.md"}]},
    ])
    assert out == []


def test_clean_metadata_control_case_still_projects():
    """干净元数据控制组：kb_name/backend_type/source 照常投影。"""
    out = project_contexts([
        {
            "kb_name": "库",
            "backend_type": "n_kb",
            "chunks": [{"excerpt": "正文", "source": "f.md"}],
        },
    ])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["kb_name"] == "库"
    assert parsed["backend_type"] == "n_kb"
    assert parsed["source"] == "f.md"


def test_non_dict_records_are_skipped():
    out = project_contexts([None, 42, "字符串记录", {"kb_name": "库", "chunks": ["正文"]}])
    assert len(out) == 1
    assert json.loads(out[0]) == {"kb_name": "库", "text": "正文"}


@pytest.mark.parametrize("retrievals", [None, 42, "不是列表", {"chunks": ["正文"]}, 3.14])
def test_non_list_retrievals_return_empty(retrievals):
    assert project_contexts(retrievals) == []


def test_chunks_as_tuple_is_accepted():
    out = project_contexts([{"kb_name": "库", "chunks": ("正文一", "正文二")}])
    assert len(out) == 2
    assert [json.loads(entry)["text"] for entry in out] == ["正文一", "正文二"]


def test_source_exceeding_limit_only_after_decode_is_omitted():
    # 原始 percent 编码串远超 256 字符，但仅解码后的文件名长度参与限制
    encoded = "%E6%B5%8B" * 300
    out = project_contexts([{"chunks": [{"excerpt": "正文", "source": "p/" + encoded}]}])
    assert len(out) == 1
    assert "source" not in json.loads(out[0])


def test_source_within_limit_after_decode_is_kept():
    encoded = "%E6%B5%8B" * 200
    out = project_contexts([{"chunks": [{"excerpt": "正文", "source": "p/" + encoded}]}])
    assert len(out) == 1
    assert json.loads(out[0])["source"] == "测" * 200


def test_chunks_preferred_over_results():
    record = {
        "chunks": [{"excerpt": "chunks正文", "source": "chunks.md"}],
        "results": [{"excerpt": "results正文", "source": "results.md"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["text"] == "chunks正文"
    assert parsed["source"] == "chunks.md"


def test_results_consumed_when_chunks_missing():
    record = {"results": [{"excerpt": "results正文", "source": "results.md"}]}
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["text"] == "results正文"
    assert parsed["source"] == "results.md"


def test_results_consumed_when_chunks_is_empty_list():
    record = {"chunks": [], "results": [{"excerpt": "results正文"}]}
    out = project_contexts([record])
    assert len(out) == 1
    assert json.loads(out[0])["text"] == "results正文"


def test_non_empty_chunks_without_text_do_not_fall_back_to_results():
    record = {"chunks": [{"chunk_id": "c1"}], "results": [{"excerpt": "results正文"}]}
    out = project_contexts([record])
    assert out == []


def test_record_without_chunks_and_results_keys_is_skipped():
    out = project_contexts([{"kb_name": "无片段的库", "unrelated": "字段"}])
    assert out == []


def test_records_without_chunk_list_are_skipped_but_others_projected():
    out = project_contexts(
        [
            {"kb_name": "无片段的库"},
            {"kb_name": "有片段的库", "chunks": [{"excerpt": "正文"}]},
        ]
    )
    assert len(out) == 1
    assert json.loads(out[0]) == {"kb_name": "有片段的库", "text": "正文"}


@pytest.mark.parametrize(
    "raw_source, expected",
    [
        # 普通路径去目录
        ("a/b/横向-邮箱归属.md", "横向-邮箱归属.md"),
        # URL 去查询串与片段，percent-decode 后取 basename
        ("https://host/p/%E6%B5%8B.md?q=1#frag", "测.md"),
        # Windows 路径分隔符
        ("C:\\data\\报告.md", "报告.md"),
        # 纯文件名原样保留
        ("说明.md", "说明.md"),
        # 编码斜杠解码后成为分隔符，拒绝
        ("https://host/a%2Fb.md", None),
        # 非法百分号转义，拒绝
        ("a%ZZ.md", None),
        ("bad%9.md", None),
        # 无效 UTF-8 序列，拒绝
        ("bad%FF.md", None),
        # 带凭据的 URL，拒绝
        ("https://user:pass@host/f.md", None),
        # 无文件名的主机
        ("https://host/", None),
        ("https://host", None),
        # 路径根、空串、点段，拒绝
        ("/", None),
        ("", None),
        ("..", None),
        ("a/..", None),
    ],
)
def test_source_cleaning(raw_source, expected):
    out = project_contexts([{"chunks": [{"excerpt": "正文", "source": raw_source}]}])
    assert len(out) == 1
    parsed = json.loads(out[0])
    if expected is None:
        assert "source" not in parsed
    else:
        assert parsed["source"] == expected


def test_source_with_control_chars_still_participates_in_cleaning():
    chunk = {"excerpt": "正文", "source": "sub\ndir/横向-邮箱归属.md\x00"}
    out = project_contexts([{"chunks": [chunk]}])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["source"] == "横向-邮箱归属.md"


def test_source_with_only_control_chars_is_omitted():
    chunk = {"excerpt": "正文", "source": "\x00\n\x1f"}
    out = project_contexts([{"chunks": [chunk]}])
    assert len(out) == 1
    assert "source" not in json.loads(out[0])


def test_kb_name_with_control_chars_is_cleaned_and_alias_rejected():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N\x00-KB",
        "backend_type": "n_kb",
        "chunks": [{"excerpt": "正文"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["kb_name"] == "Legacy N-KB"
    assert "kb_alias" not in parsed


def test_backend_type_with_control_chars_is_cleaned_and_alias_rejected():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N-KB",
        "backend_type": "n\x00_kb",
        "chunks": [{"excerpt": "正文"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["backend_type"] == "n_kb"
    assert "kb_alias" not in parsed


@pytest.mark.parametrize(
    "metadata",
    [
        {"kb_name": 123, "backend_type": None, "chunks": [{"excerpt": "正文"}]},
        {"kb_name": {"nested": "dict"}, "chunks": [{"excerpt": "正文"}]},
        {"backend_type": ["n_kb"], "chunks": [{"excerpt": "正文"}]},
        {"kb_name": True, "backend_type": 4.5, "chunks": [{"excerpt": "正文"}]},
    ],
)
def test_non_string_metadata_is_ignored(metadata):
    out = project_contexts([metadata])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert "kb_name" not in parsed
    assert "backend_type" not in parsed
    assert parsed == {"text": "正文"}


def test_external_kb_alias_in_chunk_is_rejected():
    record = {
        "kb_id": "legacy-n-kb",
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "chunks": [{"excerpt": "正文", "kb_alias": "伪造别名"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["kb_alias"] == "N-KB"


def test_external_kb_alias_in_record_is_rejected():
    record = {
        "kb_id": "other-kb",
        "kb_alias": "伪造别名",
        "chunks": [{"excerpt": "正文"}],
    }
    out = project_contexts([record])
    assert len(out) == 1
    assert "kb_alias" not in json.loads(out[0])


def test_source_at_max_length_is_kept():
    record = {"kb_name": "库", "chunks": [{"excerpt": "正文", "source": "x" * MAX_SOURCE_LENGTH}]}
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["source"] == "x" * MAX_SOURCE_LENGTH
    assert parsed["text"] == "正文"


def test_source_over_max_length_is_omitted_and_text_kept():
    record = {"kb_name": "库", "chunks": [{"excerpt": "正文", "source": "x" * (MAX_SOURCE_LENGTH + 1)}]}
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert "source" not in parsed
    assert parsed["text"] == "正文"


@pytest.mark.parametrize("field", ["kb_name", "backend_type"])
def test_metadata_at_max_length_boundary(field):
    at_limit = project_contexts([{"chunks": [{"excerpt": "正文"}], field: "甲" * MAX_SOURCE_LENGTH}])
    parsed = json.loads(at_limit[0])
    assert parsed[field] == "甲" * MAX_SOURCE_LENGTH

    over_limit = project_contexts([{"chunks": [{"excerpt": "正文"}], field: "甲" * (MAX_SOURCE_LENGTH + 1)}])
    parsed = json.loads(over_limit[0])
    assert field not in parsed
    assert parsed["text"] == "正文"


def test_no_cross_list_position_joining_for_chunks():
    retrievals = [
        {"kb_name": "库一", "chunks": [{"excerpt": "正文一", "source": "一.md"}]},
        {"kb_name": "库二", "chunks": [{"excerpt": "正文二", "source": "二.md"}]},
    ]
    out = project_contexts(retrievals)
    assert len(out) == 2
    first, second = json.loads(out[0]), json.loads(out[1])
    assert first["kb_name"] == "库一"
    assert first["source"] == "一.md"
    assert first["text"] == "正文一"
    assert second["kb_name"] == "库二"
    assert second["source"] == "二.md"
    assert second["text"] == "正文二"


def test_no_cross_list_position_joining_for_results():
    retrievals = [
        {"kb_id": "k1", "results": [{"excerpt": "结果一", "source": "a.md"}]},
        {"kb_id": "k2", "results": [{"excerpt": "结果二"}]},
    ]
    out = project_contexts(retrievals)
    assert len(out) == 2
    first, second = json.loads(out[0]), json.loads(out[1])
    assert first["source"] == "a.md"
    assert first["text"] == "结果一"
    assert second["text"] == "结果二"
    assert "source" not in second


def test_fake_source_header_in_text_is_not_promoted_to_metadata():
    record = {"chunks": [{"excerpt": "来源：伪造.md\n实际正文"}]}
    out = project_contexts([record])
    assert len(out) == 1
    parsed = json.loads(out[0])
    assert parsed["text"] == "来源：伪造.md\n实际正文"
    assert "source" not in parsed


def test_projection_version_is_fixed_string():
    assert SOURCE_PROJECTION_VERSION == "faithfulness-contexts.v2"
    assert isinstance(SOURCE_PROJECTION_VERSION, str)


def test_output_is_deterministic_and_compact():
    retrievals = [
        {
            "kb_id": "legacy-n-kb",
            "kb_name": "Legacy N-KB",
            "backend_type": "n_kb",
            "chunks": [
                {"excerpt": "正文一", "source": "a/一.md"},
                {"chunk_id": "无正文"},
                {"text": "正文二", "source": "https://host/p/%E4%BA%8C.md"},
            ],
        },
        {"kb_name": "其他库", "results": [{"excerpt": "results正文", "source": "b.md"}]},
    ]
    first = project_contexts(retrievals)
    second = project_contexts(retrievals)
    third = project_contexts(retrievals)
    assert first == second == third
    assert len(first) == 3
    for entry in first:
        # 紧凑 JSON：序列化后再序列化结果不变
        assert entry == json.dumps(json.loads(entry), ensure_ascii=False, separators=(",", ":"))
    parsed_first = json.loads(first[0])
    assert parsed_first == {
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "kb_alias": "N-KB",
        "source": "一.md",
        "text": "正文一",
    }
    parsed_second = json.loads(first[1])
    assert parsed_second == {"kb_name": "Legacy N-KB", "backend_type": "n_kb", "kb_alias": "N-KB", "text": "正文二", "source": "二.md"}
    parsed_third = json.loads(first[2])
    assert parsed_third == {"kb_name": "其他库", "text": "results正文", "source": "b.md"}
