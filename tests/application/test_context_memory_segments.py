"""记忆分段输出通道测试（run_context 来源层，plan T3）。

锁定分段形状：segments_out 为 list[MemorySegment]，每段含
offset/length（按 Unicode 码点计，len(str)，指向最终注入文本中的
事实正文）与 digest（正文 UTF-8 SHA-256 前 16 位十六进制）；总数即
len(segments)。空列表表示无可靠分段（上层整段舍弃）。

覆盖面：
1. Mem0Adapter._search_backend 事实正文边界（排除标题/列表符/说明）。
2. 预置已完成未消费缓存：首次、命中（不二次检索）、同 query 并发
   不同结果、超时、失败；开关前后文本字节与请求次数逐次比对。
3. 分段不可分离（整段包装）时 segments 为空，上层整段舍弃。
4. manager.prefetch_all 多 provider 拼接时分段同步平移，每段独立、
   不合并跨 provider 文本；分段切片与注入文本逐字节对应。
5. RuntimeMemoryService.read_external_if_allowed：deny/外部缺失时
   返回 "" 且 segments 空；allow 时原字符串逐字节不变并透传容器。
6. 不支持旁路的旧 provider 按原签名调用，非空且缺映射不能判 empty。
"""
import hashlib
import threading
import time

from app.application.external_memory_manager import (
    ExternalMemoryManager,
    MemorySegment,
)
from app.application.runtime_memory_service import RuntimeMemoryService
from app.infrastructure.memory.external.mem0 import Mem0Adapter

_MEM0_SEARCH_URL = ("POST", "https://api.mem0.ai/v3/memories/search/")
# 探测 provider.prefetch 是否收到 segments_out 关键字的哨兵
_SEG_UNSET = object()


class FakeHttpClient:
    def __init__(self):
        self.calls = []
        self.responses = {}

    def post(self, url, *, json=None, headers=None):
        self.calls.append(("POST", url, json, headers))
        return self.responses.get(("POST", url), {})


def make_adapter(results):
    http = FakeHttpClient()
    http.responses[_MEM0_SEARCH_URL] = {
        "results": [{"memory": m} for m in results],
    }
    adapter = Mem0Adapter(
        http_client=http,
        config={"api_key": "sk-x", "user_id": "u1", "agent_id": "a1"},
    )
    adapter.initialize(session_id="s1", project_root=".")
    return adapter, http


def digest_of(fact: str) -> str:
    return hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16]


class StubSegmentProvider:
    """支持分段旁路的测试桩 provider：文本/分段构造镜像 mem0 适配器。

    fill_segments=False 模拟分段不可分离（整段包装）的 provider：
    返回非空文本但从不填充 segments_out。
    """

    def __init__(self, name, facts, *, fill_segments=True):
        self._name = name
        self._facts = list(facts)
        self._fill = fill_segments
        self.prefetch_calls = []
        header = f"## {name} Memory\n"
        self.text = header + "\n".join(f"- {f}" for f in self._facts)
        self.segments = []
        offset = len(header)
        for fact in self._facts:
            self.segments.append(MemorySegment(
                offset=offset + 2,
                length=len(fact),
                digest=digest_of(fact),
            ))
            offset += len(fact) + 3  # "- " 前缀 + 行间换行

    @property
    def name(self):
        return self._name

    def is_available(self):
        return True

    def initialize(self, session_id, **kwargs):
        return None

    def get_tool_schemas(self):
        return []

    def shutdown(self):
        return None

    def prefetch(self, query, *, session_id, segments_out=_SEG_UNSET):
        self.prefetch_calls.append(segments_out)
        if segments_out is not _SEG_UNSET and self._fill and self._facts:
            segments_out.clear()
            segments_out.extend(self.segments)
        return self.text if self._facts else ""


class LegacyProvider:
    """不支持分段旁路的旧签名 provider（builtin/honcho 等历史形态）。"""

    def __init__(self, name, text):
        self._name = name
        self.text = text

    @property
    def name(self):
        return self._name

    def is_available(self):
        return True

    def initialize(self, session_id, **kwargs):
        return None

    def get_tool_schemas(self):
        return []

    def shutdown(self):
        return None

    def prefetch(self, query, *, session_id):
        return self.text


class RecordingManager:
    """记录 prefetch_all 调用参数的桩 manager（RuntimeMemoryService 用）。"""

    def __init__(self, text="<memory-context>stub</memory-context>"):
        self.text = text
        self.calls = []

    def prefetch_all(self, query, *, session_id, enabled_override=None, **kwargs):
        self.calls.append({
            "query": query,
            "session_id": session_id,
            "enabled_override": enabled_override,
            **kwargs,
        })
        return self.text


# ---------------------------------------------------------------------------
# 1. Mem0 事实正文边界
# ---------------------------------------------------------------------------

def test_mem0_segments_map_to_fact_lines():
    facts = ["likes spicy food", "lives in Beijing"]
    adapter, _http = make_adapter(facts)
    segs = []
    text = adapter.prefetch("q", session_id="s1", segments_out=segs)
    assert text.startswith("## Mem0 Memory\n")
    assert len(segs) == len(facts)  # 总数 = 事实行数
    for seg, fact in zip(segs, facts):
        assert isinstance(seg, MemorySegment)
        # 切片还原事实正文：排除标题、列表符与说明
        assert text[seg.offset:seg.offset + seg.length] == fact
        assert seg.length == len(fact)
        assert seg.digest == digest_of(fact)
        # 紧邻前缀是列表符 "- "
        assert text[seg.offset - 2:seg.offset] == "- "
    # 无分段落在标题行上
    for seg in segs:
        assert seg.offset >= len("## Mem0 Memory\n")


def test_mem0_segments_use_codepoint_offsets_for_cjk():
    facts = ["喜欢樱桃", "likes cherries"]
    adapter, _http = make_adapter(facts)
    segs = []
    text = adapter.prefetch("q", session_id="s1", segments_out=segs)
    assert len(segs) == 2
    assert text[segs[0].offset:segs[0].offset + segs[0].length] == "喜欢樱桃"
    # 码点计长：中文字符按 len(str) 计，不按 UTF-8 字节
    assert segs[0].length == 4
    assert segs[0].digest == digest_of("喜欢樱桃")


def test_mem0_prefetch_without_segments_keyword_unchanged():
    # 不传 segments_out 时沿用原行为（既有调用方不受影响）
    adapter, http = make_adapter(["fact1"])
    text = adapter.prefetch("q", session_id="s1")
    assert "fact1" in text
    assert len(http.calls) == 1


# ---------------------------------------------------------------------------
# 2. 缓存生命周期：首次/命中/并发/超时/失败，开关前后逐次比对
# ---------------------------------------------------------------------------

def _preset_cache(adapter, text, segments):
    """预置已完成未消费缓存（成对的文本与分段）。"""
    adapter._prefetch_query = "q"
    adapter._prefetch_result = text
    adapter._prefetch_segments = tuple(segments)
    adapter._prefetch_done = True
    adapter._prefetch_failed = False


def test_prefetch_hit_consumes_cache_without_second_search():
    adapter, http = make_adapter(["fact1"])
    first_segs = []
    first_text = adapter.prefetch("q", session_id="s1", segments_out=first_segs)
    assert len(first_segs) == 1
    # 重新预置同一份已完成未消费缓存
    _preset_cache(adapter, first_text, first_segs)
    calls_before = len(http.calls)
    segs = []
    text = adapter.prefetch("q", session_id="s1", segments_out=segs)
    # 命中不得二次检索
    assert len(http.calls) == calls_before
    # 文本与分段来自同一份预取结果，逐字节一致
    assert text == first_text
    assert [(s.offset, s.length, s.digest) for s in segs] == [
        (s.offset, s.length, s.digest) for s in first_segs
    ]


def test_prefetch_cached_result_without_segments_marks_unknown():
    adapter, http = make_adapter(["fact1"])
    text = adapter.prefetch("q", session_id="s1")
    # 预置无分段的已完成缓存（早于分段能力写入的缓存）
    _preset_cache(adapter, text, ())
    calls_before = len(http.calls)
    segs = ["stale"]
    text2 = adapter.prefetch("q", session_id="s1", segments_out=segs)
    assert text2 == text  # 文本不变
    assert segs == []  # 无可靠分段 -> 空列表（上层整段舍弃）
    assert len(http.calls) == calls_before


def test_prefetch_first_call_matches_switch_off_bytes_and_calls():
    segs = []
    adapter_on, http_on = make_adapter(["fact1", "fact2"])
    text_on = adapter_on.prefetch("q", session_id="s1", segments_out=segs)
    adapter_off, http_off = make_adapter(["fact1", "fact2"])
    text_off = adapter_off.prefetch("q", session_id="s1")
    assert text_on == text_off  # 文本字节一致
    assert len(http_on.calls) == len(http_off.calls)


def test_prefetch_timeout_matches_switch_off(monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.memory.external.mem0._PREFETCH_WAIT_SECS", 0.05,
    )
    started = threading.Event()

    def slow_post(url, *, json=None, headers=None):
        http.calls.append(("POST", url, json, headers))
        started.set()
        time.sleep(0.2)
        return {"results": [{"memory": "late fact"}]}

    results = {}
    for collect in (True, False):
        adapter, http = make_adapter([])
        http.post = slow_post
        segs = [] if collect else None
        text = adapter.prefetch("q", session_id="s1", segments_out=segs)
        assert text == ""
        if collect:
            assert segs == []
        # 等后台线程结束后统计请求次数，保证确定性
        started.wait(1.0)
        adapter._prefetch_thread.join(2.0)
        results[collect] = (text, len(http.calls))
    assert results[True] == results[False]
    assert results[True][1] == 1


def test_prefetch_backend_failure_matches_switch_off():
    def failing_post(url, *, json=None, headers=None):
        raise RuntimeError("network down")

    results = {}
    for collect in (True, False):
        adapter, http = make_adapter([])
        http.post = failing_post
        segs = [] if collect else None
        text = adapter.prefetch("q", session_id="s1", segments_out=segs)
        assert text == ""
        if collect:
            assert segs == []
        adapter._prefetch_thread.join(2.0)
        results[collect] = (text, len(http.calls))
    assert results[True] == results[False]


def test_concurrent_same_query_different_results_keep_pairs_consistent():
    adapter, http = make_adapter([])
    queue = [
        {"results": [{"memory": "fact-one"}]},
        {"results": [{"memory": "fact-two"}]},
    ]
    queue_lock = threading.Lock()

    def popping_post(url, *, json=None, headers=None):
        with queue_lock:
            if queue:
                return queue.pop(0)
            return {"results": [{"memory": "fact-extra"}]}

    http.post = popping_post
    out1, out2 = [], []

    def run(out):
        segs = []
        text = adapter.prefetch("q", session_id="s1", segments_out=segs)
        out.append((text, segs))

    t1 = threading.Thread(target=run, args=(out1,))
    t2 = threading.Thread(target=run, args=(out2,))
    t1.start()
    t2.start()
    t1.join(5.0)
    t2.join(5.0)
    (text1, segs1), (text2, segs2) = out1[0], out2[0]
    # 不串缓存：两次调用不会拿到同一份文本（缓存只被消费一次）
    assert text1 != text2
    for text, segs in ((text1, segs1), (text2, segs2)):
        if not text:
            # 既有语义：缓存竞争落败且等待截止时返回空，分段同样为空
            assert segs == []
            continue
        assert len(segs) == 1  # 文本与分段成对来自同一次预取
        fact = text[segs[0].offset:segs[0].offset + segs[0].length]
        assert fact in ("fact-one", "fact-two")
        assert text[segs[0].offset - 2:segs[0].offset] == "- "
        assert segs[0].digest == digest_of(fact)


# ---------------------------------------------------------------------------
# 3/4/6. manager 拼接平移与旧 provider 兼容
# ---------------------------------------------------------------------------

def _make_manager(providers):
    manager = ExternalMemoryManager()
    for provider in providers:
        manager.add_provider(provider)
    return manager


def test_manager_shifts_segments_across_providers_and_wrappers():
    # slot 模型：builtin slot + 至多一个 external-query provider
    p1 = StubSegmentProvider("builtin", ["alpha fact one", "alpha fact two"])
    p2 = StubSegmentProvider("alpha", ["beta fact"])
    manager = _make_manager([p1, p2])
    override = ["builtin", "alpha"]
    segs = []
    text = manager.prefetch_all(
        "q", session_id="s1", enabled_override=override, segments_out=segs,
    )
    text_off = manager.prefetch_all("q", session_id="s1", enabled_override=override)
    assert text == text_off  # 开关前后文本字节一致
    assert text.startswith("<memory-context>\n")
    assert len(segs) == 3  # 每段独立，不合并跨 provider 文本
    for seg, fact in zip(segs, ["alpha fact one", "alpha fact two", "beta fact"]):
        assert text[seg.offset:seg.offset + seg.length] == fact
        assert seg.digest == digest_of(fact)
    # 分段不落在包装/头部/说明文本上
    for seg in segs:
        assert not text[seg.offset:seg.offset + seg.length].startswith("<")
        assert "memory-context" not in text[seg.offset:seg.offset + seg.length]


def test_manager_supports_provider_receives_segments_keyword():
    provider = StubSegmentProvider("alpha", ["fact"])
    manager = _make_manager([provider])
    segs = []
    manager.prefetch_all(
        "q", session_id="s1", enabled_override=["alpha"], segments_out=segs,
    )
    assert provider.prefetch_calls[0] is not _SEG_UNSET  # 收到分段关键字


def test_manager_without_segments_keyword_does_not_pass_it():
    provider = StubSegmentProvider("alpha", ["fact"])
    manager = _make_manager([provider])
    manager.prefetch_all("q", session_id="s1", enabled_override=["alpha"])
    assert provider.prefetch_calls[0] is _SEG_UNSET


def test_manager_discards_whole_block_segments_when_inseparable():
    # 分段不可分离（整段包装）：非空文本 + 空分段 -> 上层整段舍弃
    provider = StubSegmentProvider("blob", ["packed fact"], fill_segments=False)
    manager = _make_manager([provider])
    segs = ["stale"]
    text = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["blob"], segments_out=segs,
    )
    assert "packed fact" in text  # 文本照常注入
    assert segs == []


def test_manager_legacy_provider_keeps_signature_and_text():
    legacy = LegacyProvider("legacy", "legacy memory body")
    manager = _make_manager([legacy])
    segs = ["stale"]
    text = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["legacy"], segments_out=segs,
    )
    text_off = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["legacy"],
    )
    assert text == text_off  # 旧 provider 文本字节一致
    assert "legacy memory body" in text  # 非空且缺映射不能判 empty
    assert segs == []


def test_manager_mixed_legacy_and_segment_providers():
    legacy = LegacyProvider("builtin", "legacy body")
    modern = StubSegmentProvider("mem0", ["modern fact"])
    manager = _make_manager([legacy, modern])
    segs = []
    text = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["builtin", "mem0"],
        segments_out=segs,
    )
    text_off = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["builtin", "mem0"],
    )
    assert text == text_off
    assert len(segs) == 1  # 只有支持旁路的 provider 产出分段
    assert text[segs[0].offset:segs[0].offset + segs[0].length] == "modern fact"


def test_manager_scenario_bound_provider_segments_shifted():
    bound = StubSegmentProvider("eval-b", ["bound fact"])
    manager = ExternalMemoryManager()
    manager.set_binding_resolver(
        lambda sid, alias: bound if alias == "eval-a" else None,
    )
    segs = []
    text = manager.prefetch_all(
        "q", session_id="s1", enabled_override=["eval-a"], segments_out=segs,
    )
    assert "scenario:eval-a" in text
    assert len(segs) == 1
    assert text[segs[0].offset:segs[0].offset + segs[0].length] == "bound fact"
    assert segs[0].digest == digest_of("bound fact")


def test_manager_no_enabled_providers_returns_empty_and_clears_segments():
    manager = _make_manager([StubSegmentProvider("alpha", ["fact"])])
    segs = ["stale"]
    text = manager.prefetch_all("q", session_id="s1", segments_out=segs)
    assert text == ""  # 默认仅启用 builtin，alpha 被跳过
    assert segs == []


# ---------------------------------------------------------------------------
# 5. RuntimeMemoryService 权限语义与透传
# ---------------------------------------------------------------------------

def test_service_allow_passes_same_list_and_keeps_bytes():
    manager = RecordingManager()
    service = RuntimeMemoryService(
        memory_store=None,
        external_memory_manager=manager,
        enabled_slots=("mem0",),
    )
    segs = []
    text = service.read_external_if_allowed(
        "q", session_id="s1", segments_out=segs,
    )
    assert manager.calls[0]["segments_out"] is segs  # 透传同一容器
    text_off = service.read_external_if_allowed("q", session_id="s1")
    assert "segments_out" not in manager.calls[1]  # 关闭时不传新增关键字
    assert text == text_off  # 原字符串逐字节不变


def test_service_deny_returns_empty_and_clears_segments():
    manager = RecordingManager()
    service = RuntimeMemoryService(
        memory_store=None,
        external_memory_manager=manager,
        enabled_slots=(),
    )
    segs = ["stale"]
    text = service.read_external_if_allowed(
        "q", session_id="s1", segments_out=segs,
    )
    assert text == ""
    assert segs == []
    assert manager.calls == []  # deny 时不触达 manager


def test_service_missing_external_returns_empty_and_clears_segments():
    service = RuntimeMemoryService(
        memory_store=None,
        external_memory_manager=None,
        enabled_slots=("mem0",),
    )
    segs = ["stale"]
    text = service.read_external_if_allowed(
        "q", session_id="s1", segments_out=segs,
    )
    assert text == ""
    assert segs == []
