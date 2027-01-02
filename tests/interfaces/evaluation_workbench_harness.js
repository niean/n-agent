// 评估器管理视图 harness（Task 11/spec 4.2-4.3）。
// Part A：management-api.js evaluations 对象新增 5 个评估器管理方法与
// 端点契约（list/get/create/usage/capabilities）。
// Part B：evaluation.js evaluators/capabilities 子视图生命周期——评估器
// 列表/过滤 + 能力目录独立顶导视图/详情 modal/复制新建（能力目录生成 + 新版本号强制 + 自动使用
// 默认关闭）/expected_revision CAS 启停/409 保留输入提示刷新/同指标多
// 版本启用提示/迟到响应废弃/安全渲染（textContent，无 script 元素）。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let activeElement = null;
// Part L 深链场景的连接判定根（T3 同款：沿 parentElement 链到根与
// connectedBody 比较）。仅在 Part L 与 Part F/G8 实验详情页用例内赋值启用；
// 其余场景 root 不挂入 connectedBody，isConnected 恒 false，既有断链行为不变。
let connectedBody = null;
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.handlers = {};
    this.attributes = {};
    this.classList = {
      contains: () => true,
      add: (...names) => { this.classAdds = (this.classAdds || []).concat(names); },
      remove: (...names) => {
        this.classAdds = (this.classAdds || []).filter(name => !names.includes(name));
      },
      // 详情页轮询/弹窗离场判定依赖 toggle（navigation applySidebarExpanded）
      toggle: (name, force) => {
        const next = force === undefined ? !this.classList.contains(name) : !!force;
        if (next) this.classList.add(name); else this.classList.remove(name);
        return next;
      },
    };
  }
  // 连接判定沿 parentElement 链走到根，根为 connectedBody 视为已连接；
  // 仅 Part L 深链场景启用，模拟页面容器离场（见 connectedBody 声明处注释）
  get isConnected() {
    if (!connectedBody) return false;
    let n = this;
    while (n.parentElement) n = n.parentElement;
    return n === connectedBody;
  }
  // 表单控件取值：select 未显式赋值时回落首个 option（发起实验弹窗的
  // 数据集下拉依赖此语义），其余标签回落空串
  set value(v) { this._value = String(v); }
  get value() {
    return this._value
      || (this.tag === 'select' && this.children.length ? this.children[0].value : '');
  }
  // textContent 赋值不清空子节点的 parentElement 反链，与
  // evaluation_executions_harness.js 的同名义桩（赋值时置 undefined）为
  // 有意分歧：本文件 A-K 靠 isConnected 恒 false 隔离，Part L 的连接
  // 判定只依赖 parentElement 链可达 connectedBody，不依赖清空语义
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return (this.text || '') + this.children.map(n => n.textContent).join(''); }
  appendChild(node) { this.children.push(node); node.parentElement = this; return node; }
  append(...nodes) { nodes.forEach(node => this.appendChild(node)); }
  // 截断提示等场景使用；harness 不校验插入位置，退化为 append
  insertBefore(node) { return this.appendChild(node); }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  querySelector() { return find(this, node => node.type === 'submit'); }
  remove() { if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(n => n !== this); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  // 最小焦点桩：记录焦点节点，供 S8 焦点恢复合同验证
  focus() { this.focused = true; activeElement = this; }
}
function getActiveElement() { return activeElement; }
function find(rootEl, predicate) {
  if (predicate(rootEl)) return rootEl;
  for (const child of rootEl.children) { const result = find(child, predicate); if (result) return result; }
}
function findAll(rootEl, predicate, out) {
  out = out || [];
  if (predicate(rootEl)) out.push(rootEl);
  for (const child of rootEl.children) findAll(child, predicate, out);
  return out;
}

// ---------------------------------------------------------------------------
// Part A：management-api.js 评估器管理方法与端点契约
// ---------------------------------------------------------------------------
const fetchCalls = [];
const apiContext = {
  fetch: (url, options) => {
    fetchCalls.push({ url: url, options: options || {} });
    return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
  },
  FormData: function FormData() { this.append = () => {}; },
};
apiContext.window = apiContext;
vm.runInNewContext(fs.readFileSync('app/interfaces/http/static/management-api.js', 'utf8'), apiContext);
const evaluationsApi = apiContext.NAGENT.api.evaluations;
for (const method of ['listEvaluators', 'getEvaluator', 'createEvaluator', 'setEvaluatorUsage', 'getCapabilities']) {
  assert.equal(typeof evaluationsApi[method], 'function', 'evaluations API 缺少方法: ' + method);
}
(async () => {
  await evaluationsApi.listEvaluators({ target_kind: 'agent_run', method: 'llm_judge', limit: 10, cursor: 'abc' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/evaluators?target_kind=agent_run&method=llm_judge&limit=10&cursor=abc');
  await evaluationsApi.getEvaluator('kb.recall_at_5', 'v1');
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/evaluators/kb.recall_at_5/v1');
  await evaluationsApi.createEvaluator({ definition_id: 'x' });
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/evaluators');
  assert.equal(fetchCalls.at(-1).options.method, 'POST');
  await evaluationsApi.setEvaluatorUsage('kb.recall_at_5', 'v1', { online_enabled: true, expected_revision: 3 });
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/evaluators/kb.recall_at_5/v1/usage');
  assert.equal(fetchCalls.at(-1).options.method, 'PATCH');
  assert.deepEqual(JSON.parse(fetchCalls.at(-1).options.body), { online_enabled: true, expected_revision: 3 });
  await evaluationsApi.getCapabilities();
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/evaluators/capabilities');
  await evaluationsApi.listSessionScores({ created_from: '2026-11-19T00:00:00Z', cursor: 'c1' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/session-scores?created_from=2026-11-19T00%3A00%3A00Z&cursor=c1');

  // Part A2（Task 12/spec 4.4）：人工标注 API——队列/上下文/提交端点契约
  for (const method of ['listAnnotations', 'getAnnotation', 'submitAnnotation']) {
    assert.equal(typeof evaluationsApi[method], 'function', 'evaluations API 缺少标注方法: ' + method);
  }
  await evaluationsApi.listAnnotations({ state: 'pending', reason: 'disputed', limit: 10, cursor: 'c1', threshold: '0.6' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/annotations?state=pending&reason=disputed&limit=10&cursor=c1&threshold=0.6');
  await evaluationsApi.getAnnotation('res-1');
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/annotations/res-1');
  await evaluationsApi.submitAnnotation('res-1', { value: 0.42, request_key: 'k-1', expected_revision: 0 });
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/annotations/res-1');
  assert.equal(fetchCalls.at(-1).options.method, 'POST');
  assert.deepEqual(JSON.parse(fetchCalls.at(-1).options.body),
    { value: 0.42, request_key: 'k-1', expected_revision: 0 });

  // Part A3（Task 13/spec 4.5-4.6）：概览分析 + 只读实验对比端点契约，
  // 以及错误正文挂载（422 incomparable_experiments 携带 diff_dimensions）
  for (const method of ['getAnalytics', 'compareExperiments']) {
    assert.equal(typeof evaluationsApi[method], 'function', 'evaluations API 缺少方法: ' + method);
  }
  await evaluationsApi.getAnalytics({
    created_from: '2026-11-01T00:00:00+00:00', target_kind: 'agent_run',
    definition_id: 'kb.recall_at_5', definition_version: 'v1',
    provenance: 'automatic', status: 'value',
  });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/analytics?created_from=2026-11-01T00%3A00%3A00%2B00%3A00'
    + '&target_kind=agent_run&definition_id=kb.recall_at_5&definition_version=v1'
    + '&provenance=automatic&status=value');
  await evaluationsApi.compareExperiments({ candidate_id: 'a', baseline_id: 'b', policy: { schema_version: '1' } });
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/experiments/compare');
  assert.equal(fetchCalls.at(-1).options.method, 'POST');
  assert.deepEqual(JSON.parse(fetchCalls.at(-1).options.body),
    { candidate_id: 'a', baseline_id: 'b', policy: { schema_version: '1' } });
  {
    const originalFetch = apiContext.fetch;
    apiContext.fetch = async () => ({
      ok: false, status: 422,
      json: async () => ({ error: { code: 'incomparable_experiments', diff_dimensions: { dataset_id: true } } }),
    });
    const thrown = await evaluationsApi
      .compareExperiments({ candidate_id: 'a', baseline_id: 'b' })
      .then(() => null, err => err);
    apiContext.fetch = originalFetch;
    assert.ok(thrown, '422 业务错误必须抛错');
    assert.equal(thrown.message, 'incomparable_experiments');
    assert.deepEqual(JSON.parse(JSON.stringify(thrown.data.error.diff_dimensions)),
      { dataset_id: true }, '错误正文须挂 error.data 供展示差异维度');
  }

  // Part A4（plan-261124 T6/T8）：run-scores 只读端点契约——run 粒度行
  // 独立端点，白名单查询参数原样进入 URL
  assert.equal(typeof evaluationsApi.listRunScores, 'function',
    'evaluations API 缺少方法: listRunScores');
  await evaluationsApi.listRunScores({
    created_from: '2026-11-01T00:00:00+00:00', created_to: '2026-11-12T00:00:00+00:00',
    definition_id: 'kb.recall_at_5', definition_version: 'v2',
    provenance: 'automatic', status: 'value', cursor: 'run-tok-1', limit: 20,
  });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/run-scores?created_from=2026-11-01T00%3A00%3A00%2B00%3A00'
    + '&created_to=2026-11-12T00%3A00%3A00%2B00%3A00'
    + '&definition_id=kb.recall_at_5&definition_version=v2'
    + '&provenance=automatic&status=value&cursor=run-tok-1&limit=20');

  // -------------------------------------------------------------------------
  // Part B：evaluation.js evaluators 视图
  // -------------------------------------------------------------------------
  const root = new Element();
  const body = new Element();
  const createdTags = [];
  const calls = [];
  const alerts = [];
  const listParamsHistory = [];
  const usageCalls = [];
  let createdPayloads = [];
  let listResult = { items: [], next_cursor: null };
  let createBehavior = 'ok';
  let usageBehavior = 'ok';
  // Part C（Task 12）：人工标注视图 mock 状态
  const annParamsHistory = [];
  const submitCalls = [];
  let annQueue = { items: [], next_cursor: null, snapshot_at: '' };
  // plan-261115 T1：实验执行控制器（evaluation-executions.js）在 evaluation.js
  // 加载时即创建，实验视图会调用 listExecutions；默认空首页夹具
  const execParamsHistory = [];
  let execListPage = { items: [], next_cursor: null };
  // 来源会话列展示会话名称（fallback 会话ID）：会话列表 mock，按需在用例内覆写；
  // evaluation.js 读取的是 NAGENT.api 顶层 listSessions（与 management-api.js 一致）
  let sessionList = [
    { id: 'source-session-1', title: '来源会话标题一' },
    { id: 'detail-session', title: '详情会话标题' },
  ];
  const listSessionsApi = async () => {
    calls.push(['listSessions']);
    return sessionList;
  };
  let submitBehavior = 'ok';
  // Part I（plan-261116 T6）：模型页 mock 状态——GET 投影按 T5 新字段形状
  // 模拟；置 null 模拟投影加载失败
  let jmProjection = { judge_ready: true, supply_source: 'provider',
    effective_model: 'gpt-provider-model', env_baseline_model: 'env-model-x',
    provider_base_url_host: 'api.example.com', default_provider_id: 'prov-1',
    default_provider_name: 'Prov One', default_provider_model: 'gpt-provider-model',
    default_provider_missing: false, config_version: 3 };
  let jmPatchResult = { config: { evaluation_judge_provider_id: 'prov-1' }, version: 4,
    overridden_fields: ['evaluation_judge_provider_id'], updated_at: '', updated_by: 'n-agent' };
  let jmPatchBehavior = 'ok';
  const jmPatchCalls = [];
  // Part I（plan-261116 T6）：Provider 注册表 mock 状态——评估页复用
  // /chat/providers CRUD；activateProvider 仅记录，收尾断言零调用
  let providers = [
    { id: 'prov-1', name: 'Prov One', provider_type: 'openai-compatible',
      base_url: 'https://api.example.com/v1', model: 'gpt-provider-model',
      api_key_present: true, supports_vision: true, is_active: false },
    { id: 'prov-2', name: 'Claude One', provider_type: 'anthropic',
      base_url: 'https://api.anthropic.com', model: 'claude-x',
      api_key_present: true, supports_vision: false, is_active: false },
    { id: 'prov-3', name: 'Active One', provider_type: 'openai-compatible',
      base_url: 'https://api.two.com/v1', model: 'gpt-two',
      api_key_present: false, supports_vision: false, is_active: true },
  ];
  let providersFail = false;
  let providerBehavior = 'ok';
  const providerCalls = [];
  const activateCalls = [];
  let confirmAnswer = true;
  const confirmCalls = [];
  let annContext = {
    source_result_id: 'res-ann-1',
    target: { service: 'n-agent', kind: 'agent_run', subject_id: 'run-1', subject_revision: 'ok' },
    definition: {
      definition_id: 'agent.answer_relevance', version: 'v1',
      metric_name: 'agent.answer_relevance', output_type: 'number',
      range_or_categories: null, rubric_summary: '按事实核对回答相关性',
    },
    evidence_status: 'available',
    evidence: { request: '如何重置密码', answer: '在设置页点击重置' },
    latest_human_feedback: null,
    current_revision: 0,
    can_submit: true,
    reject_reason: null,
  };
  const CAPS = {
    judge_configured: false,
    // plan-261125 T7：目录条目 target_kind 为数组（multi_target 契约）
    entries: [
      { metric_name: 'kb.recall_at_5', method: 'deterministic', target_kind: ['retrieval'],
        output_type: 'number', executable: true, judge_required: false, online_forbidden: false },
      { metric_name: 'agent.answer_relevance', method: 'llm_judge', target_kind: ['agent_run'],
        output_type: 'number', executable: false, judge_required: true, online_forbidden: false },
      { metric_name: '*', method: 'human', target_kind: ['agent_run', 'retrieval'],
        output_type: 'number', executable: false, judge_required: false, online_forbidden: true },
      { metric_name: '*', method: 'human', target_kind: ['agent_run', 'retrieval'],
        output_type: 'category', executable: false, judge_required: false, online_forbidden: true },
    ],
  };
  const DETAIL = {
    definition: {
      definition_id: 'kb.recall_at_5', version: 'v1', metric_name: 'kb.recall_at_5',
      target_kind: ['agent_run', 'retrieval'], method: 'deterministic', output_type: 'number',
      direction: '<script>unsafe</script>', required_fields: ['query'],
      judge_model: '', judge_params: {}, timeout_seconds: 30, budget: {},
      material_hash: 'abc12345',
    },
    usage: { definition_id: 'kb.recall_at_5', definition_version: 'v1',
      online_enabled: false, revision: 1, updated_at: '', updated_by: 'n-agent' },
    calibration: null,
  };
  const api = {
    status: async () => { calls.push(['status']); return { enabled: true }; },
    listDatasets: async () => { calls.push(['listDatasets']); return { items: [] }; },
    getDataset: async (id, version) => {
      calls.push(['getDataset', id, version]);
      return { dataset_id: id, dataset_version: version, target_kind: 'agent_run',
        dataset_hash: 'hash-' + version, cases: [{ case_id: 'c-1' }] };
    },
    listEvaluators: async params => {
      calls.push(['listEvaluators']);
      listParamsHistory.push(params);
      return listResult;
    },
    getCapabilities: async () => { calls.push(['getCapabilities']); return CAPS; },
    getEvaluator: async () => { calls.push(['getEvaluator']); return DETAIL; },
    createEvaluator: async payload => {
      calls.push(['createEvaluator']);
      createdPayloads.push(payload);
      if (createBehavior === 'conflict') throw new Error('conflict');
      return { definition: payload, usage: { online_enabled: false, revision: 1 } };
    },
    setEvaluatorUsage: async (id, version, usagePayload) => {
      calls.push(['setEvaluatorUsage']);
      usageCalls.push([id, version, usagePayload]);
      if (usageBehavior === 'conflict') throw new Error('conflict');
      return { usage: { online_enabled: usagePayload.online_enabled, revision: usagePayload.expected_revision + 1 } };
    },
    listAnnotations: async params => {
      calls.push(['listAnnotations']);
      annParamsHistory.push(params);
      return annQueue;
    },
    listExecutions: async params => {
      calls.push(['listExecutions']);
      execParamsHistory.push(params);
      return execListPage;
    },
    getAnnotation: async id => {
      calls.push(['getAnnotation', id]);
      return annContext;
    },
    submitAnnotation: async (id, payload) => {
      calls.push(['submitAnnotation']);
      submitCalls.push([id, payload]);
      if (submitBehavior === 'conflict') throw new Error('conflict');
      if (submitBehavior === 'error') throw new Error('request_failed');
      return { feedback_id: 'fb-1', result_id: 'hres-1', revision: 1, is_current: true, duplicate: false, superseded_feedback_id: null };
    },
    getJudgeModel: async () => {
      calls.push(['getJudgeModel']);
      if (jmProjection === null) throw new Error('request_failed');
      return jmProjection;
    },
    patchConfig: async payload => {
      calls.push(['patchConfig']);
      jmPatchCalls.push(payload);
      if (jmPatchBehavior === 'conflict') throw new Error('conflict');
      if (jmPatchBehavior === 'config_invalid') throw new Error('config_invalid');
      if (jmPatchBehavior === 'network') throw new Error('request_failed');
      // 模拟服务端：PATCH 成功后 evaluation config 落库，judge-model 投影的
      // default_provider_id/config_version 同步推进（badge/CAS 依据）
      const nextProviderId = payload && payload.patch
        && typeof payload.patch.evaluation_judge_provider_id === 'string'
        ? payload.patch.evaluation_judge_provider_id : null;
      if (nextProviderId !== null) {
        jmProjection = Object.assign({}, jmProjection,
          { default_provider_id: nextProviderId, config_version: jmPatchResult.version });
      }
      return jmPatchResult;
    },
  };
  // Part I（plan-261116 T6）：Provider 注册表方法挂 NAGENT.api 顶层
  //（与 management-api.js 暴露面一致：list/create/update/delete/activate）
  const providerApi = {
    listProviders: async () => {
      providerCalls.push(['listProviders']);
      if (providersFail) throw new Error('request_failed');
      return JSON.parse(JSON.stringify(providers));
    },
    createProvider: async payload => {
      providerCalls.push(['createProvider', payload]);
      if (providerBehavior !== 'ok') throw new Error(providerBehavior);
      const created = Object.assign(
        { id: 'prov-new-' + providerCalls.length },
        payload,
        { api_key_present: true },
      );
      providers = providers.concat([created]);
      return JSON.parse(JSON.stringify(created));
    },
    updateProvider: async (id, payload) => {
      providerCalls.push(['updateProvider', id, payload]);
      if (providerBehavior !== 'ok') throw new Error(providerBehavior);
      providers = providers.map(p => p.id === id
        ? Object.assign({}, p, payload,
          { api_key_present: payload.api_key === '' ? false : (p.api_key_present || typeof payload.api_key === 'string') })
        : p);
      return JSON.parse(JSON.stringify(providers.find(p => p.id === id)));
    },
    deleteProvider: async id => {
      providerCalls.push(['deleteProvider', id]);
      if (providerBehavior !== 'ok') throw new Error(providerBehavior);
      providers = providers.filter(p => p.id !== id);
      return null;
    },
    activateProvider: async id => {
      providerCalls.push(['activateProvider', id]);
      activateCalls.push(id);
      return null;
    },
  };
  const context = {
    Node: Element,
    document: {
      getElementById: () => root,
      createElement: tag => { createdTags.push(tag); return new Element(tag); },
      // Provider modal 的 label 文本节点（label 置于控件上方布局）
      createTextNode: text => ({ textContent: String(text), children: [] }),
      body,
      get activeElement() { return getActiveElement(); },
    },
    NAGENT: {
      api: Object.assign({ evaluations: api, listSessions: listSessionsApi }, providerApi),
      // 镜像生产 management-ui.js 的 Langfuse URL 单源与会话详情 helper；
      // 本文件另以静态合同锁定生产 helper 的编码与空 id 边界。
      ui: {
        LANGFUSE_SESSIONS_URL: 'http://langfuse.localhost/project/n-agent-local-project/sessions',
        langfuseSessionUrl: sessionId => {
          const id = typeof sessionId === 'string' ? sessionId.trim() : '';
          return id ? 'http://langfuse.localhost/project/n-agent-local-project/sessions/' + encodeURIComponent(id) : '';
        },
      },
      modal: {
        alert: message => { alerts.push(String(message)); },
        confirm: message => {
          confirmCalls.push(String(message));
          return Promise.resolve(confirmAnswer);
        },
      },
    },
  };
  context.window = context;
  // 执行控制器在 evaluation.js 模块加载时即 createController，必须先加载
  // evaluation-executions.js，使 namespace.evaluationExecutions 已存在
  vm.runInNewContext(fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'), context);
  vm.runInNewContext(fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), context);
  const moduleApi = context.NAGENT.evaluations;
  // Provider CRUD 挂 NAGENT.api 顶层（plan-261116 T6），竞态覆写需针对
  // 顶层对象，evaluation.js modal 读取的是 api.updateProvider 而非
  // api.evaluations.updateProvider
  const topLevelApi = context.NAGENT.api;
  const state = view => ({ activeTab: 'evaluations-' + view, route: { scope: view } });
  const findButton = (label, scope) =>
    find(scope || root, node => node.textContent === label && node.handlers.click);

  // 1) 空列表占位；能力目录已拆为独立顶导入口（capabilities 视图），
  //    评估器页不再内嵌目录（judge_configured=false 时 llm_judge 条目未就绪；
  //    目录页区分可配置/执行已就绪/未配置 Judge）
  await moduleApi.refresh(state('evaluators'));
  assert.match(root.textContent, /暂无评估器/);
  assert.doesNotMatch(root.textContent, /能力目录（仅目录内组合可注册自动评估器）/,
    '评估器页不再内嵌能力目录区块');
  await moduleApi.refresh(state('capabilities'));
  assert.match(root.textContent, /未配置 Judge/, 'llm_judge 条目须显示未配置 Judge');
  assert.match(root.textContent, /执行已就绪/);
  assert.match(root.textContent, /可配置/);
  // plan-261125 T7：目录目标列为数组，按 multi_target 语义以“成员, 成员”文本渲染
  assert.match(root.textContent, /agent_run, retrieval/, '能力目录目标列按数组文本渲染');
  assert.ok(!find(root, node => node.textContent === '新建评估器' && node.handlers.click),
    '能力目录为只读视图，不提供新建评估器入口');
  // 回到评估器视图继续后续过滤/列表用例
  await moduleApi.refresh(state('evaluators'));

  // 2) 过滤参数进入 listEvaluators（spec 4.2：按目标种类/方法过滤）
  const methodFilter = find(root, node => node.name === 'evaluator_method_filter' && node.handlers.change);
  assert.ok(methodFilter, '缺少方法过滤控件');
  methodFilter.value = 'deterministic';
  listParamsHistory.length = 0;
  await methodFilter.handlers.change();
  // 跨 vm realm 数组/对象原型不同，assert.deepEqual 直接比较必失败；
  // 先 JSON 归一成宿主 realm 普通对象再比较（与 navigation harness 同）。
  assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))),
    { limit: 20, method: 'deterministic' });
  methodFilter.value = '';
  await methodFilter.handlers.change();

  // 3) 列表渲染 + 启停按钮携带 expected_revision（取 usage.revision）
  listResult = { items: [
    { definition_id: 'agent.answer_relevance', version: 'v1', metric_name: 'agent.answer_relevance',
      target_kind: 'agent_run', method: 'llm_judge',
      usage: { online_enabled: false, revision: 1 } },
  ], next_cursor: null };
  await moduleApi.refresh(state('evaluators'));
  assert.match(root.textContent, /agent\.answer_relevance/);
  usageCalls.length = 0;
  calls.length = 0;
  await findButton('启用').handlers.click();
  assert.deepEqual(JSON.parse(JSON.stringify(usageCalls[0])),
    ['agent.answer_relevance', 'v1', { online_enabled: true, expected_revision: 1 }],
    '启停必须携带 expected_revision（取列表 usage.revision）');
  assert.ok(calls.some(c => c[0] === 'setEvaluatorUsage'));
  assert.ok(calls.some(c => c[0] === 'listEvaluators'), '启停成功后刷新列表');

  // 4) 启停 409：不自动重试，提示冲突并要求显式刷新
  usageBehavior = 'conflict';
  calls.length = 0;
  alerts.length = 0;
  await findButton('启用').handlers.click();
  assert.equal(calls.filter(c => c[0] === 'setEvaluatorUsage').length, 1, '409 不得自动重试');
  assert.match(alerts.join('\n'), /冲突/);
  assert.match(alerts.join('\n'), /刷新/);
  usageBehavior = 'ok';

  // 5) 同指标多版本同时启用：不展示额外备注
  listResult = { items: [
    { definition_id: 'kb.recall_at_5', version: 'v1', metric_name: 'kb.recall_at_5',
      target_kind: 'retrieval', method: 'deterministic',
      usage: { online_enabled: true, revision: 2 } },
    { definition_id: 'kb.recall_at_5', version: 'v2', metric_name: 'kb.recall_at_5',
      target_kind: 'retrieval', method: 'deterministic',
      usage: { online_enabled: true, revision: 1 } },
  ], next_cursor: null };
  await moduleApi.refresh(state('evaluators'));
  assert.doesNotMatch(root.textContent, /同一指标存在多个已启用版本/);

  // 6) 迟到响应守卫：evaluators 的列表响应晚于页面切换到达时必须被丢弃。
  //    先放行 status 让 renderEvaluators 发出 listEvaluators 并挂起，
  //    再切换页面废弃 token。
  let resolveStatus;
  let resolveLate;
  api.status = () => new Promise(resolve => { resolveStatus = resolve; });
  api.listEvaluators = () => new Promise(resolve => { resolveLate = resolve; });
  const late = moduleApi.refresh(state('evaluators'));
  api.status = async () => { calls.push(['status']); return { enabled: true }; };
  resolveStatus({ enabled: true });
  // await 链解包需多个微任务轮次；宏任务冲刷确保 listEvaluators 已发出
  await new Promise(resolve => setImmediate(resolve));
  api.listEvaluators = async params => {
    calls.push(['listEvaluators']);
    listParamsHistory.push(params);
    return listResult;
  };
  await moduleApi.refresh(state('datasets'));
  resolveLate({ items: [
    { definition_id: 'kb.recall_at_5', version: 'v3', metric_name: 'kb.recall_at_5',
      target_kind: 'retrieval', method: 'deterministic',
      usage: { online_enabled: true, revision: 1 } },
  ], next_cursor: null });
  await late;
  assert.doesNotMatch(root.textContent, /会增加评估作业/, '迟到响应不得渲染前一个视图');
  assert.match(root.textContent, /暂无数据集/);

  // 7) 详情 modal + 复制新建（表单由能力目录生成；复制版本要求新版本号；
  //    提交前展示"自动启用为在线最新版"；注册成功不显示"已就绪执行"）
  listResult = { items: [
    { definition_id: 'kb.recall_at_5', version: 'v1', metric_name: 'kb.recall_at_5',
      target_kind: 'retrieval', method: 'deterministic',
      usage: { online_enabled: false, revision: 1 } },
  ], next_cursor: null };
  await moduleApi.refresh(state('evaluators'));
  calls.length = 0;
  await findButton('详情').handlers.click();
  assert.ok(calls.some(c => c[0] === 'getEvaluator'), '详情须调用 getEvaluator');
  assert.match(body.textContent, /<script>unsafe<\/script>/);
  assert.ok(!createdTags.includes('script'), '安全渲染：不得创建 script 元素');
  assert.match(body.textContent, /未校准/, '未校准不得显示已校准');
  // plan-261125 T7：详情目标字段按数组文本渲染（multi_target）
  assert.match(body.textContent, /目标类型：agent_run, retrieval/, '详情目标按数组文本渲染');
  await findButton('基于此版本新建', body).handlers.click();
  const form = find(body, node => node.tag === 'form');
  assert.ok(form, '复制新建表单未打开');
  assert.match(body.textContent, /自动启用为在线最新版/, '提交前须展示新版本自动在线启用');
  const versionInput = find(form, node => node.name === 'version');
  assert.equal(versionInput.value, '', '复制版本必须要求填写新版本号');
  createdPayloads = [];
  await form.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 0, '版本为空不得提交');
  assert.match(body.textContent, /新版本号/);
  versionInput.value = 'v1';
  await form.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 0, '复制版本不得使用旧版本号');
  assert.match(body.textContent, /新版本号/);
  versionInput.value = 'v2';
  await form.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 1);
  // plan-261125 T7：来源 target_kind 数组回填后按目录组合裁剪（multi_target
  // 派生回填 + 失效成员清除：agent_run 不在 deterministic/kb.recall_at_5/
  // number 目录组合内，仅 retrieval 合法），提交数组
  assert.deepEqual(JSON.parse(JSON.stringify(createdPayloads[0])), {
    definition_id: 'kb.recall_at_5', version: 'v2', metric_name: 'kb.recall_at_5',
    target_kind: ['retrieval'], method: 'deterministic', output_type: 'number',
  });
  assert.match(alerts.at(-1), /已注册/);
  assert.ok(!alerts.join('\n').includes('已就绪执行'), '注册成功不得显示"已就绪执行"');
  assert.equal(body.children.length, 0, '注册成功后弹窗关闭');

  // 8) 创建 409：保留输入、提示刷新，不自动覆盖
  await moduleApi.refresh(state('evaluators'));
  await findButton('详情').handlers.click();
  await findButton('基于此版本新建', body).handlers.click();
  const conflictForm = find(body, node => node.tag === 'form');
  createdPayloads = [];
  createBehavior = 'conflict';
  const conflictVersion = find(conflictForm, node => node.name === 'version');
  conflictVersion.value = 'v2';
  await conflictForm.handlers.submit({ preventDefault() {} });
  createBehavior = 'ok';
  assert.equal(createdPayloads.length, 1);
  assert.equal(conflictVersion.value, 'v2', '409 后输入必须保留');
  assert.match(body.textContent, /409|冲突/);
  assert.match(body.textContent, /刷新|重新加载/);
  assert.ok(find(conflictForm, node => node.type === 'submit'), '409 后表单仍在，不自动覆盖');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // 9) 非复制新建表单同样由能力目录生成（方法字段来自目录）
  calls.length = 0;
  await findButton('新建评估器').handlers.click();
  const freshForm = find(body, node => node.tag === 'form');
  assert.ok(freshForm, '新建表单未打开');
  assert.ok(find(freshForm, node => node.name === 'method'), '创建表单须包含方法字段');
  assert.equal(find(freshForm, node => node.name === 'definition_id').value, '');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // Judge 表单只设置评分规则，不绑定模型。
  await moduleApi.refresh(state('evaluators'));
  calls.length = 0;
  createdPayloads = [];
  await findButton('新建评估器').handlers.click();
  const judgeForm = find(body, node => node.tag === 'form');
  assert.ok(judgeForm, '新建表单未打开');
  const judgeMethodSelect = find(judgeForm, node => node.name === 'method');
  assert.ok(judgeMethodSelect && judgeMethodSelect.handlers.change, '方法字段须有 change 处理');
  judgeMethodSelect.value = 'llm_judge';
  judgeMethodSelect.handlers.change();
  for (const name of ['rubric', 'temperature']) {
    assert.ok(find(judgeForm, node => node.name === name), 'llm_judge 缺少字段: ' + name);
  }
  find(judgeForm, node => node.name === 'definition_id').value = 'judge.metric';
  find(judgeForm, node => node.name === 'version').value = 'v1';
  assert.ok(!find(judgeForm, node => node.name === 'judge_model'));
  find(judgeForm, node => node.name === 'rubric').value = '按事实核对';
  // plan-261125 T7：目标为多选控件（checkbox），成员由目录按方法/指标/输出
  // 推导；非复制新建不预选，提交前须显式勾选
  const judgeKindCheck = find(judgeForm,
    node => node.name === 'target_kind' && node.tag === 'input');
  assert.ok(judgeKindCheck, 'llm_judge 表单须提供目标多选控件');
  assert.equal(judgeKindCheck.value, 'agent_run', '目标成员由目录按方法/指标/输出推导');
  assert.equal(judgeKindCheck.checked, false, '非复制新建不预选目标成员');
  judgeKindCheck.checked = true;
  await judgeKindCheck.handlers.change();
  const tempInput = find(judgeForm, node => node.name === 'temperature');
  tempInput.value = 'abc';
  await judgeForm.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 0, 'temperature NaN 不得提交');
  assert.match(body.textContent, /必须是有效数字（0-2）/);
  tempInput.value = '3';
  await judgeForm.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 0, 'temperature 越界（>2）不得提交');
  assert.match(body.textContent, /必须是有效数字（0-2）/);
  tempInput.value = '1';
  await judgeForm.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 1, '空 judge_model 不再阻塞提交');
  assert.ok(!('judge_model' in createdPayloads[0]), '空 judge_model 省略字段提交');
  assert.equal(body.children.length, 0, '注册成功后弹窗关闭');
  await moduleApi.refresh(state('evaluators'));
  await findButton('新建评估器').handlers.click();
  const judgeForm2 = find(body, node => node.tag === 'form');
  const judgeMethod2 = find(judgeForm2, node => node.name === 'method');
  judgeMethod2.value = 'llm_judge';
  judgeMethod2.handlers.change();
  find(judgeForm2, node => node.name === 'definition_id').value = 'judge.metric';
  find(judgeForm2, node => node.name === 'version').value = 'v1';
  find(judgeForm2, node => node.name === 'rubric').value = '按事实核对';
  find(judgeForm2, node => node.name === 'temperature').value = '1';
  const judgeKind2 = find(judgeForm2,
    node => node.name === 'target_kind' && node.tag === 'input');
  assert.ok(judgeKind2, '第二个新建表单同样提供目标多选控件');
  judgeKind2.checked = true;
  await judgeKind2.handlers.change();
  await judgeForm2.handlers.submit({ preventDefault() {} });
  assert.equal(createdPayloads.length, 2, '合法 llm_judge 提交应发出请求');
  // plan-261125 T7：multi_target 契约——目标提交数组
  assert.deepEqual(JSON.parse(JSON.stringify(createdPayloads[1])), {
    definition_id: 'judge.metric', version: 'v1',
    metric_name: 'agent.answer_relevance', target_kind: ['agent_run'],
    method: 'llm_judge', output_type: 'number',
    judge_params: { rubric: '按事实核对', temperature: 1 },
  });
  assert.equal(body.children.length, 0, '注册成功后弹窗关闭');

  // 11) 能力目录为空：提示能力目录为空，不再凭空生成目录外方法选项
  await moduleApi.refresh(state('evaluators'));
  calls.length = 0;
  const realCaps = api.getCapabilities;
  api.getCapabilities = async () => ({ entries: [], judge_configured: false });
  alerts.length = 0;
  await findButton('新建评估器').handlers.click();
  api.getCapabilities = realCaps;
  assert.match(alerts.join('\n'), /能力目录为空/);
  assert.ok(!find(body, node => node.tag === 'form'), '目录为空不得打开创建表单');

  // -------------------------------------------------------------------------
  // Part B2：multi_target 工作台（plan-261125 T7）：列表聚合行目标数组文本、
  // 历史入口依据 history_version_count、历史仅传 definition_id 且展示完整
  // 时间线、创建表单目标多选（目录联动推导/失效成员清除/无选择反馈/
  // 提交数组）。
  // -------------------------------------------------------------------------
  {
    const savedListEvaluators = api.listEvaluators;
    const savedListResult = listResult;
    const savedCaps = api.getCapabilities;
    try {
      // B2-1) 列表：目标列按数组文本渲染；历史入口依据 history_version_count
      //       （筛选后匹配版本数 version_count=1 仍可打开完整历史）
      listResult = { items: [
        { definition_id: 'multi.kind', version: 'v1', metric_name: 'multi.kind',
          target_kind: ['agent_run', 'retrieval'], method: 'deterministic',
          version_count: 1, history_version_count: 2,
          usage: { online_enabled: false, revision: 1 } },
        { definition_id: 'single.kind', version: 'v1', metric_name: 'single.kind',
          target_kind: ['agent_run'], method: 'deterministic',
          version_count: 1, history_version_count: 1,
          usage: { online_enabled: false, revision: 1 } },
      ], next_cursor: null };
      await moduleApi.refresh(state('evaluators'));
      const rowOf = id => {
        const rowNode = findAll(root, node => node.tag === 'tr')
          .find(tr => new RegExp(id.replace('.', '\\.')).test(tr.textContent));
        assert.ok(rowNode, '列表存在聚合行: ' + id);
        return rowNode;
      };
      const multiRow = rowOf('multi.kind');
      const singleRow = rowOf('single.kind');
      assert.match(multiRow.textContent, /agent_run, retrieval/,
        '列表目标列按数组文本渲染（multi_target）');
      const multiHistoryBtn = find(multiRow,
        node => node.tag === 'button' && node.textContent === '历史');
      assert.ok(multiHistoryBtn && multiHistoryBtn.handlers.click,
        'history_version_count>1 提供可用历史入口（独立于 version_count）');
      const singleHistoryBtn = find(singleRow,
        node => node.tag === 'button' && node.textContent === '历史');
      assert.ok(singleHistoryBtn && singleHistoryBtn.disabled && !singleHistoryBtn.handlers.click,
        'history_version_count<=1 历史入口置灰');

      // B2-2) 历史：仅传 definition_id（不传 target_kind），筛选后匹配数为 1
      //       仍能打开包含全部版本的完整时间线，行内目标按数组文本渲染
      listResult = { items: [
        { definition_id: 'multi.kind', version: 'v2', metric_name: 'multi.kind',
          target_kind: ['agent_run', 'retrieval'], method: 'deterministic',
          usage: { online_enabled: false, revision: 1 } },
        { definition_id: 'multi.kind', version: 'v1', metric_name: 'multi.kind',
          target_kind: ['agent_run'], method: 'deterministic',
          usage: { online_enabled: true, revision: 2 } },
      ], next_cursor: null };
      await multiHistoryBtn.handlers.click();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))),
        { definition_id: 'multi.kind' }, '历史请求仅传 definition_id');
      const evalHistoryBackdrop = () => find(body, node => typeof node.className === 'string'
        && node.className.split(/\s+/).includes('modal-backdrop')
        && /评估器历史 - multi\.kind/.test(node.textContent));
      const historyModal = evalHistoryBackdrop();
      assert.ok(historyModal, '历史 Modal 挂载');
      const historyRows = findAll(find(historyModal, node => node.tag === 'table'),
        node => node.tag === 'tr' && node.parentElement.tag === 'tbody');
      assert.equal(historyRows.length, 2, '历史展示完整时间线（含最新匹配版本）');
      assert.match(historyRows[0].textContent, /agent_run, retrieval/,
        '历史行目标按数组文本渲染');
      const disableLegacy = find(historyRows[1],
        node => node.tag === 'button' && node.textContent === '停用');
      assert.ok(disableLegacy && !disableLegacy.disabled, '历史已启用版本可停用');
      await disableLegacy.handlers.click();
      assert.deepEqual(JSON.parse(JSON.stringify(usageCalls.at(-1))),
        ['multi.kind', 'v1', { online_enabled: false, expected_revision: 2 }],
        '历史停用提交该版本的 revision');
      assert.ok(!evalHistoryBackdrop(), '停用成功后关闭历史弹窗');

      // B2-3) 创建表单目标多选：选项由目录按方法/指标/输出联动推导；组合
      //       变化时失效成员清除；无选择提交给出校验反馈；提交数组
      api.getCapabilities = async () => ({ judge_configured: true, entries: [
        { metric_name: 'm.num', method: 'deterministic',
          target_kind: ['agent_run', 'retrieval'], output_type: 'number',
          executable: true, judge_required: false, online_forbidden: false },
        { metric_name: 'm.num', method: 'deterministic', target_kind: ['retrieval'],
          output_type: 'score', executable: true, judge_required: false,
          online_forbidden: false },
        { metric_name: 'm.alt', method: 'deterministic', target_kind: ['kb_chunk'],
          output_type: 'number', executable: true, judge_required: false,
          online_forbidden: false },
        { metric_name: 'm.txt', method: 'llm_judge', target_kind: ['agent_run'],
          output_type: 'category', executable: false, judge_required: true,
          online_forbidden: false },
      ] });
      await moduleApi.refresh(state('evaluators'));
      await findButton('新建评估器').handlers.click();
      const mtForm = find(body, node => node.tag === 'form');
      assert.ok(mtForm, 'multi_target 新建表单打开');
      const kindChecks = () => findAll(mtForm,
        node => node.name === 'target_kind' && node.tag === 'input');
      let kinds = kindChecks();
      assert.deepEqual(kinds.map(c => c.value), ['agent_run', 'retrieval'],
        '目标选项由目录按方法/指标/输出推导');
      // 指标联动：切到 m.alt 后目标选项重建为 kb_chunk，切回 m.num 还原
      // （动态区每次联动重建控件，须重新查找节点后再设值触发）
      const metricOf = () => find(mtForm, node => node.name === 'metric_name');
      assert.ok(metricOf() && metricOf().handlers.change, '指标变化须联动重建目标选项');
      metricOf().value = 'm.alt';
      await metricOf().handlers.change();
      assert.deepEqual(kindChecks().map(c => c.value), ['kb_chunk'],
        '指标变化联动重建目标选项');
      metricOf().value = 'm.num';
      await metricOf().handlers.change();
      assert.deepEqual(kindChecks().map(c => c.value), ['agent_run', 'retrieval'],
        '切回原指标还原目标选项');
      kinds.forEach(c => { c.checked = true; });
      await Promise.all(kinds.map(c => c.handlers.change()));
      const mtOutput = find(mtForm, node => node.name === 'output_type');
      assert.ok(mtOutput && mtOutput.handlers.change, '输出类型变化须联动重建目标选项');
      mtOutput.value = 'score';
      await mtOutput.handlers.change();
      kinds = kindChecks();
      assert.deepEqual(kinds.map(c => c.value), ['retrieval'],
        '组合变化后目标选项按目录重新推导');
      assert.equal(kinds[0].checked, true, '失效成员清除后合法成员保留勾选');
      find(mtForm, node => node.name === 'definition_id').value = 'multi.new';
      find(mtForm, node => node.name === 'version').value = 'v1';
      // 无选择反馈：取消勾选后提交不得发请求
      kinds[0].checked = false;
      await kinds[0].handlers.change();
      createdPayloads = [];
      await mtForm.handlers.submit({ preventDefault() {} });
      assert.equal(createdPayloads.length, 0, '未选择目标不得提交');
      assert.match(body.textContent, /请至少选择一个目标类型/, '无选择给出校验反馈');
      // 重新勾选提交：载荷目标为数组
      kinds[0].checked = true;
      await kinds[0].handlers.change();
      await mtForm.handlers.submit({ preventDefault() {} });
      assert.equal(createdPayloads.length, 1, '勾选目标后提交成功');
      assert.deepEqual(JSON.parse(JSON.stringify(createdPayloads[0])), {
        definition_id: 'multi.new', version: 'v1', metric_name: 'm.num',
        target_kind: ['retrieval'], method: 'deterministic', output_type: 'score',
      }, '提交目标为数组');
    } finally {
      api.listEvaluators = savedListEvaluators;
      api.getCapabilities = savedCaps;
      listResult = savedListResult;
    }
  }

  // -------------------------------------------------------------------------
  // Part C：annotations 视图（Task 12/spec 4.4 人工标注）
  // -------------------------------------------------------------------------
  const baseQueueItem = {
    source_result_id: 'res-ann-1', created_at: '2026-11-12T00:00:00+00:00',
    provenance: 'automatic', metric_name: 'agent.answer_relevance', status: 'value',
    typed_value: 0.2, evaluated_at: '', target_service: 'n-agent',
    target_kind: 'agent_run', target_subject_id: 'run-1',
    target_subject_revision: 'ok', definition_id: 'agent.answer_relevance',
    definition_version: 'v1', output_type: 'number', latest_human_feedback: null,
  };
  let exportBehavior = 'ok';
  let exportResult = { dataset_id: 'ds-rev', dataset_version: 'v3', dataset_hash: 'hash-xyz', case_count: 2, audit_id: 'audit-9' };
  const exportCalls = [];
  api.exportReviewQueue = async body => {
    calls.push(['exportReviewQueue']);
    exportCalls.push(body);
    if (exportBehavior === 'conflict') throw new Error('conflict');
    if (exportBehavior === 'identity_leak') throw new Error('identity_leak');
    return exportResult;
  };
  const annParams = () => JSON.parse(JSON.stringify(annParamsHistory.at(-1)));

  // C1) 空队列占位 + 默认筛选参数（state=all/reason=low_score/threshold=0.5）
  await moduleApi.refresh(state('annotations'));
  assert.match(root.textContent, /当前筛选暂无待标注结果/);
  assert.deepEqual(annParams(), { state: 'all', reason: 'low_score', threshold: '0.5', limit: 20 });

  // C2) 筛选下拉（可搜索 combobox，20261220 规范：筛选下拉必须允许输入
  //     文字搜索选项，严禁仅选择）：状态下拉 全部/待标注/已标注，原因下拉
  //     低分/争议/异常（无 all，后端 reason=all 会 422），两个下拉同处一个
  //     filterBar 筛选行；输入框携带 data-value 记录已提交值，change 命中
  //     选项值/文案全等时提交
  const filterInput = name => find(root, node => node.name === name
    && node.handlers.change);
  const comboboxMenuOf = input => input.parentElement.children
    .find(node => node.attributes && node.attributes.role === 'listbox');
  const menuOptionValues = input => comboboxMenuOf(input).children
    .filter(node => node.attributes && node.attributes['data-value'] !== undefined)
    .map(node => node.attributes['data-value']);
  const annotationFilterRow = () => find(root, node => node.className === 'evaluations-filter');
  assert.ok(annotationFilterRow(), '两个筛选下拉同处一个 filterBar 筛选行');
  const stateSelect = filterInput('annotation_state');
  assert.ok(stateSelect, '标注状态筛选须为可搜索 combobox 输入框');
  assert.equal(stateSelect.parentElement.className, 'evaluations-combobox',
    '筛选下拉为 combobox 单控件（输入 + 菜单）');
  assert.ok(annotationFilterRow().children.includes(
    stateSelect.parentElement.parentElement), '状态下拉位于筛选行 filterItem 内');
  assert.deepEqual(menuOptionValues(stateSelect), ['all', 'pending', 'annotated']);
  assert.equal(stateSelect.getAttribute('data-value'), 'all', '默认 all 选中');
  annParamsHistory.length = 0;
  stateSelect.value = 'pending';
  await stateSelect.handlers.change();
  assert.deepEqual(annParams(), { state: 'pending', reason: 'low_score', threshold: '0.5', limit: 20 });
  const reasonSelect = filterInput('annotation_reason');
  assert.ok(annotationFilterRow().children.includes(
    reasonSelect.parentElement.parentElement), '原因下拉与状态下拉同一筛选行');
  assert.deepEqual(menuOptionValues(reasonSelect), ['low_score', 'disputed', 'anomalous']);
  assert.ok(!menuOptionValues(reasonSelect).includes('all'), '原因下拉禁止造 all 项');
  assert.equal(reasonSelect.getAttribute('data-value'), 'low_score', '默认 low_score 选中');
  reasonSelect.value = 'disputed';
  await reasonSelect.handlers.change();
  assert.equal(annParams().reason, 'disputed');
  // 重渲染后控件重建，按 name 重新查找：状态走完 annotated/all，原因切回 low_score
  const stateSelectAnnotated = filterInput('annotation_state');
  stateSelectAnnotated.value = 'annotated';
  await stateSelectAnnotated.handlers.change();
  assert.equal(annParams().state, 'annotated');
  const stateSelectAll = filterInput('annotation_state');
  stateSelectAll.value = 'all';
  await stateSelectAll.handlers.change();
  const reasonSelectRefreshed = filterInput('annotation_reason');
  reasonSelectRefreshed.value = 'low_score';
  await reasonSelectRefreshed.handlers.change();
  assert.deepEqual(annParams(), { state: 'all', reason: 'low_score', threshold: '0.5', limit: 20 });
  // 阈值输入已移除：固定 0.5 随查询参数发送，页面不存在 threshold 控件
  assert.equal(find(root, node => node.name === 'annotation_threshold'), undefined,
    '低分阈值不再暴露可配置控件');

  // C3) 列表渲染 + 详情：调用 getAnnotation，并排展示评分契约/原自动值/
  //     当前人工值/修订号；可提交条目提供评分值输入与可用提交按钮
  annQueue = { items: [baseQueueItem], next_cursor: null };
  calls.length = 0;
  await moduleApi.refresh(state('annotations'));
  assert.match(root.textContent, /res-ann-1/);
  assert.match(root.textContent, /0\.2/);
  calls.length = 0;
  await findButton('详情').handlers.click();
  assert.ok(calls.some(c => c[0] === 'getAnnotation' && c[1] === 'res-ann-1'), '详情须调用 getAnnotation');
  assert.match(body.textContent, /agent\.answer_relevance/);
  assert.match(body.textContent, /按事实核对回答相关性/, '评分契约 rubric 摘要须展示');
  assert.match(body.textContent, /0\.2/, '详情须展示原自动值');
  assert.match(body.textContent, /修订号/);
  assert.match(body.textContent, /未标注/, '无人工值时显示未标注');
  // verify 3.1（修复项 3/4 配套）：上下文携带脱敏证据正文时详情并排
  // 展示请求/回答，不补造、不省略
  assert.match(body.textContent, /证据（请求 \/ 回答）/, '详情须提供证据并排展示区');
  assert.match(body.textContent, /如何重置密码/, '详情须展示请求证据正文');
  assert.match(body.textContent, /在设置页点击重置/, '详情须展示回答证据正文');
  const detailForm = find(body, node => node.tag === 'form');
  assert.ok(find(detailForm, node => node.name === 'annotation_value'), '可标注条目须提供评分值输入');
  assert.ok(!find(detailForm, node => node.type === 'submit').disabled, '可标注条目提交按钮可用');
  assert.ok(!find(detailForm, node => node.tag === 'textarea'), '人工标注详情不得出现自由文本 textarea');
  assert.ok(!find(detailForm, node => node.name === 'comment'), '不得引入评论字段');

  // C4) 提交流程：expected_revision 取上下文 current_revision；同 payload
  //     重试复用同 request_key、修改内容换新 key；409 保留输入提示显式
  //     重载不自动覆盖；成功后保留筛选并刷新列表
  calls.length = 0;
  submitCalls.length = 0;
  submitBehavior = 'error';
  const valueInput = find(detailForm, node => node.name === 'annotation_value');
  valueInput.value = '0.42';
  await detailForm.handlers.submit({ preventDefault() {} });
  assert.equal(submitCalls.length, 1);
  assert.equal(submitCalls[0][0], 'res-ann-1');
  assert.deepEqual(JSON.parse(JSON.stringify(submitCalls[0][1])),
    { value: 0.42, request_key: submitCalls[0][1].request_key, expected_revision: 0 },
    '首次提交 expected_revision 取上下文 current_revision');
  const firstKey = submitCalls[0][1].request_key;
  assert.ok(firstKey, '提交必须携带 request_key');
  await detailForm.handlers.submit({ preventDefault() {} });
  assert.equal(submitCalls.length, 2);
  assert.equal(submitCalls[1][1].request_key, firstKey, '同 payload 重试必须复用同 request_key');
  valueInput.value = '0.5';
  await detailForm.handlers.submit({ preventDefault() {} });
  assert.equal(submitCalls.length, 3);
  assert.notEqual(submitCalls[2][1].request_key, firstKey, '修改内容必须换新 request_key');
  submitBehavior = 'conflict';
  await detailForm.handlers.submit({ preventDefault() {} });
  assert.equal(submitCalls.length, 4, '409 不得自动重试');
  assert.equal(valueInput.value, '0.5', '409 后用户输入必须保留');
  assert.match(body.textContent, /409|冲突/);
  assert.match(body.textContent, /重载|重新打开|刷新/);
  assert.ok(find(detailForm, node => node.type === 'submit'), '409 后表单仍在，不自动覆盖');
  submitBehavior = 'ok';
  await detailForm.handlers.submit({ preventDefault() {} });
  assert.deepEqual(JSON.parse(JSON.stringify(submitCalls[3][1])),
    { value: 0.5, request_key: submitCalls[2][1].request_key, expected_revision: 0 },
    '409 后同 payload 重试复用同 key 且 expected_revision 不自动递增');
  assert.match(alerts.at(-1), /已保存/);
  assert.equal(body.children.length, 0, '保存成功后弹窗关闭');
  assert.ok(calls.some(c => c[0] === 'listAnnotations'), '保存成功后刷新列表');
  assert.deepEqual(annParams(), { state: 'all', reason: 'low_score', threshold: '0.5', limit: 20 },
    '保存成功保留筛选');

  // C5) 不支持标注的目标类型：显示"暂不支持在此标注"且提交按钮禁用；
  //     证据过期显示原因文案，不补造正文
  annContext.can_submit = false;
  annContext.reject_reason = 'target_kind_not_supported';
  await moduleApi.refresh(state('annotations'));
  await findButton('详情').handlers.click();
  assert.match(body.textContent, /暂不支持在此标注/);
  const unsupportedForm = find(body, node => node.tag === 'form');
  assert.ok(find(unsupportedForm, node => node.type === 'submit'), '不支持类型仍展示提交按钮');
  assert.ok(find(unsupportedForm, node => node.type === 'submit').disabled, '不支持类型提交按钮禁用');
  assert.ok(!find(unsupportedForm, node => node.name === 'annotation_value'), '不可提交时不提供评分值输入');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  annContext.reject_reason = 'evidence_unavailable';
  annContext.evidence_status = 'unavailable';
  annContext.evidence = null;
  await moduleApi.refresh(state('annotations'));
  await findButton('详情').handlers.click();
  assert.match(body.textContent, /证据不可用/);
  assert.match(body.textContent, /不补造正文/, '证据过期说明原因，不补造正文');
  assert.doesNotMatch(body.textContent, /如何重置密码/, '证据不可用不得展示或补造正文');
  const evidenceForm = find(body, node => node.tag === 'form');
  assert.ok(find(evidenceForm, node => node.type === 'submit').disabled, '证据不可用提交按钮禁用');
  assert.ok(!find(body, node => node.tag === 'textarea'), '证据不可用详情同样无自由文本输入');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // C6) 导出集成：逐 case 金标表单 + 版本冲突/身份键/目录越界保护；
  //     成功后展示 dataset_id/version/hash/audit_id 并可进入数据集列表
  annContext.can_submit = true;
  annContext.reject_reason = null;
  annContext.evidence_status = 'available';
  annContext.evidence = { request: '如何重置密码', answer: '在设置页点击重置' };
  annQueue = { items: [
    baseQueueItem,
    Object.assign({}, baseQueueItem, { source_result_id: 'res-ann-2' }),
  ], next_cursor: null };
  await moduleApi.refresh(state('annotations'));
  calls.length = 0;
  // 操作按钮位于 Sector Header 右上角 panel-actions 区
  const annHeader = () => find(root, node => node.className === 'panel-actions');
  assert.ok(annHeader(), 'annotations 视图渲染 panel-actions 操作区');
  assert.equal(find(annHeader(), node => node.textContent.includes('导出当前页')), undefined,
    '操作区不再展示导出当前页备注');
  const headerExportBtn = find(annHeader(), node => node.tag === 'button'
    && node.textContent === '审核后导出数据集');
  assert.ok(headerExportBtn && headerExportBtn.handlers.click, '导出按钮在 header 且可点');
  assert.ok(!find(root, node => node.className === 'evaluations-annotations'
    && find(node, child => child.tag === 'button' && child.textContent === '审核后导出数据集')),
    'wrap 底部不再渲染导出按钮');
  await headerExportBtn.handlers.click();
  // openExportModal 异步取证据 query（标注队列行不带 query）；冲刷微任务
  await new Promise(resolve => setImmediate(resolve));
  const exportForm = find(body, node => node.tag === 'form');
  assert.ok(exportForm, '导出弹窗未打开');
  find(exportForm, node => node.name === 'dataset_id').value = 'ds-rev';
  find(exportForm, node => node.name === 'dataset_version').value = 'v3';
  find(exportForm, node => node.name === 'approved_by').value = 'reviewer';
  findAll(exportForm, node => node.name && node.name.indexOf('expected_output_') === 0)
    .forEach(inp => { inp.value = 'gold'; });
  exportBehavior = 'conflict';
  await exportForm.handlers.submit({ preventDefault() {} });
  assert.match(body.textContent, /409|已导出/);
  assert.match(body.textContent, /版本/);
  exportBehavior = 'identity_leak';
  await exportForm.handlers.submit({ preventDefault() {} });
  assert.match(body.textContent, /身份键/);
  exportBehavior = 'ok';
  await exportForm.handlers.submit({ preventDefault() {} });
  assert.match(alerts.at(-1), /ds-rev/);
  assert.match(alerts.at(-1), /v3/);
  assert.match(alerts.at(-1), /hash-xyz/, '导出完成须展示 dataset hash');
  assert.match(alerts.at(-1), /audit-9/, '导出完成须展示 audit_id');
  assert.equal(body.children.length, 0, '导出成功后弹窗关闭');
  // C6a（Task 12 审查修复项 1）：标注队列行只有 source_result_id（无
  // result_id），导出载荷 source_result_ids 必须逐项取到非空字符串 id，
  // 否则真实后端按非空字符串数组校验将 422 export_invalid
  const exportPayload = exportCalls.at(-1);
  assert.ok(Array.isArray(exportPayload.source_result_ids), '导出载荷必须携带 source_result_ids 数组');
  // 跨 vm realm 数组原型不同，先 JSON 归一再比较（与本文件既有模式一致）
  assert.deepEqual(JSON.parse(JSON.stringify(exportPayload.source_result_ids)),
    ['res-ann-1', 'res-ann-2'],
    '标注队列导出载荷 id 必须取 source_result_id（复核队列行为 result_id）');
  // C6b（修复项 2）：case input/fixture 的 query 必须来自标注上下文的
  // 受控证据投影（evidence.request），不得恒为空串
  assert.ok(exportPayload.cases.length >= 1, '导出载荷必须携带 cases');
  for (const c of exportPayload.cases) {
    assert.equal(c.input.query, '如何重置密码', '导出 case input.query 须取证据 request 正文');
    assert.equal(c.fixture_content.query, '如何重置密码', '导出 fixture query 须取证据 request 正文');
  }
  const headerDatasetsBtn = find(annHeader(), node => node.tag === 'button'
    && node.textContent === '查看数据集列表');
  assert.ok(headerDatasetsBtn && headerDatasetsBtn.handlers.click,
    '查看数据集列表按钮在 header 且可点');
  await headerDatasetsBtn.handlers.click();
  assert.match(root.textContent, /暂无数据集/, '导出后可进入数据集列表');

  // C7) 当前页导出合同：21 条队列按每页 20 切片，第 1 页点导出只传当前页
  // 20 条；入参本身不超过 20，弹窗不再出现截断提示（截断能力仍保留给
  // openExportModal 的其他调用方，本路径不触发）
  annQueue = { items: Array.from({ length: 21 }, (_, i) =>
    Object.assign({}, baseQueueItem, { source_result_id: 'res-' + i })), next_cursor: null };
  await moduleApi.refresh(state('annotations'));
  const c7Header = find(root, node => node.className === 'panel-actions');
  await find(c7Header, node => node.tag === 'button'
    && node.textContent === '审核后导出数据集').handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  const c7Form = find(body, node => node.tag === 'form');
  assert.ok(c7Form, '导出弹窗打开');
  const c7CaseInputs = findAll(c7Form, node => node.name
    && node.name.indexOf('expected_output_') === 0);
  assert.equal(c7CaseInputs.length, 20, '弹窗金标输入数等于当前页切片 20 条');
  assert.doesNotMatch(body.textContent, /仅导出前 20 条/,
    '当前页导出入参最多 20 条，不出现截断提示');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // -------------------------------------------------------------------------
  // Part D（Task 12 审查修复项 1/2）：导出弹窗异步防护 + 空队列不渲染导出入口
  // -------------------------------------------------------------------------
  const realGetAnnotation = api.getAnnotation;
  const pendingContexts = [];
  api.getAnnotation = () => new Promise(resolve => { pendingContexts.push(resolve); });

  // D1：空标注队列时操作按钮仍在 Sector Header——导出按钮禁用且无 click
  // handler（禁用而非隐藏，保持操作区结构稳定），数据集入口始终可点
  annQueue = { items: [], next_cursor: null };
  await moduleApi.refresh(state('annotations'));
  assert.match(root.textContent, /当前筛选暂无待标注结果/);
  const emptyHeader = find(root, node => node.className === 'panel-actions');
  const disabledExport = find(emptyHeader, node => node.tag === 'button'
    && node.textContent === '审核后导出数据集');
  assert.ok(disabledExport, '空队列仍在 header 渲染导出按钮占位');
  assert.equal(disabledExport.disabled, true, '空队列导出按钮禁用');
  assert.equal(disabledExport.handlers.click, undefined, '禁用按钮无 click handler');
  const headerDatasets = find(emptyHeader, node => node.tag === 'button'
    && node.textContent === '查看数据集列表');
  assert.ok(headerDatasets && headerDatasets.handlers.click,
    '查看数据集列表始终在 header 且可点');

  // D2（修复项 1a）：上下文挂起期间切换视图 → 迟到的导出弹窗不得出现
  annQueue = { items: [baseQueueItem], next_cursor: null };
  await moduleApi.refresh(state('annotations'));
  findButton('审核后导出数据集').handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pendingContexts.length, 1, '导出取上下文已挂起');
  await moduleApi.refresh(state('datasets'));
  pendingContexts.splice(0).forEach(resolve => resolve(annContext));
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(!find(body, node => node.tag === 'form'), '切换视图后迟到的导出弹窗不得出现');

  // D3（修复项 1b）：加载窗口内重复点击 → 仅一个导出弹窗、不重复取数
  await moduleApi.refresh(state('annotations'));
  const exportBtn = findButton('审核后导出数据集');
  exportBtn.handlers.click();
  exportBtn.handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pendingContexts.length, 1, '加载窗口内重复点击不得重复发起上下文取数');
  pendingContexts.splice(0).forEach(resolve => resolve(annContext));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(findAll(body, node => node.tag === 'form').length, 1,
    '加载窗口内重复点击只允许一个导出弹窗');
  api.getAnnotation = realGetAnnotation;
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // -------------------------------------------------------------------------
  // Part E（Task 13/spec 4.5）：概览趋势卡 + 结果筛选游标分页 + review 链接
  // -------------------------------------------------------------------------
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const analyticsParamsHistory = [];
  const resultsParamsHistory = [];
  const reviewParamsHistory = [];
  let analyticsBehavior = 'ok';
  let analyticsResult = null;
  let resultsPage = { items: [], next_cursor: null };
  let resultsBehavior = 'ok';
  let reviewQueuePage = { items: [], next_cursor: null };
  api.getConfig = async () => {
    calls.push(['getConfig']);
    return {
      config: { evaluation_enabled: true, evaluation_sampling_rate: '0.5', evaluation_worker_concurrency: 2 },
      version: 3, updated_at: '2026-11-12T00:00:00+00:00',
    };
  };
  api.overview = async () => {
    calls.push(['overview']);
    return { capacity: { probe_available: false }, budget: {}, evidence_retention_days: 7, experiment_results: {}, producer_states: [] };
  };
  api.getAnalytics = async params => {
    calls.push(['getAnalytics']);
    analyticsParamsHistory.push(params);
    if (analyticsBehavior === 'error') throw new Error('request_failed');
    return analyticsResult;
  };
  api.listResults = async params => {
    calls.push(['listResults']);
    resultsParamsHistory.push(params);
    if (params.cursor && resultsBehavior === 'cursor_invalid') throw new Error('cursor_invalid');
    return resultsPage;
  };
  // Part J（plan-261124 T8）：run-scores 独立端点 stub——请求参数由
  // runParamsHistory 独立断言（与 resultsParamsHistory 互不混用）；
  // cursor_invalid 行为供 J12 使用
  const runParamsHistory = [];
  let runScoresPage = { items: [], next_cursor: null };
  let runScoresBehavior = 'ok';
  api.listRunScores = async params => {
    calls.push(['listRunScores']);
    runParamsHistory.push(params);
    if (params.cursor && runScoresBehavior === 'cursor_invalid') throw new Error('cursor_invalid');
    return runScoresPage;
  };
  // 结果详情默认桩：仅记录调用供“打开弹窗零新请求”计数；返回 null 走
  // 既有非法响应告警路径。各弹窗场景按需覆写（G8c-2 等）。
  api.getResult = async () => {
    calls.push(['getResult']);
    return null;
  };
  api.listReviewQueue = async params => {
    calls.push(['listReviewQueue']);
    reviewParamsHistory.push(params);
    return reviewQueuePage;
  };
  // 实验视图 mock：Part E1 概览 Promise.all 依赖 listExperiments，
  // Part F 对比流程依赖 getExperiment/listExperiments，两者共用此定义；
  // experimentDetail / experimentsList 由各 Part 按场景覆写
  let experimentDetail = null;
  let experimentsList = { items: [], next_cursor: null };
  // 详情加载失败开关：'ok' 默认返回 experimentDetail；'error' 抛错驱动
  // Part F 详情页内联错误路径（禁止用 experimentDetail=null 制造 TypeError）
  let getExperimentBehavior = 'ok';
  api.getExperiment = async id => {
    calls.push(['getExperiment', id]);
    if (getExperimentBehavior === 'error') throw new Error('experiment down');
    return experimentDetail;
  };
  api.listExperiments = async () => {
    calls.push(['listExperiments']);
    return experimentsList;
  };

  // E1) 概览趋势卡：调用 getAnalytics，展示指标/版本/来源/样本数/时间窗；
  //     无值分组显示"暂无有效评分"，不渲染 0% 成功/100% 质量
  analyticsResult = {
    snapshot_at: '2026-11-12T02:00:00+00:00',
    window: { from: '2026-11-05T00:00:00+00:00', to: '2026-11-12T02:00:00+00:00' },
    buckets: [{ date: '2026-11-05', total: 2 }],
    groups: [
      { definition_id: 'agent.answer_relevance', definition_version: 'v1', provenance: 'automatic',
        output_type: 'number', total_count: 5, count: 0, mean: null, min: null, max: null,
        status_counts: { value: 3, skipped: 1, error: 1 }, daily_counts: {} },
      { definition_id: 'kb.recall_at_5', definition_version: 'v2', provenance: 'automatic',
        output_type: 'boolean', total_count: 4, true_count: 3, false_count: 1, true_ratio: 0.75,
        status_counts: { value: 4, skipped: 0, error: 0 }, daily_counts: {} },
    ],
    coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
  };
  await moduleApi.refresh(state('overview'));
  assert.ok(calls.some(c => c[0] === 'getAnalytics'), '趋势卡须调用 getAnalytics');
  assert.match(root.textContent, /评分趋势/);
  assert.match(root.textContent, /统计时间窗/);
  assert.match(root.textContent, /2026-11-05/, '时间窗须展示');
  assert.match(root.textContent, /agent\.answer_relevance/, '指标须展示');
  assert.match(root.textContent, /automatic/, '来源须展示');
  assert.match(root.textContent, /缺少应评估目标总数/, 'coverage unknown 须解释原因');
  assert.match(root.textContent, /暂无有效评分/, '无值 number 分组须显示暂无有效评分');
  assert.match(root.textContent, /75%/, 'boolean 有值分组展示 true_ratio');
  assert.doesNotMatch(root.textContent, /0% 成功/, '不得把无值渲染成 0% 成功');
  assert.doesNotMatch(root.textContent, /100% 质量/, '不得把无值渲染成 100% 质量');

  // E1b) 分析分组为空：显示"暂无有效评分"，不显示 0%
  analyticsResult = {
    snapshot_at: '2026-11-12T02:00:00+00:00',
    window: { from: '2026-11-05T00:00:00+00:00', to: '2026-11-12T02:00:00+00:00' },
    buckets: [{ date: '2026-11-05', total: 0 }],
    groups: [],
    coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
  };
  await moduleApi.refresh(state('overview'));
  assert.match(root.textContent, /暂无有效评分/);
  assert.doesNotMatch(root.textContent, /0%/);

  // E1c) 概览重构：列表接入标准 slice pager（空列表显第 1/1 页、按钮
  // 禁用占位）；备注从列表上方移到下方，按 Sector 分块（对齐安全-概览）。
  const hasClassName = (node, token) => typeof node.className === 'string'
    && node.className.split(/\s+/).includes(token);
  const panelTitles = () => findAll(root, node => node.tag === 'span'
    && hasClassName(node, 'panel-title')).map(node => node.textContent);
  assert.deepEqual(panelTitles(),
    ['评分趋势', '运行配置', '容量与预算'],
    '概览不套标题外壳面板，按 列表 Sector -> 备注 Sector 排序');
  let pagerInfos = findAll(root, node => hasClassName(node, 'evaluations-pager__info'));
  assert.equal(pagerInfos.length, 1, '无 Producer 心跳时仅评分趋势 pager');
  assert.equal(pagerInfos[0].textContent, '第 1/1 页', '空列表显第 1/1 页');
  const overviewPagerButton = label => find(root,
    node => node.tag === 'button' && node.textContent === label);
  assert.equal(overviewPagerButton('上一页').disabled, true, '空列表上一页禁用占位');
  assert.equal(overviewPagerButton('下一页').disabled, true, '空列表下一页禁用占位');
  // 备注保留但下移到列表 Sector 之后
  assert.match(root.textContent, /评估开关/);
  assert.match(root.textContent, /当日 Judge 调用（预算）/);
  assert.match(root.textContent, /证据快照保留/);

  // 25 个分组 -> 2 页 slice 分页：info/切片随翻页同步，回翻可返回首页
  analyticsResult = {
    snapshot_at: '2026-11-12T02:00:00+00:00',
    window: { from: '2026-11-05T00:00:00+00:00', to: '2026-11-12T02:00:00+00:00' },
    groups: Array.from({ length: 25 }, (_, i) => ({
      definition_id: 'm-' + i, definition_version: 'v1', provenance: 'automatic',
      output_type: 'number', total_count: i, count: 1, mean: 1, min: 1, max: 1,
      status_counts: { value: 1 }, daily_counts: {},
    })),
    coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
  };
  await moduleApi.refresh(state('overview'));
  const pagerInfo = () => findAll(root, node => hasClassName(node, 'evaluations-pager__info'))[0];
  assert.equal(pagerInfo().textContent, '第 1/2 页');
  assert.equal(overviewPagerButton('下一页').disabled, false, '首页下一页可用');
  assert.match(root.textContent, /m-0/, '首页含第 1 条');
  assert.doesNotMatch(root.textContent, /m-24/, '首页不含末页条目');
  overviewPagerButton('下一页').handlers.click();
  assert.equal(pagerInfo().textContent, '第 2/2 页', '翻页后 info 同步');
  assert.match(root.textContent, /m-24/, '第二页含末页条目');
  assert.doesNotMatch(root.textContent, /m-0/, '第二页不含首页条目');
  assert.equal(overviewPagerButton('上一页').disabled, false, '第二页上一页可用');
  overviewPagerButton('上一页').handlers.click();
  assert.equal(pagerInfo().textContent, '第 1/2 页', '回翻返回首页');
  // 还原空分组，避免污染后续 Part 的 overview 默认 mock
  analyticsResult = {
    snapshot_at: '2026-11-12T02:00:00+00:00',
    window: { from: '2026-11-05T00:00:00+00:00', to: '2026-11-12T02:00:00+00:00' },
    buckets: [{ date: '2026-11-05', total: 0 }],
    groups: [],
    coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
  };

  // E2) 结果筛选 + 游标分页：首页上一页禁用占位（标准 pager 不隐藏）；
  //     下一页携带 next_cursor；上一页从历史游标栈回退；过滤变更重置游标；
  //     "暂无翻页"提示移除
  //     （注意：响应在每次渲染时取数，翻页按钮捕获当次响应的 next_cursor，
  //     mock 需在点击前更新）
  const pagerButton = (label, scope) =>
    find(scope || root, node => node.tag === 'button' && node.textContent === label);
  const assertPagerState = (label, enabled) => {
    const node = pagerButton(label);
    assert.ok(node, 'pager 须始终渲染按钮: ' + label);
    if (enabled) {
      assert.ok(!node.disabled, label + ' 须可用');
    } else {
      assert.equal(node.disabled, true, label + ' 须禁用');
    }
  };
  const resultRow = {
    result_id: 'res-1', metric_name: 'kb.recall_at_5', provenance: 'automatic',
    session_id: 'source-session-1', target_service: 'n-agent', run_id: 'run-1',
    status: 'value', passed: true, typed_value: 0.8, created_at: '2026-11-12T00:00:00+00:00',
  };
  resultsPage = { items: [resultRow], next_cursor: 'tok2', total_pages: 9 };
  await moduleApi.refresh(state('results'));
  assert.deepEqual(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))), { limit: 20 },
    '首页不得携带游标或过滤');
  assert.match(root.textContent, /来源会话标题一/, '来源会话列展示会话名称');
  assert.doesNotMatch(root.textContent, /source-session-1/, '有会话名称时不再展示会话ID');
  assert.doesNotMatch(root.textContent, /res-1/, '结果ID移到详情');
  const resultHeaders = () => findAll(root, node => node.tag === 'th').map(node => node.textContent);
  const onlineResultHeaders = resultHeaders();
  assert.ok(find(root, node => node.tag === 'a'
    && node.href === '/observations/sessions/source-session-1'
    && node.textContent === '来源会话标题一'), '会话列展示会话名称并保留直达链接');
  // 状态口径备注收进"结果"标题 hover tips（多行），列表下不再有备注块
  assert.ok(find(root, node => typeof node.className === 'string'
    && node.className.split(/\s+/).includes('panel-tips')
    && /质量不通过\/通过来自 boolean 或阈值判定/.test(node.textContent)
    && /unlinked 为目标无真实身份，不创建悬空 Score/.test(node.textContent)
    && node.textContent.includes('\n')),
    '结果页标题 hover tips 含多行状态口径');
  assert.equal(find(root, node => typeof node.className === 'string'
    && node.className.split(/\s+/).includes('evaluations-note')
    && /状态口径/.test(node.textContent)), undefined,
    '列表下不再渲染状态口径备注块');
  assert.doesNotMatch(root.textContent, /暂无翻页/, '固定 50 条"暂无翻页"提示须移除');
  assertPagerState('上一页', false);
  assertPagerState('下一页', true);
  assert.match(root.textContent, /第 1\/9 页/, '使用后端总页数');
  resultsPage = { items: [resultRow], next_cursor: 'tok3', total_pages: 9 };
  await findButton('下一页', root).handlers.click();
  await flush();
  assert.equal(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))).cursor, 'tok2', '下一页携带游标');
  assert.match(root.textContent, /第 2\/9 页/, '总页数不随前进变化');
  resultsPage = { items: [resultRow], next_cursor: null };
  await findButton('下一页', root).handlers.click();
  await flush();
  assert.equal(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))).cursor, 'tok3');
  assertPagerState('下一页', false);
  await findButton('上一页', root).handlers.click();
  await flush();
  assert.equal(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))).cursor, 'tok2', '上一页从游标栈回退');
  await findButton('上一页', root).handlers.click();
  await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))), { limit: 20 }, '回到首页不携带游标');
  assertPagerState('上一页', false);

  // E2b) 过滤维度（时间/目标类型/DefinitionKey/provenance/状态）进入查询；
  //      过滤变更重置游标；跨渲染保留用户选择
  resultsPage = { items: [resultRow], next_cursor: 'tok2' };
  await moduleApi.refresh(state('results'));
  await findButton('下一页', root).handlers.click();
  await flush();
  assert.equal(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))).cursor, 'tok2');
  resultsPage = { items: [resultRow], next_cursor: null };
  const fromInput = find(root, node => node.name === 'results_created_from' && node.handlers.change);
  assert.ok(fromInput, '缺少开始时间筛选控件');
  fromInput.value = '2026-11-01T00:00:00+00:00';
  await fromInput.handlers.change();
  await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))),
    { limit: 20, created_from: '2026-11-01T00:00:00+00:00' }, '过滤变更重置游标');
  const toInput = find(root, node => node.name === 'results_created_to' && node.handlers.change);
  assert.ok(toInput, '缺少结束时间筛选控件');
  toInput.value = '2026-11-12T00:00:00+00:00';
  await toInput.handlers.change();
  await flush();
  const kindFilter = find(root, node => node.name === 'results_target_kind' && node.handlers.change);
  assert.ok(kindFilter, '缺少目标类型筛选控件');
  kindFilter.value = 'agent_run';
  await kindFilter.handlers.change();
  await flush();
  const defFilter = find(root, node => node.name === 'results_definition_id' && node.handlers.change);
  assert.ok(defFilter, '缺少 DefinitionKey 筛选控件');
  defFilter.value = 'kb.recall_at_5';
  await defFilter.handlers.change();
  await flush();
  const provFilter = find(root, node => node.name === 'results_provenance' && node.handlers.change);
  assert.ok(provFilter, '缺少 provenance 筛选控件');
  provFilter.value = 'automatic';
  await provFilter.handlers.change();
  await flush();
  const statusFilter = find(root, node => node.name === 'results_status' && node.handlers.change);
  assert.ok(statusFilter, '缺少状态筛选控件');
  statusFilter.value = 'value';
  await statusFilter.handlers.change();
  await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))), {
    limit: 20,
    created_from: '2026-11-01T00:00:00+00:00',
    created_to: '2026-11-12T00:00:00+00:00',
    target_kind: 'agent_run',
    definition_id: 'kb.recall_at_5',
    provenance: 'automatic',
    status: 'value',
  }, '全部过滤维度进入查询且跨渲染保留');

  // E2c) 游标失效（422 cursor_invalid）：提示游标失效并提供重新查询
  //      （重置游标、保留过滤），不静默重试
  resultsPage = { items: [resultRow], next_cursor: 'tok2' };
  await moduleApi.refresh(state('results'));
  resultsBehavior = 'cursor_invalid';
  await findButton('下一页', root).handlers.click();
  await flush();
  resultsBehavior = 'ok';
  assert.match(root.textContent, /游标已失效|游标失效/);
  assert.match(root.textContent, /重新查询/);
  await findButton('重新查询', root).handlers.click();
  await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))), {
    limit: 20,
    created_from: '2026-11-01T00:00:00+00:00',
    created_to: '2026-11-12T00:00:00+00:00',
    target_kind: 'agent_run',
    definition_id: 'kb.recall_at_5',
    provenance: 'automatic',
    status: 'value',
  }, '重新查询保留过滤并重置游标');

  // E2d) 空第二页可回退：items 为空仍渲染"上一页"，点击后回到首页
  resultsPage = { items: [resultRow], next_cursor: 'tok2' };
  await moduleApi.refresh(state('results'));
  resultsPage = { items: [], next_cursor: null };
  await findButton('下一页', root).handlers.click();
  await flush();
  assert.match(root.textContent, /当前分页无结果，请返回上一页/, '空第二页展示分页空态');
  const prevOnEmpty = findButton('上一页', root);
  assert.ok(prevOnEmpty, '空第二页仍须渲染上一页按钮可回退');
  resultsPage = { items: [resultRow], next_cursor: 'tok2' };
  await prevOnEmpty.handlers.click();
  await flush();
  assert.equal(JSON.parse(JSON.stringify(resultsParamsHistory.at(-1))).cursor, undefined,
    '空页上一页回退到首页不携带游标');
  assert.match(root.textContent, /来源会话标题一/, '回退后重新渲染结果列表');

  assert.equal(find(root, node => node.name === 'results_evaluation_scene'), undefined,
    '入口固定场景，不提供跨场景筛选');
  assert.equal(find(root, node => node.name === 'results_experiment_id'), undefined,
    '线上页面不提供实验筛选');

  // 实验评分使用独立接口，深链限定实验，筛选与线上页面隔离。
  const experimentResultParams = [];
  const oldExperimentList = api.listExperiments;
  api.listExperiments = async () => ({ items: [
    { experiment_id: 'exp-scoped', dataset_id: 'ds', dataset_version: 'v1' },
  ] });
  api.listExperimentResults = async params => {
    experimentResultParams.push({ ...params });
    return { items: [
      { ...resultRow, experiment_id: 'exp-scoped' },
      { ...resultRow, result_id: 'missing-identity', session_id: null },
      { ...resultRow, result_id: 'external-identity', session_id: 'external-session', target_service: 'n-kb' },
    ], next_cursor: 'exp-next', total_pages: 5 };
  };
  context.location = { search: '?experiment_id=exp-scoped' };
  context.URLSearchParams = URLSearchParams;
  const onlineCallCount = resultsParamsHistory.length;
  await moduleApi.refresh(state('experiment-results'));
  assert.deepEqual(resultHeaders(), onlineResultHeaders, '两个评分列表列结构与顺序完全一致');
  assert.match(root.textContent, /未关联会话/);
  assert.match(root.textContent, /external-session/);
  assert.equal(find(root, node => node.tag === 'a'
    && node.href === '/observations/sessions/external-session'), undefined, '外部服务会话不得误链本地');
  assert.equal(resultsParamsHistory.length, onlineCallCount, '实验页面不得调用线上结果接口');
  assert.deepEqual(experimentResultParams.at(-1), { limit: 20, experiment_id: 'exp-scoped' });
  const experimentFilter = () => find(root, node => node.name === 'results_experiment_id');
  assert.equal(experimentFilter().getAttribute('data-value'), 'exp-scoped', '深链选中实验');
  assert.equal(find(root, node => node.name === 'results_definition_id').value, '', '不继承线上筛选');
  assert.match(root.textContent, /第 1\/5 页/);
  await findButton('下一页', root).handlers.click();
  await flush();
  assert.equal(experimentResultParams.at(-1).cursor, 'exp-next');
  experimentFilter().value = '';
  await experimentFilter().handlers.change();
  await flush();
  assert.deepEqual(experimentResultParams.at(-1), { limit: 20 }, '改选全部实验清空游标和实验 ID');
  context.location.search = '';
  await moduleApi.refresh(state('results'));
  assert.equal(resultsParamsHistory.at(-1).experiment_id, undefined);
  assert.equal(find(root, node => node.name === 'results_definition_id').value, 'kb.recall_at_5', '线上保留自己的筛选');
  api.listExperiments = oldExperimentList;

  // E3) review 兼容视图：含"前往人工标注"链接（href /evaluations/annotations）
  reviewQueuePage = {
    items: [{ result_id: 'res-rev-1', metric_name: 'kb.recall_at_5', provenance: 'automatic',
      query: 'q', typed_value: 0.1, created_at: '2026-11-12T00:00:00+00:00' }],
    next_cursor: null,
  };
  await moduleApi.refresh(state('review'));
  assert.ok(calls.some(c => c[0] === 'listReviewQueue'));
  const annotateLink = find(root, node => node.tag === 'a' && node.href === '/evaluations/annotations');
  assert.ok(annotateLink, 'review 兼容视图须提供前往人工标注链接');
  assert.equal(annotateLink.textContent, '前往人工标注');

  // -------------------------------------------------------------------------
  // Part F（Task 13/spec 4.6）：实验对比入口 + 基线选择 + 可选策略 JSON +
  // 描述性/四态结论渲染 + 不可比 422 差异维度展示
  // -------------------------------------------------------------------------
  const experimentDetailFor = (id, datasetId, version) => ({
    experiment: { experiment_id: id, dataset_id: datasetId, dataset_version: version,
      mode: 'replay', status: 'completed', created_at: '2026-11-12T00:00:00+00:00' },
    coverage: { results_total: 4, value_results: 4, error_or_skipped_results: 0, scan_truncated: false },
    distribution: {}, delivery_status: {}, baseline: null, gate_report_ref: null,
  });
  experimentDetail = experimentDetailFor('exp-1', 'ds-1', 'v1');
  experimentsList = { items: [
    // display_status：服务端按账本聚合派生的封闭词表展示状态（原始
    // status 不回写恒 created，前端优先渲染 display_status，缺失回落
    // 原始 status）
    { experiment_id: 'exp-1', dataset_id: 'ds-1', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '', display_status: '已完成', result_count: 3 },
    { experiment_id: 'exp-2', dataset_id: 'ds-1', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' },
    { experiment_id: 'exp-3', dataset_id: 'ds-2', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' },
    // 执行任务列（PRD 270102）：execute 模式行附 execution 反查结果；
    // ds-9 避免进入上方对比基线候选（仅同 ds-1/v1 可选）
    { experiment_id: 'exp-4', dataset_id: 'ds-9', dataset_version: 'v1', mode: 'execute', status: 'completed', created_at: '',
      execution: { execution_id: 'exec-9', name: '评估实验 2027-01-02 21:05:44' } },
    { experiment_id: 'exp-5', dataset_id: 'ds-9', dataset_version: 'v1', mode: 'execute', status: 'created', created_at: '',
      display_status: '执行中', result_count: 0, execution: null },
  ], next_cursor: null };
  // getExperiment / listExperiments mock 已在 Part E 统一定义（Part E1 与
  // Part F 共同依赖），此处仅覆写返回数据，不重复绑定
  const compareCalls = [];
  let compareResult = null;
  let compareBehavior = 'ok';
  api.compareExperiments = async payload => {
    calls.push(['compareExperiments']);
    compareCalls.push(payload);
    if (compareBehavior === 'incomparable') {
      const err = new Error('incomparable_experiments');
      err.data = { error: { code: 'incomparable_experiments', diff_dimensions: {
        dataset_id: true, dataset_version: false, dataset_hash: true } } };
      throw err;
    }
    return compareResult;
  };

  await moduleApi.refresh(state('experiments'));
  assert.match(root.textContent, /exp-1/);
  assert.ok(find(root, node => node.tag === 'a'
    && node.href === '/evaluations/experiment-results?experiment_id=exp-1'),
    '实验汇总提供限定实验的评分明细链接');
  // 执行任务列：execute+有执行 -> 名称链接执行详情页；replay 与 execute
  // 无关联执行 -> '-'；表头新增执行任务列
  const experimentHeaders = findAll(root, node => node.tag === 'th').map(node => node.textContent);
  assert.ok(experimentHeaders.includes('执行任务'), '实验汇总表头含执行任务列');
  const execTaskLink = find(root, node => node.tag === 'a'
    && node.href === '/evaluations/executions/exec-9');
  assert.ok(execTaskLink, 'execute 模式执行任务列链接执行详情页');
  assert.equal(execTaskLink.textContent, '评估实验 2027-01-02 21:05:44',
    '执行任务列取值实验名称');
  const experimentRows = findAll(root, node => node.tag === 'tr'
    && node.parentElement && node.parentElement.tag === 'tbody');
  assert.equal(experimentRows.length, 5, '实验汇总渲染全部行');
  const dashAtExecTask = experimentRows.filter(row => {
    const cells = row.children.filter(node => node.tag === 'td');
    return cells.length === 7 && cells[3].textContent === '-';
  });
  assert.equal(dashAtExecTask.length, 4,
    'replay 与无关联执行的行执行任务列取值 -');
  // 状态列：优先渲染服务端派生的 display_status 封闭词表（已完成/执行中/
  // 未执行/无结果），缺失回落原始 status；不读 result_count 派生。
  // 按表格行第 5 列徽章精确断言（文案 + 变体类），避免 root 内其它徽章干扰
  const statusBadges = experimentRows.map(row => {
    const cells = row.children.filter(node => node.tag === 'td');
    return find(cells[4], node => node.tag === 'span'
      && /(^| )badge( |$)/.test(node.className));
  });
  assert.deepEqual(JSON.parse(JSON.stringify(statusBadges.map(b => b.textContent))),
    ['已完成', 'completed', 'completed', 'completed', '执行中'],
    '状态列按 display_status 渲染，缺失回落原始 status');
  assert.ok(/badge--success/.test(statusBadges[0].className),
    'display_status=已完成 行渲染 success 变体徽章');
  assert.ok(/badge--warning/.test(statusBadges[4].className),
    'display_status=执行中 行渲染 warning 变体徽章');
  assert.ok(/badge--warning/.test(statusBadges[1].className),
    '回落原始 status 的行渲染 warning 变体徽章');
  // F 段详情页面化用例统一装桩：记录导航、固定 pathname、连接 root；
  // finally 恢复现场，避免影响后续 Part
  const savedF = { location: context.location, connected: connectedBody,
    navigation: context.NAGENT.navigation, list: experimentsList, detail: experimentDetail };
  const navigations = [];
  try {
    context.location = { pathname: '/evaluations/experiments', search: '' };
    context.NAGENT.navigation = { navigatePath: path => navigations.push(path) };

  const beforeClick = body.children.slice();
  calls.length = 0; navigations.length = 0;
  // 操作列按钮 270102 已由「详情」更名为「实验详情」
  await findButton('实验详情', root).handlers.click();
  await flush();
  assert.deepEqual(JSON.parse(JSON.stringify(navigations)),
    ['/evaluations/experiments/exp-1'], '行详情按钮跳实验详情页 URL');
  assert.equal(calls.filter(c => c[0] === 'getExperiment').length, 0,
    '行点击只导航，不发详情请求');
  assert.equal(body.children.length, beforeClick.length);
  assert.ok(beforeClick.every((child, i) => body.children[i] === child));

  // F-C) 对比基线入口（PRD 270102）：实验汇总操作列直接打开既有对比弹窗
  const compareEntry = findButton('对比基线', root);
  assert.ok(compareEntry, '实验汇总操作列须提供对比基线入口');
  await compareEntry.handlers.click();
  await flush();
  const compareForm = find(body, node => node.tag === 'form');
  assert.ok(compareForm, '对比弹窗未打开');
  const baselineOptions = findAll(compareForm, node => node.tag === 'option').map(o => o.value);
  assert.deepEqual(JSON.parse(JSON.stringify(baselineOptions)), ['exp-2'],
    '基线选项仅同 dataset_id 同版本且排除自身');
  const policyInput = find(compareForm, node => node.name === 'compare_policy');
  assert.ok(policyInput, '对比弹窗须提供可选策略 JSON 输入');

  // F1) 非法策略 JSON：提示且不发请求
  policyInput.value = '{bad json';
  await compareForm.handlers.submit({ preventDefault() {} });
  await flush();
  assert.equal(compareCalls.length, 0, '非法策略 JSON 不得发请求');
  assert.match(body.textContent, /JSON 格式不正确/);

  // F2) 无策略描述性对比：渲染配对指标/差值/分母依据，不渲染门禁结论
  policyInput.value = '';
  const descResult = {
    evidence_basis: 'ledger_reconstruction', denominator_basis: 'observed',
    candidate: { experiment_id: 'exp-1', dataset_id: 'ds-1', dataset_version: 'v1', dataset_hash: 'h1' },
    baseline: { experiment_id: 'exp-2', dataset_id: 'ds-1', dataset_version: 'v1', dataset_hash: 'h1' },
    metrics: [{ metric_name: 'kb.recall_at_5',
      candidate: { value_count: 3, macro_value: 0.6, denominator: 4, missing_count: 1, error_count: 0 },
      baseline: { value_count: 3, macro_value: 0.5, denominator: 4, missing_count: 1, error_count: 0 },
      paired_cases: 2, diff: 0.1, paired_ci_lower: 0.02 }],
    delivery_status_counts: {},
  };
  compareResult = descResult;
  await compareForm.handlers.submit({ preventDefault() {} });
  await flush();
  assert.equal(compareCalls.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(compareCalls[0])),
    { candidate_id: 'exp-1', baseline_id: 'exp-2' }, '无策略时载荷不携带 policy');
  assert.match(body.textContent, /kb\.recall_at_5/, '描述性对比须展示配对指标');
  assert.match(body.textContent, /0\.1/, '描述性对比须展示配对差值');
  assert.match(body.textContent, /observed/, '须展示分母依据');
  assert.doesNotMatch(body.textContent, /gate_pass|gate_fail|质量通过|质量不通过（/,
    '无策略不得渲染四态门禁结论');

  // F3) 有策略：渲染四态结论/原因/策略指纹
  policyInput.value = '{"schema_version":"1","thresholds":{}}';
  compareResult = Object.assign({}, descResult, {
    policy_fingerprint: 'fp-1',
    conclusion: { state: 'gate_pass', reasons: ['coverage:ok'], metrics: [],
      policy_version: '1', insufficient_data: false, experiment_id: 'exp-1',
      baseline_experiment_id: 'exp-2', delivery_status_counts: {}, denominator_basis: 'observed' },
  });
  await compareForm.handlers.submit({ preventDefault() {} });
  await flush();
  assert.equal(compareCalls.length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(compareCalls[1].policy)),
    { schema_version: '1', thresholds: {} }, '合法策略 JSON 随载荷提交');
  assert.match(body.textContent, /gate_pass/, '有策略须渲染四态结论');
  assert.match(body.textContent, /coverage:ok/, '结论原因须展示');
  assert.match(body.textContent, /fp-1/, '策略指纹须展示');

  // F4) 不可比 422：展示差异维度（dataset_id/version/hash）并保留输入
  compareBehavior = 'incomparable';
  await compareForm.handlers.submit({ preventDefault() {} });
  await flush();
  compareBehavior = 'ok';
  assert.match(body.textContent, /不可比/);
  assert.match(body.textContent, /dataset_id/, '差异维度须逐项展示');
  assert.match(body.textContent, /dataset_version/, '差异维度须逐项展示');
  assert.match(body.textContent, /dataset_hash/, '差异维度须逐项展示');
  assert.equal(find(compareForm, node => node.name === 'compare_policy').value,
    '{"schema_version":"1","thresholds":{}}', '422 后策略输入保留');
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
  await flush();
  assert.equal(findButton('对比基线', root), compareEntry, '关闭对比后汇总保留对比基线入口');
  assert.ok(!find(body, node => node === compareForm));

  // F-D) 深链详情页：连接 root 模拟页面容器，pathname 驱动 init 分流；
  // 详情页不提供底部操作按钮（评分明细/对比基线入口收敛到实验汇总操作列）
  connectedBody = root;
  context.location.pathname = '/evaluations/experiments/exp-1';
  await moduleApi.init(state('experiments'));
  for (const value of ['实验详情', 'exp-1', 'completed', 'ds-1/v1', 'replay',
    '2026', 'Baseline：-', 'Gate 报告引用：-', '覆盖率（结果数）：4',
    '其中有值结果：4', '异常/跳过结果：0', '暂无投递', '口径说明']) {
    assert.ok(root.textContent.includes(value), value);
  }
  assert.ok(!root.textContent.includes('指标分布'));
  assert.ok(!findButton('关闭', root));
  await flush();
  assert.ok(calls.some(c => c[0] === 'getExperiment' && c[1] === 'exp-1'),
    '详情页调用 getExperiment');
  assert.ok(findButton('返回列表', root), '详情页提供返回列表');
  assert.ok(!find(root, node => node.tag === 'a'
    && node.href === '/evaluations/experiment-results?experiment_id=exp-1'),
    '实验详情不提供底部评分明细链接');
  assert.ok(!findButton('对比基线', root), '实验详情不提供对比基线按钮');
  assert.ok(!findButton('与基线对比', root), '实验详情不保留旧与基线对比按钮');
  context.location.pathname = '/evaluations/experiments';

  // F-R) 编码往返：非 ASCII/特殊字符 ID 全链路还原
  const savedList = experimentsList;
  const savedDetail = experimentDetail;
  experimentsList = { items: [
    { experiment_id: '甲?#%2F', dataset_id: 'ds-1', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' },
  ], next_cursor: null };
  await moduleApi.refresh(state('experiments'));
  const encodedId = encodeURIComponent('甲?#%2F');
  assert.equal(encodedId, '%E7%94%B2%3F%23%252F', '编码锚定');
  const roundRowBtn = find(root, node => node.tag === 'button'
    && node.textContent === '实验详情' && node.handlers.click);
  assert.ok(roundRowBtn, '特殊字符 ID 行仍提供详情按钮');
  assert.ok(find(root, node => node.tag === 'a'
    && node.href === '/evaluations/experiment-results?experiment_id=' + encodedId),
    '评分明细查询串编码');
  calls.length = 0; navigations.length = 0;
  await roundRowBtn.handlers.click();
  assert.deepEqual(JSON.parse(JSON.stringify(navigations)),
    ['/evaluations/experiments/' + encodedId], '导航路径编码');
  experimentDetail = experimentDetailFor('甲?#%2F', 'ds-1', 'v1');
  context.location.pathname = '/evaluations/experiments/' + encodedId;
  await moduleApi.refresh(state('experiments'));
  await flush();
  assert.ok(calls.some(c => c[0] === 'getExperiment' && c[1] === '甲?#%2F'),
    'API 入参还原为解码原值');
  assert.ok(!find(root, node => node.tag === 'a'
    && node.href === '/evaluations/experiment-results?experiment_id=' + encodedId),
    '详情页无底部评分明细链接');
  assert.ok(!findButton('对比基线', root), '详情页无对比基线按钮');
  experimentsList = savedList;
  experimentDetail = savedDetail;

  // F-E) 无效路径段：路径错误 UI，零详情请求
  calls.length = 0;
  for (const seg of ['%ZZ', '%20', 'a%2Fb', '%2E', '%2E%2E']) {
    navigations.length = 0;
    context.location.pathname = '/evaluations/experiments/' + seg;
    await moduleApi.refresh(state('experiments'));
    assert.match(root.textContent, /实验详情路径无效/, seg + ' 按无效段处理');
    assert.equal(calls.filter(c => c[0] === 'getExperiment').length, 0,
      seg + ' 不发详情请求');
    await findButton('返回列表', root).handlers.click();
    assert.deepEqual(navigations, ['/evaluations/experiments']);
  }

  // F-F) 详情加载失败：内联错误 + 重新加载，无全局 alert
  const alertCountF = alerts.length;
  const bodyCountF = body.children.length;
  getExperimentBehavior = 'error';
  calls.length = 0;
  context.location.pathname = '/evaluations/experiments/exp-1';
  await moduleApi.refresh(state('experiments'));
  await flush();
  assert.match(root.textContent, /实验详情加载失败/);
  assert.match(root.textContent, /experiment down/);
  assert.ok(find(root, n => hasClassName(n, 'error-state')));
  assert.ok(findButton('返回列表', root));
  assert.equal(alerts.length, alertCountF);
  assert.equal(body.children.length, bodyCountF);
  const detailCallsF = () => calls.filter(c => c[0] === 'getExperiment').map(c => c[1]);
  assert.deepEqual(detailCallsF(), ['exp-1']);
  assert.ok(findButton('重新加载', root), '失败提供重新加载');
  getExperimentBehavior = 'ok';
  await findButton('重新加载', root).handlers.click();
  await flush();
  assert.ok(findButton('返回列表', root)
    && !findButton('重新加载', root), '重新加载成功后恢复详情内容');
  assert.deepEqual(detailCallsF(), ['exp-1', 'exp-1']);
  assert.doesNotMatch(root.textContent, /experiment down|实验详情加载失败/);
  assert.ok(!findButton('重新加载', root));

  } finally {
    connectedBody = savedF.connected;
    context.location = savedF.location;
    if (savedF.navigation === undefined) delete context.NAGENT.navigation;
    else context.NAGENT.navigation = savedF.navigation;
    experimentsList = savedF.list;
    experimentDetail = savedF.detail;
    getExperimentBehavior = 'ok';
  }

  // -------------------------------------------------------------------------
  // Part G：FE 规范共享 helper 行为合同（spec-261112 T1）
  // -------------------------------------------------------------------------
  // G0) Element 属性桩可用
  const probe = new Element('button');
  probe.setAttribute('aria-pressed', 'true');
  assert.equal(probe.getAttribute('aria-pressed'), 'true');
  assert.equal(probe.getAttribute('missing-attr'), null);

  // 独立 vm 上下文：仅替换模块导出点暴露私有 helper，不修改生产公开接口；
  // 尚未存在的函数以 typeof 守卫暴露 undefined，避免 ReferenceError 冒充 RED。
  const exportMarker = 'namespace.evaluations = { init: init, refresh: refresh, activate: init, deactivate: deactivate };';
  const rawHelperSource = fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8');
  assert.ok(rawHelperSource.includes(exportMarker), '模块导出点须保持可替换');
  const helperSource = rawHelperSource.replace(exportMarker, `namespace.evaluations = {
      init: init, refresh: refresh, activate: init, deactivate: deactivate,
      formatNumber: typeof formatNumber === 'function' ? formatNumber : undefined,
      table: typeof table === 'function' ? table : undefined,
      titleGroup: typeof titleGroup === 'function' ? titleGroup : undefined,
      sectionPanel: typeof sectionPanel === 'function' ? sectionPanel : undefined,
      showLoading: typeof showLoading === 'function' ? showLoading : undefined,
      disabledButton: typeof disabledButton === 'function' ? disabledButton : undefined,
      filterBar: typeof filterBar === 'function' ? filterBar : undefined,
      filterItem: typeof filterItem === 'function' ? filterItem : undefined,
      choiceGroup: typeof choiceGroup === 'function' ? choiceGroup : undefined,
      scrollTable: typeof scrollTable === 'function' ? scrollTable : undefined,
      compareDatasetVersions: typeof compareDatasetVersions === 'function' ? compareDatasetVersions : undefined,
      groupDatasetItems: typeof groupDatasetItems === 'function' ? groupDatasetItems : undefined,
      pagerBar: typeof pagerBar === 'function' ? pagerBar : undefined,
      slicePage: typeof slicePage === 'function' ? slicePage : undefined,
      LIST_PAGE_SIZE: typeof LIST_PAGE_SIZE === 'number' ? LIST_PAGE_SIZE : undefined,
      REVIEW_WINDOW_LIMIT: typeof REVIEW_WINDOW_LIMIT === 'number' ? REVIEW_WINDOW_LIMIT : undefined,
    };`);
  const helperRoot = new Element();
  const helperContext = {
    Node: Element,
    document: {
      getElementById: () => helperRoot,
      createElement: tag => new Element(tag),
      body: new Element(),
    },
    NAGENT: {
      api: { evaluations: new Proxy({}, { get: () => async () => ({}) }) },
      // 镜像生产 management-ui.js 的 ui.el（设置 className）
      ui: {
        el: (tag, className) => {
          const node = new Element(tag);
          if (className) node.className = className;
          return node;
        },
      },
    },
  };
  helperContext.window = helperContext;
  vm.runInNewContext(helperSource, helperContext);
  const helpers = helperContext.NAGENT.evaluations;

  // G0b) 共享 helper 存在性
  for (const name of ['formatNumber', 'table', 'titleGroup', 'sectionPanel', 'showLoading',
    'disabledButton', 'filterBar', 'filterItem', 'choiceGroup', 'scrollTable']) {
    assert.equal(typeof helpers[name], 'function', '缺少共享 helper: ' + name);
  }

  // G0c) 共享分页 helper：统一组件、每页 20、两模式文案、占位/禁用/回调
  assert.equal(typeof helpers.pagerBar, 'function', '缺少共享 helper: pagerBar');
  assert.equal(typeof helpers.slicePage, 'function', '缺少共享 helper: slicePage');
  assert.equal(helpers.LIST_PAGE_SIZE, 20, '评估域统一每页 20 条');
  assert.equal(helpers.REVIEW_WINDOW_LIMIT, 50, '待复核窗口常量保持 50');
  {
    // 统一 info 文案 第 N/M 页（斜杠无空格），两按钮始终占位
    const sliceBar = helpers.pagerBar({ pageIndex: 0, hasPrev: false, hasNext: true,
      totalPages: 3, onPrev() {}, onNext() {} });
    assert.equal(sliceBar.className, 'evaluations-pager');
    assert.match(sliceBar.textContent, /第 1\/3 页/);
    const sliceButtons = findAll(sliceBar, n => n.tag === 'button');
    assert.equal(sliceButtons.length, 2, '翻页按钮始终占位');
    assert.deepEqual(sliceButtons.map(b => b.textContent), ['上一页', '下一页']);
    assert.equal(sliceButtons[0].disabled, true, '首页上一页禁用');
    assert.equal(sliceButtons[0].handlers.click, undefined, '禁用按钮无 click handler');
    assert.equal(sliceButtons[1].disabled, false);
    // cursor 模式：无真实总页数时只展示当前页，不把页数下界当总数。
    const cursorBar = helpers.pagerBar({ pageIndex: 1, hasPrev: true, hasNext: false,
      onPrev() {}, onNext() {} });
    assert.equal(findAll(cursorBar, n => hasClassName(n, 'evaluations-pager__info'))[0].textContent, '第 2 页');
    const cursorMoreBar = helpers.pagerBar({ pageIndex: 0, hasPrev: false, hasNext: true,
      onPrev() {}, onNext() {} });
    assert.equal(findAll(cursorMoreBar, n => hasClassName(n, 'evaluations-pager__info'))[0].textContent, '第 1 页');
    const sixthPage = helpers.pagerBar({ pageIndex: 5, hasPrev: true, hasNext: true,
      onPrev() {}, onNext() {} });
    assert.equal(findAll(sixthPage, n => hasClassName(n, 'evaluations-pager__info'))[0].textContent, '第 6 页');
    const countedSixth = helpers.pagerBar({ pageIndex: 5, totalPages: 38,
      hasPrev: true, hasNext: true, onPrev() {}, onNext() {} });
    assert.equal(findAll(countedSixth, n => hasClassName(n, 'evaluations-pager__info'))[0].textContent, '第 6/38 页');
    const cursorButtons = findAll(cursorBar, n => n.tag === 'button');
    assert.equal(cursorButtons[1].disabled, true, '末页下一页禁用');
    assert.equal(cursorButtons[1].handlers.click, undefined);
    // 回调接线
    let clicked = null;
    const bar = helpers.pagerBar({ pageIndex: 0, hasPrev: false, hasNext: true,
      totalPages: 2, onPrev() { clicked = 'prev'; }, onNext() { clicked = 'next'; } });
    findAll(bar, n => n.tag === 'button' && n.textContent === '下一页')[0].handlers.click();
    assert.equal(clicked, 'next');
    findAll(bar, n => n.tag === 'button' && n.textContent === '上一页')[0]; // 禁用项存在
  }
  {
    // slicePage：切片边界、空数组总页数为 1（杜绝 1/0）、页码夹紧由调用方处理
    const empty = helpers.slicePage([], 0);
    assert.equal(empty.totalPages, 1);
    assert.deepEqual(empty.pageItems, []);
    const twenty = Array.from({ length: 20 }, (_, i) => i);
    assert.equal(helpers.slicePage(twenty, 0).totalPages, 1);
    const twentyOne = Array.from({ length: 21 }, (_, i) => i);
    const first = helpers.slicePage(twentyOne, 0);
    assert.equal(first.totalPages, 2);
    assert.equal(first.pageItems.length, 20);
    const second = helpers.slicePage(twentyOne, 1);
    assert.deepEqual(second.pageItems, [20]);
    const fortyOne = Array.from({ length: 41 }, (_, i) => i);
    assert.equal(helpers.slicePage(fortyOne, 0).totalPages, 3);
    assert.equal(helpers.slicePage(fortyOne, 2).pageItems.length, 1);
  }

  // G1-helper) formatNumber：千分位/小数精度/假零拒绝/完整边界
  assert.equal(helpers.formatNumber(0), '0');
  assert.equal(helpers.formatNumber(1234), '1,234', '整数不补小数');
  assert.equal(helpers.formatNumber(1000000), '1,000,000');
  assert.equal(helpers.formatNumber(-1234.5), '-1,234.5');
  assert.equal(helpers.formatNumber(1234.5), '1,234.5');
  assert.equal(helpers.formatNumber(0.00001), '0.00001', '微小差值不得被三位小数舍入成零');
  for (const bad of [null, undefined, '', '   ', true, false, {}, '-', NaN, Infinity, -Infinity]) {
    assert.equal(helpers.formatNumber(bad), '-', '非法值须回落 -: ' + String(bad));
  }
  assert.equal(helpers.formatNumber('1234.5'), '1,234.5');
  assert.equal(helpers.formatNumber('-1234.5'), '-1,234.5');
  assert.equal(helpers.formatNumber('1e3'), '1,000');
  assert.equal(helpers.formatNumber('.5'), '0.5');
  assert.equal(helpers.formatNumber('0x10'), '-', '非十进制字符串拒绝');
  assert.equal(helpers.formatNumber('12abc'), '-');

  // G2-helper) table：对象表头 numeric/tip、字符串表头兼容、Node 单元格不格式化
  const badgeNode = new Element('span');
  badgeNode.textContent = 'badge-x';
  const tbl = helpers.table(
    ['名称', { label: '数量', numeric: true }, { label: '状态', tip: '状态说明' }, '混合'],
    [['a', 1234.5, '通过', badgeNode], ['b', null, '-', 'text']]);
  const ths = findAll(tbl, node => node.tag === 'th');
  assert.equal(ths.length, 4);
  ths.forEach(th => assert.equal(th.getAttribute('scope'), 'col', 'th 须声明 scope=col'));
  assert.equal(ths[0].textContent, '名称', '字符串表头完全兼容');
  assert.equal(ths[1].className, 'document-table__numeric');
  assert.equal(ths[1].textContent, '数量');
  const headerTip = find(ths[2], node => node.attributes.role === 'tooltip');
  assert.ok(headerTip, '表头 tip 走 titleGroup tooltip');
  assert.match(ths[2].textContent, /状态说明/);
  const tds = findAll(tbl, node => node.tag === 'td');
  assert.equal(tds[1].className, 'document-table__numeric');
  assert.equal(tds[1].textContent, '1,234.5');
  assert.equal(tds[5].className, 'document-table__numeric', 'null 数值单元格仍保留 numeric 列样式');
  assert.equal(tds[5].textContent, '-');
  assert.equal(tds[3].children[0], badgeNode, 'Node 单元格保持对象身份，不转字符串');
  assert.equal(tds[7].textContent, 'text', '混合语义文本列不格式化');
  assert.equal(tds[7].className, undefined, '混合语义文本列不加 numeric 类');

  // G3-helper) titleGroup：span 根、tooltip 唯一 id、无 tip 无焦点停靠
  const withTip = helpers.titleGroup('标题', '说明文本');
  assert.equal(withTip.tag, 'span');
  assert.equal(withTip.children[0].className, 'panel-title');
  const tip = find(withTip, node => node.attributes.role === 'tooltip');
  assert.ok(tip);
  assert.match(tip.id, /^evaluations-tip-\d+$/);
  assert.equal(tip.textContent, '说明文本');
  assert.equal(withTip.getAttribute('aria-describedby'), tip.id);
  assert.equal(withTip.getAttribute('tabindex'), '0');
  const noTip = helpers.titleGroup('裸标题');
  assert.equal(noTip.textContent, '裸标题');
  assert.equal(noTip.getAttribute('tabindex'), null, '无 tip 不产生焦点停靠');
  assert.equal(noTip.getAttribute('aria-describedby'), null);
  const secondTipGroup = helpers.titleGroup('t', 'd');
  const secondTip = find(secondTipGroup, node => node.attributes.role === 'tooltip');
  assert.notEqual(secondTip.id, tip.id, 'tip id 全局递增不重复');

  // G3b-helper) sectionPanel：h3 + panel-header/panel-actions 壳
  const actionBtn = new Element('button');
  actionBtn.textContent = '主操作';
  const section = helpers.sectionPanel('面板标题', { tip: '面板提示', actions: [actionBtn] });
  assert.equal(section.panel.tag, 'section');
  assert.match(section.panel.className, /evaluations-panel/);
  const h3 = find(section.panel, node => node.tag === 'h3');
  assert.equal(h3.className, 'evaluations-panel__heading');
  assert.ok(find(section.panel, node => node.className === 'panel-header'));
  const actions = find(section.panel, node => node.className === 'panel-actions');
  assert.ok(actions);
  assert.equal(actions.children[0], actionBtn, 'actions 移入既有节点而非复制');
  assert.equal(section.body.evaluationsHeaderActions, actions);
  const bareSection = helpers.sectionPanel('裸面板');
  assert.ok(find(bareSection.panel, node => node.tag === 'h3'));
  assert.equal(bareSection.body.evaluationsHeaderActions.tag, 'span');

  // G3c-helper) filterBar/filterItem：label 包控件、HelpText aria 关联
  const bar = helpers.filterBar();
  assert.equal(bar.className, 'evaluations-filter');
  const control = new Element('input');
  control.name = 'demo';
  const item = helpers.filterItem('标签', control, '帮助文本');
  assert.equal(item.tag, 'label');
  assert.equal(item.className, 'evaluations-filter__item');
  assert.ok(item.children.includes(control), 'label 须包含控件');
  assert.equal(find(item, node => node.className === 'evaluations-filter__label').textContent, '标签');
  const help = find(item, node => node.tag === 'small');
  assert.match(help.className, /evaluations-filter__help/);
  assert.equal(control.getAttribute('aria-describedby'), help.id);
  const itemNoHelp = helpers.filterItem('标签2', new Element('input'));
  assert.equal(findAll(itemNoHelp, node => node.tag === 'small').length, 0);

  // G3d-helper) choiceGroup：role=group + aria-pressed，选中态 primary
  let selected = null;
  const group = helpers.choiceGroup('原因', [['a', '甲'], ['b', '乙']], 'b', value => { selected = value; });
  assert.equal(group.getAttribute('role'), 'group');
  assert.equal(group.getAttribute('aria-label'), '原因');
  const choiceBtns = findAll(group, node => node.tag === 'button');
  assert.deepEqual(choiceBtns.map(btn => btn.getAttribute('aria-pressed')), ['false', 'true']);
  assert.ok(choiceBtns[1].classAdds.includes('btn--primary'), '当前选中项加 primary 视觉');
  choiceBtns[0].handlers.click();
  assert.equal(selected, 'a');

  // G3e-helper) showLoading 降级路径 / disabledButton 无 handler / scrollTable 包裹
  const loadContainer = new Element();
  const loadingNode = helpers.showLoading(loadContainer, '加载中');
  assert.equal(loadingNode.className, 'muted loading-state');
  assert.equal(loadingNode.textContent, '加载中');
  assert.equal(loadContainer.children[0], loadingNode);
  const disabled = helpers.disabledButton('停用');
  assert.equal(disabled.tag, 'button');
  assert.equal(disabled.disabled, true);
  assert.equal(disabled.handlers.click, undefined, '置灰按钮不绑 click');
  const scrollWrap = helpers.scrollTable(tbl);
  assert.equal(scrollWrap.className, 'evaluations-table-scroll');
  assert.equal(scrollWrap.children[0], tbl);

  // G3f-helper) focusableChoiceGroup 兼容真实 DOM 的 HTMLCollection
  // 背景：真实 Element.children 是 HTMLCollection，无 filter/find/some；
  // 数组桩曾让 group.children.filter(...) 在 review/annotations 视图整页崩溃而 harness 漏测。
  function htmlCollectionLike() {
    const items = [];
    return {
      get length() { return items.length; },
      item(index) { return index >= 0 && index < items.length ? items[index] : null; },
      [Symbol.iterator]() { return items[Symbol.iterator](); },
      _push(node) { items.push(node); },
    };
  }
  class DomLikeElement {
    constructor(tag) {
      this.tag = tag;
      this.attributes = {};
      this.children = htmlCollectionLike();
      this.handlers = {};
      this.style = {};
      this.classList = { add() {}, remove() {}, contains() { return false; } };
      this._text = '';
      this.focused = false;
    }
    set textContent(value) { this._text = String(value); }
    get textContent() {
      return this._text + Array.from(this.children).map(node => node.textContent).join('');
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }
    addEventListener(event, handler) {
      (this.handlers[event] = this.handlers[event] || []).push(handler);
    }
    appendChild(node) { this.children._push(node); node.parentElement = this; return node; }
    focus() { this.focused = true; }
  }
  assert.equal(typeof group.children.filter, 'function', '前置对照：数组桩 children 具备 filter');
  const domSource = rawHelperSource.replace(exportMarker, `namespace.evaluations = {
      focusableChoiceGroup: typeof focusableChoiceGroup === 'function' ? focusableChoiceGroup : undefined,
    };`);
  const domContext = {
    NAGENT: {
      api: { evaluations: new Proxy({}, { get: () => async () => ({}) }) },
      ui: { el: (tag) => new DomLikeElement(tag) },
    },
  };
  domContext.window = domContext;
  vm.runInNewContext(domSource, domContext);
  const domHelpers = domContext.NAGENT.evaluations;
  assert.equal(typeof domHelpers.focusableChoiceGroup, 'function', 'focusableChoiceGroup 须可独立验证');
  let domSelected = null;
  const domGroup = domHelpers.focusableChoiceGroup('dom-gk', '待复核原因',
    [['a', '甲'], ['b', '乙']], 'a', value => { domSelected = value; });
  assert.equal(typeof domGroup.children.filter, 'undefined', 'HTMLCollection 不得暴露 filter 等数组方法');
  assert.equal(domGroup.children.length, 2, 'HTMLCollection length 可读');
  assert.equal(domGroup.children.item(1).getAttribute('data-value'), 'b', 'item() 索引可读');
  const domBButton = domGroup.children.item(1);
  domBButton.handlers.click[0]();
  assert.equal(domSelected, 'b', '组选择回调正常触发');
  assert.equal(domBButton.focused, true, '重渲染同步阶段焦点恢复到同组同值按钮');

  // G4) compareDatasetVersions：版本名自然序（spec-261114 组件 1）
  for (const name of ['compareDatasetVersions', 'groupDatasetItems']) {
    assert.equal(typeof helpers[name], 'function', '缺少数据集聚合 helper: ' + name);
  }
  const cmp = helpers.compareDatasetVersions;
  const sign = value => (value < 0 ? -1 : value > 0 ? 1 : 0);
  // 字典序失效场景：1 < 2 < 10 < v1 < v2 < v10
  const chain = [['1', '2'], ['2', '10'], ['10', 'v1'], ['v1', 'v2'], ['v2', 'v10']];
  for (const [low, high] of chain) {
    assert.equal(sign(cmp(low, high)), -1, low + ' 应排在 ' + high + ' 之前');
    assert.equal(sign(cmp(high, low)), 1, '反对称性: ' + high + ' > ' + low);
  }
  assert.deepEqual(
    ['v10', 'v2', '10', '2', '1', 'v1'].sort(cmp),
    ['1', '2', '10', 'v1', 'v2', 'v10'],
    '自然序整体排序结果确定');
  // 前缀规则：较短者在前
  assert.equal(sign(cmp('v1', 'v1-beta')), -1);
  assert.equal(sign(cmp('v1-beta', 'v1')), 1);
  // 大整数精度：禁止 Number 转换，按长度+字符串比较
  assert.equal(sign(cmp('v9007199254740992', 'v9007199254740993')), -1);
  // 前导零归一后相等，原串 UTF-16 兜底，仅完全相同返回 0
  assert.equal(sign(cmp('v01', 'v1')), -1);
  assert.equal(sign(cmp('v1', 'v01')), 1);
  assert.equal(cmp('v1', 'v1'), 0);
  // 传递性抽查
  assert.ok(cmp('1', 'v1') < 0 && cmp('v1', 'v1-beta') < 0 && cmp('1', 'v1-beta') < 0);
  // 容忍空白/标点/非 ASCII，不抛异常且结果确定
  assert.equal(sign(cmp('版本 1', '版本 2')), -1);
  assert.notEqual(cmp('a-b', 'a.b'), 0);
  assert.doesNotThrow(() => { cmp('  ', '标点.版本-2'); cmp('', '1'); });
  // UTF-16 确定性：大小写、空输入、标点序、全角数字不按 ASCII 数值块处理
  assert.equal(sign(cmp('A', 'a')), -1);
  assert.equal(sign(cmp('', '1')), -1);
  assert.equal(sign(cmp('a-b', 'a.b')), -1);
  assert.equal(sign(cmp('版本 １', '版本 ２')), -1, '全角数字属非数字块，按 UTF-16 码元序');
  assert.equal(sign(cmp('v0', 'v00')), -1, '数字块归一相等时原串兜底');
  // 自反/反对称/三元传递性
  for (const v of ['1', 'v1', 'v01', 'a.b', '版本 １', '']) assert.equal(cmp(v, v), 0);
  assert.ok(cmp('1', 'v1') < 0 && cmp('v1', 'v10') < 0 && cmp('1', 'v10') < 0);

  // G5) groupDatasetItems：保序分组/最新判定/不可变/原型键安全（spec 组件 2）
  const groupItems = helpers.groupDatasetItems;
  const datasetItem = (id, version, extra) => Object.assign({
    dataset_id: id, dataset_version: version, target_kind: 'agent_run',
    case_count: 1, status: 'valid',
  }, extra || {});
  const interleaved = [
    datasetItem('ds-b', 'v1'), datasetItem('ds-a', 'v10'), datasetItem('ds-b', 'v2'),
    datasetItem('ds-a', 'v2'), datasetItem('ds-b', 'v10'), datasetItem('ds-a', 'v1'),
  ];
  const groups = groupItems(interleaved);
  assert.deepEqual(Array.from(groups, g => g.dataset_id), ['ds-b', 'ds-a'], '按首次出现顺序保序');
  const groupA = groups.find(g => g.dataset_id === 'ds-a');
  assert.equal(groupA.latest.dataset_version, 'v10', 'latest 取自然序最大');
  assert.deepEqual(Array.from(groupA.history, i => i.dataset_version), ['v2', 'v1'], 'history 新到旧且不含 latest');
  // 数字版本组 latest=4
  const numeric = groupItems([datasetItem('ds-n', '1'), datasetItem('ds-n', '4'), datasetItem('ds-n', '2'), datasetItem('ds-n', '3')]);
  assert.equal(numeric[0].latest.dataset_version, '4');
  assert.deepEqual(Array.from(numeric[0].history, i => i.dataset_version), ['3', '2', '1']);
  // 反转输入结果不变
  const reversed = groupItems(interleaved.slice().reverse());
  const reversedA = reversed.find(g => g.dataset_id === 'ds-a');
  assert.equal(reversedA.latest.dataset_version, 'v10');
  assert.deepEqual(Array.from(reversedA.history, i => i.dataset_version), ['v2', 'v1']);
  // 单版本 history 为空数组
  assert.equal(groupItems([datasetItem('solo', 'v1')])[0].history.length, 0);
  // 区分大小写，不串组
  assert.equal(groupItems([datasetItem('DS', 'v1'), datasetItem('ds', 'v1')]).length, 2);
  // __proto__ 目录名不与对象原型键冲突、不污染原型
  const protoGroups = groupItems([datasetItem('__proto__', 'v1'), datasetItem('__proto__', 'v2'), datasetItem('normal', 'v1')]);
  assert.equal(protoGroups.length, 2);
  assert.equal(protoGroups[0].dataset_id, '__proto__');
  assert.equal(protoGroups[0].latest.dataset_version, 'v2');
  assert.equal(Object.prototype.dataset_id, undefined, '禁止原型污染');
  // invalid 版本保留并参与排序
  const invalidGroup = groupItems([datasetItem('ds-i', 'v1', { status: 'invalid', case_count: null }), datasetItem('ds-i', 'v2')]);
  assert.equal(invalidGroup[0].latest.dataset_version, 'v2');
  assert.equal(invalidGroup[0].history[0].status, 'invalid');
  // 输入不可变：冻结后不抛错，顺序与字段不变
  const frozenInput = [datasetItem('ds-f', 'v2'), datasetItem('ds-f', 'v1')];
  frozenInput.forEach(Object.freeze);
  Object.freeze(frozenInput);
  let frozenGroups;
  assert.doesNotThrow(() => { frozenGroups = groupItems(frozenInput); });
  assert.deepEqual(frozenInput.map(i => i.dataset_version), ['v2', 'v1'], '禁止原地排序输入');
  // 空输入、成员引用身份保持（latest/history 是原 item，不复制不改字段）
  assert.deepEqual(Array.from(groupItems([])), []);
  assert.equal(frozenGroups[0].latest, frozenInput[0], 'latest 保持原 item 引用');
  assert.equal(frozenGroups[0].history[0], frozenInput[1], 'history 成员保持原 item 引用');
  assert.equal(frozenGroups[0].history[0].status, 'valid');
  assert.equal(frozenGroups[0].history[0].case_count, 1);

  // -------------------------------------------------------------------------
  // Part G（视图接入）：spec-261112 T2/T3
  // -------------------------------------------------------------------------
  // G1) datasets 用例数 numeric：千分位/假零回落 '-'/numeric 样式保留
  const realListDatasets = api.listDatasets;
  api.listDatasets = async () => ({ items: [
    { dataset_id: 'ds-num', dataset_version: 'v1', target_kind: 'agent_run', case_count: 1234.5, status: 'valid' },
    { dataset_id: 'ds-big', dataset_version: 'v1', target_kind: 'agent_run', case_count: 1234567, status: 'valid' },
    { dataset_id: 'ds-null', dataset_version: 'v1', target_kind: 'agent_run', case_count: null, status: 'invalid' },
  ] });
  await moduleApi.refresh(state('datasets'));
  assert.match(root.textContent, /1,234\.5/);
  assert.match(root.textContent, /1,234,567/);
  assert.match(root.textContent, /校验失败/);
  {
    const datasetTable = find(root, node => node.tag === 'table');
    const numericCells = findAll(datasetTable,
      node => node.tag === 'td' && node.className === 'document-table__numeric');
    assert.equal(numericCells.length, 3, '用例数列三行均须声明 numeric');
    assert.ok(numericCells.some(node => node.textContent === '-'), 'null 数值回落 - 且保留 numeric 样式');
    // 操作列 Node 单元格不被格式化
    const detailBtn = findButton('详情', root);
    assert.ok(detailBtn, 'Node 单元格按钮保持可点击');
  }
  api.listDatasets = realListDatasets;

  // G1b) 数据集按 dataset_id 聚合：主表每组一行、latest 自然序、历史置灰态
  const realGetDataset = api.getDataset;
  api.listDatasets = async () => ({ items: [
    { dataset_id: 'ds-multi', dataset_version: 'v1', target_kind: 'agent_run', case_count: 3, status: 'valid' },
    { dataset_id: 'ds-solo', dataset_version: 'v1', target_kind: 'agent_run', case_count: 5, status: 'valid' },
    { dataset_id: 'ds-multi', dataset_version: 'v10', target_kind: 'agent_run', case_count: 9, status: 'valid' },
    { dataset_id: 'ds-num', dataset_version: '1', target_kind: 'agent_run', case_count: 1, status: 'valid' },
    { dataset_id: 'ds-multi', dataset_version: 'v2', target_kind: 'agent_run', case_count: 7, status: 'valid' },
    { dataset_id: 'ds-num', dataset_version: '4', target_kind: 'retrieval', case_count: 4, status: 'valid' },
    { dataset_id: 'ds-num', dataset_version: '2', target_kind: 'retrieval', case_count: 2, status: 'valid' },
    { dataset_id: '<b>escape</b>', dataset_version: 'v2', target_kind: 'agent_run', case_count: 2, status: 'valid' },
    { dataset_id: '<b>escape</b>', dataset_version: 'v1', target_kind: 'agent_run', case_count: 1, status: 'valid' },
    { dataset_id: 'ds-bad', dataset_version: 'v3', target_kind: 'agent_run', case_count: null, status: 'invalid' },
    { dataset_id: 'ds-bad', dataset_version: 'v2', target_kind: 'agent_run', case_count: 8, status: 'valid' },
    { dataset_id: 'ds-bad', dataset_version: 'v1', target_kind: 'agent_run', case_count: 2, status: 'valid' },
    { dataset_id: 'ds-bad', dataset_version: 'v0', target_kind: 'agent_run', case_count: null, status: 'invalid' },
  ] });
  await moduleApi.refresh(state('datasets'));
  {
    const datasetTable = find(root, node => node.tag === 'table');
    const headers = findAll(datasetTable, node => node.tag === 'th').map(th => th.textContent);
    assert.deepEqual(headers, ['数据集 ID', '版本', '目标', '用例数', '校验', '操作'], '六列结构保持');
    const rows = findAll(datasetTable, node => node.tag === 'tr' && node.parentElement.tag === 'tbody');
    assert.equal(rows.length, 5, '五个 dataset_id 各一行（13 个版本聚合为 5 行）');
    const rowText = rows.map(row => row.textContent);
    assert.ok(rowText.some(text => /ds-multi/.test(text) && /v10/.test(text) && !/v2/.test(text)),
      'ds-multi 行只显示 latest=v10');
    assert.ok(rowText.some(text => /<b>escape<\/b>/.test(text) && /v2/.test(text)),
      'HTML 特殊字符以文本显示，不解析为标签，latest 为 v2');
    assert.ok(!createdTags.includes('b') && !createdTags.includes('script'), '禁止创建注入标签节点');
    // 精确单元格：ds-num 第二列固定为 4，避免整行正则把别的 4 误当版本
    const numRow = rows.find(row => /ds-num/.test(row.textContent));
    const numCells = findAll(numRow, node => node.tag === 'td');
    assert.equal(numCells[1].textContent, '4', 'ds-num latest 版本列为 4');
    assert.equal(numCells[2].textContent, 'retrieval');
    // invalid latest：校验列如实显示，null 用例数回落 - 且保留 numeric 类
    const badRow = rows.find(row => /ds-bad/.test(row.textContent));
    const badCells = findAll(badRow, node => node.tag === 'td');
    assert.equal(badCells[1].textContent, 'v3', 'ds-bad 自然序 latest 为 v3');
    assert.equal(badCells[3].textContent, '-');
    assert.equal(badCells[3].className, 'document-table__numeric');
    assert.equal(badCells[4].textContent, '校验失败');
    // 多版本组有可点历史按钮，单版本组为置灰按钮（findButton 忽略无 handler 节点，须直接查 DOM）
    const historyButtons = findAll(datasetTable, node => node.tag === 'button' && node.textContent === '历史');
    assert.equal(historyButtons.length, 5, '每行常驻历史按钮，置灰不隐藏');
    const enabledHistory = historyButtons.filter(btn => btn.handlers.click);
    const disabledHistory = historyButtons.filter(btn => !btn.handlers.click);
    assert.equal(enabledHistory.length, 4, 'ds-multi/ds-num/escape/ds-bad 四组有老版本');
    assert.equal(disabledHistory.length, 1, 'ds-solo 单版本置灰');
    disabledHistory.forEach(btn => assert.equal(btn.disabled, true, '置灰按钮声明 disabled'));
    assert.ok(findButton('详情', datasetTable), '详情按钮保持可点击');
    // 发起实验入口移至列表操作列、详情左侧：agent_run latest 行提供（4 行），
    // retrieval latest 行（ds-num latest=4）不提供；容器内顺序 发起实验 -> 详情 -> 历史
    const launchButtons = findAll(datasetTable, node => node.tag === 'button' && node.textContent === '发起实验');
    assert.equal(launchButtons.length, 4, 'agent_run latest 行提供发起实验入口');
    const detailButtonsInRows = findAll(datasetTable, node => node.tag === 'button' && node.textContent === '详情');
    assert.equal(detailButtonsInRows.length, 5, '五行的详情按钮保留');
    launchButtons.forEach(btn => {
      const actions = btn.parentElement;
      assert.equal(actions.className, 'row-actions', '发起实验按钮位于操作列容器');
      assert.equal(actions.children.indexOf(btn) < actions.children.indexOf(
        actions.children.find(c => c.tag === 'button' && c.textContent === '详情')), true,
        '发起实验位于详情左侧');
    });
    const numActions = findAll(numRow, node => node.className === 'row-actions')[0];
    assert.ok(numActions, 'ds-num 行有操作列容器');
    assert.ok(!numActions.children.some(c => c.textContent === '发起实验'),
      'retrieval latest 行不提供发起实验入口');

    // G1b2) 列表发起实验点击：打开发起实验弹窗并按 latest id/version 预选
    api.getExecutionCapabilities = async () => ({ ready: true, judge_ready: true, self_judge: true,
      judge_model: 'current-model',
      definitions: [{ definition_id: 'agent.answer_correctness', definition_version: 'v1',
        metric_name: 'agent.answer_correctness', judge_model: 'current-model', executable: true }] });
    launchButtons[0].handlers.click();
    await flush();
    const createForm = find(body, node => node.tag === 'form');
    assert.ok(createForm, '列表发起实验打开弹窗');
    const datasetSelect = find(createForm, node => node.name === 'dataset');
    const picked = datasetSelect.children[Number(datasetSelect.value)];
    assert.ok(/ds-multi \/ v10/.test(picked.textContent), '预选列表行 dataset_id/version');
    find(createForm, node => node.tag === 'button' && node.textContent === '取消'
      && node.parentElement.className === 'providers-form__actions').handlers.click();
    delete api.getExecutionCapabilities;
  }

  // G1c) 历史 Modal：仅老版本/新到旧/无新请求/详情类弹窗生命周期
  const historyBackdrop = () => find(body, node => typeof node.className === 'string'
    && node.className.split(/\s+/).includes('modal-backdrop')
    && /数据集历史 - ds-multi/.test(node.textContent));
  const anyBackdrop = () => find(body, node => typeof node.className === 'string'
    && node.className.split(/\s+/).includes('modal-backdrop'));
  const multiHistoryBtn = findAll(root, node => node.tag === 'button' && node.textContent === '历史')
    .find(btn => btn.handlers.click);
  calls.length = 0;
  await multiHistoryBtn.handlers.click();
  {
    assert.equal(calls.length, 0, '打开历史 Modal 不产生任何 API 请求');
    const backdrop = historyBackdrop();
    assert.ok(backdrop, '历史 Modal 挂载到 body');
    const modalHeaders = findAll(backdrop, node => node.tag === 'th').map(th => th.textContent);
    assert.deepEqual(modalHeaders, ['版本', '目标', '用例数', '校验', '操作'], '历史表五列');
    const modalTable = find(backdrop, node => node.tag === 'table');
    const modalRows = findAll(modalTable, node => node.tag === 'tr' && node.parentElement.tag === 'tbody');
    assert.equal(modalRows.length, 2, '历史只含老版本，不含 latest=v10');
    assert.match(modalRows[0].textContent, /v2/, '新到旧：v2 在前');
    assert.match(modalRows[1].textContent, /v1/);
    assert.equal(backdrop.handlers.click, undefined, '详情类 Modal 不响应 backdrop 空白点击');
    // 行内详情：先关历史弹窗，再以正确 (id, version) 请求详情；
    // openDatasetDetail 成功后挂载自己的「数据集详情」Modal。
    let backdropAtCall = '未调用';
    api.getDataset = async (id, version) => {
      backdropAtCall = historyBackdrop();
      return realGetDataset(id, version);
    };
    const rowDetail = findButton('详情', backdrop);
    rowDetail.handlers.click();
    await flush(); // handler 不返回 openDatasetDetail 的 Promise，必须排空异步任务
    assert.equal(backdropAtCall, undefined, 'getDataset 发起时历史弹窗已移除（先关闭再请求）');
    assert.deepEqual(calls[0], ['getDataset', 'ds-multi', 'v2'], '历史行详情携带正确版本');
    assert.equal(historyBackdrop(), undefined, '历史弹窗先关闭（按标题判定，不与详情弹窗混淆）');
    const detailBackdrop = find(body, node => typeof node.className === 'string'
      && node.className.split(/\s+/).includes('modal-backdrop')
      && /数据集详情/.test(node.textContent));
    assert.ok(detailBackdrop, 'openDatasetDetail 打开独立详情 Modal');
    // 详情 Modal 底部按钮移除：无 providers-form__actions 容器，仅保留头部 ×
    assert.equal(findAll(detailBackdrop, node => node.className === 'providers-form__actions').length, 0,
      '详情 Modal 不渲染底部按钮容器');
    assert.equal(findAll(detailBackdrop, node => node.tag === 'button'
      && (node.textContent === '关闭' || node.textContent === '发起实验')).length, 0,
      '详情 Modal 无底部关闭/发起实验按钮');
    find(detailBackdrop, node => node.textContent === '×' && node.handlers.click).handlers.click();
    assert.equal(anyBackdrop(), undefined, '详情 Modal 已关闭，body 无残留弹窗');
    api.getDataset = realGetDataset;
  }
  // 历史第二行 v1 逐次重开点击，同样先关闭再请求
  await multiHistoryBtn.handlers.click();
  {
    const backdrop = historyBackdrop();
    const detailButtons = findAll(backdrop, node => node.tag === 'button' && node.textContent === '详情');
    detailButtons[1].handlers.click();
    await flush();
    assert.deepEqual(calls.at(-1), ['getDataset', 'ds-multi', 'v1'], 'v1 行详情携带正确版本');
    const detailBackdrop = find(body, node => typeof node.className === 'string'
      && node.className.split(/\s+/).includes('modal-backdrop') && /数据集详情/.test(node.textContent));
    find(detailBackdrop, node => node.textContent === '×' && node.handlers.click).handlers.click();
    assert.equal(anyBackdrop(), undefined);
  }
  // 特殊 ID 历史：标题与版本文本原样显示，无注入节点。
  // 行序为 ds-multi/ds-num/escape/ds-bad，可点历史按钮索引 2 即 escape 行。
  await moduleApi.refresh(state('datasets'));
  const escapeHistoryBtn = findAll(root, node => node.tag === 'button' && node.textContent === '历史')
    .filter(btn => btn.handlers.click)[2];
  await escapeHistoryBtn.handlers.click();
  {
    const backdrop = find(body, node => typeof node.className === 'string'
      && node.className.split(/\s+/).includes('modal-backdrop') && /数据集历史 -/.test(node.textContent));
    assert.match(backdrop.textContent, /数据集历史 - <b>escape<\/b>/, '特殊字符标题按文本显示');
    const modalRows = findAll(backdrop, node => node.tag === 'tr' && node.parentElement.tag === 'tbody');
    assert.equal(modalRows.length, 1, 'escape 历史仅 v1 一个老版本');
    assert.match(modalRows[0].textContent, /v1/);
    assert.ok(!createdTags.includes('b') && !createdTags.includes('script'));
    find(backdrop, node => node.textContent === '×' && node.handlers.click).handlers.click();
    assert.equal(anyBackdrop(), undefined);
  }
  // 重新打开：× 路径整节点移除（mountDetailModal 的 closeBtn 直接
  // closeBackdrop(frame.backdrop)），关闭后 body 干净
  await multiHistoryBtn.handlers.click();
  let backdrop = historyBackdrop();
  assert.ok(backdrop, '历史 Modal 可重新打开');
  find(backdrop, node => node.textContent === '×' && node.handlers.click).handlers.click();
  assert.equal(historyBackdrop(), undefined, '× 关闭历史 Modal');
  assert.equal(anyBackdrop(), undefined, '× 整节点移除，body 无残留弹窗');
  // 底部「关闭」禁用合同（项目 FE 规范：Modal 关闭统一走头部 × 与全局 ESC）：
  // 详情类 Modal 不提供 providers-form__actions 底部动作区与关闭按钮。
  await multiHistoryBtn.handlers.click();
  backdrop = historyBackdrop();
  assert.ok(backdrop, '历史 Modal 可再次打开');
  assert.equal(findAll(backdrop, node => node.className === 'providers-form__actions').length, 0,
    '历史 Modal 无底部动作区');
  assert.equal(find(backdrop, node => node.tag === 'button'
    && node.textContent === '关闭' && node.handlers.click), undefined,
    '历史 Modal 无底部关闭按钮');
  // 切离视图清理：deactivate 经 openBackdrop 移除残留外壳
  moduleApi.deactivate();
  assert.equal(historyBackdrop(), undefined, 'deactivate 移除 Modal');
  assert.equal(anyBackdrop(), undefined, 'deactivate 后 body 无残留弹窗');
  // 历史详情失败：复用既有 alertMessage 提示，无弹窗残留、不自动请求 latest
  for (const [code, fragment] of [['dataset_invalid', '数据集校验失败'], ['gone', '数据集详情加载失败']]) {
    calls.length = 0;
    await moduleApi.refresh(state('datasets'));
    const btn = findAll(root, node => node.tag === 'button' && node.textContent === '历史')
      .find(b => b.handlers.click);
    await btn.handlers.click();
    const hBackdrop = find(body, node => typeof node.className === 'string'
      && node.className.split(/\s+/).includes('modal-backdrop') && /数据集历史 -/.test(node.textContent));
    let failCalls = 0;
    api.getDataset = async () => { failCalls += 1; throw new Error(code); };
    const alertsBefore = alerts.length;
    await findButton('详情', hBackdrop).handlers.click();
    await flush();
    assert.equal(alerts.length, alertsBefore + 1, '失败只提示一次: ' + code);
    assert.match(alerts.at(-1), new RegExp(fragment));
    assert.equal(anyBackdrop(), undefined, '失败后无弹窗残留: ' + code);
    assert.equal(failCalls, 1, '不自动重试或跳转 latest: ' + code);
    calls.length = 0;
    api.getDataset = realGetDataset;
  }
  // 迟到响应防护：旧请求后 resolve 不得覆盖新视图结果；deactivate 后响应不渲染
  {
    const deferred = () => {
      const d = {};
      d.promise = new Promise((resolve, reject) => { d.resolve = resolve; d.reject = reject; });
      return d;
    };
    const d1 = deferred();
    const d2 = deferred();
    api.listDatasets = () => d1.promise;
    const p1 = moduleApi.refresh(state('datasets'));
    api.listDatasets = () => d2.promise;
    const p2 = moduleApi.refresh(state('datasets'));
    d1.resolve({ items: [{ dataset_id: 'stale-ds', dataset_version: 'v1',
      target_kind: 'agent_run', case_count: 1, status: 'valid' }] });
    await flush();
    d2.resolve({ items: [] });
    await Promise.all([p1, p2]);
    assert.match(root.textContent, /暂无数据集/, '旧响应不得覆盖新结果');
    assert.ok(!/stale-ds/.test(root.textContent), 'stale 数据集不渲染');

    const d3 = deferred();
    api.listDatasets = () => d3.promise;
    const p3 = moduleApi.refresh(state('datasets'));
    await flush();
    moduleApi.deactivate();
    d3.resolve({ items: [{ dataset_id: 'late-ds', dataset_version: 'v1',
      target_kind: 'agent_run', case_count: 1, status: 'valid' }] });
    await p3;
    await flush();
    assert.ok(!/late-ds/.test(root.textContent), 'deactivate 后迟到响应不渲染');
    assert.equal(anyBackdrop(), undefined);
  }
  api.listDatasets = realListDatasets;
  api.getDataset = realGetDataset;

  // G1 续) review 队列 typed_value 混合语义列保持文本，不被 numeric 化
  reviewQueuePage = {
    items: [{ result_id: 'res-tiny', metric_name: 'm', provenance: 'automatic',
      query: 'q', typed_value: '0.00001', created_at: '2026-11-12T00:00:00+00:00' }],
    next_cursor: null,
  };
  await moduleApi.refresh(state('review'));
  assert.match(root.textContent, /0\.00001/, '混合语义值列原样展示');
  {
    const reviewTable = find(root, node => node.tag === 'table');
    const numericCells = findAll(reviewTable, node => node.className === 'document-table__numeric');
    assert.equal(numericCells.length, 0, 'review 值列不得声明 numeric');
  }
  reviewQueuePage = { items: [], next_cursor: null };

  // G2) 配置 Modal 评估开关 select 化：布尔载荷/预选/数值解析/CAS/409 保留
  const configPatches = [];
  const realPatchConfig = api.patchConfig;
  let patchBehavior = 'ok';
  api.patchConfig = async payload => {
    calls.push(['patchConfig']);
    configPatches.push(payload);
    if (patchBehavior === 'conflict') throw new Error('conflict');
    return {};
  };
  await moduleApi.refresh(state('overview'));
  await findButton('修订配置').handlers.click();
  let configForm = find(body, node => node.tag === 'form');
  const enabledControl = find(configForm, node => node.name === 'evaluation_enabled');
  assert.equal(enabledControl.tag, 'select', '评估开关须为 select 控件');
  assert.equal(enabledControl.className, 'select-control', '评估开关下拉须接入共享 .select-control 外观');
  assert.deepEqual(
    findAll(enabledControl, node => node.tag === 'option').map(o => o.value),
    ['true', 'false']);
  assert.equal(enabledControl.value, 'true', 'base=true 须预选启用');
  enabledControl.value = 'false';
  await configForm.handlers.submit({ preventDefault() {} });
  assert.equal(configPatches.at(-1).patch.evaluation_enabled, false, '载荷须为严格布尔 false');
  assert.equal(configPatches.at(-1).expected_version, 3);
  assert.equal(body.children.length, 0, '保存成功后弹窗关闭');

  // base=false 预选停用，切 true；数值字段解析为 number，expected_version 随行
  const realGetConfig = api.getConfig;
  api.getConfig = async () => ({
    config: { evaluation_enabled: false, evaluation_sampling_rate: '0.5', evaluation_worker_concurrency: 2 },
    version: 4, updated_at: '',
  });
  await moduleApi.refresh(state('overview'));
  await findButton('修订配置').handlers.click();
  configForm = find(body, node => node.tag === 'form');
  const falseControl = find(configForm, node => node.name === 'evaluation_enabled');
  assert.equal(falseControl.value, 'false', 'base=false 须预选停用');
  falseControl.value = 'true';
  const concurrencyControl = find(configForm, node => node.name === 'evaluation_worker_concurrency');
  concurrencyControl.value = '3';
  await configForm.handlers.submit({ preventDefault() {} });
  assert.equal(configPatches.at(-1).patch.evaluation_enabled, true);
  assert.equal(configPatches.at(-1).patch.evaluation_worker_concurrency, 3, '数值字段解析为 number');
  assert.equal(configPatches.at(-1).expected_version, 4);
  api.getConfig = realGetConfig;

  // 409 冲突：弹窗与输入保留，提示显式刷新，不自动重试
  patchBehavior = 'conflict';
  await moduleApi.refresh(state('overview'));
  await findButton('修订配置').handlers.click();
  configForm = find(body, node => node.tag === 'form');
  find(configForm, node => node.name === 'evaluation_enabled').value = 'false';
  await configForm.handlers.submit({ preventDefault() {} });
  assert.equal(find(body, node => node.tag === 'form'), configForm, '409 后弹窗保留');
  assert.match(body.textContent, /冲突/);
  patchBehavior = 'ok';
  find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
  api.patchConfig = realPatchConfig;

  // G4) 同路由请求序号：筛选/重试触发的重叠请求，旧响应晚结算不得覆盖
  const realListResults = api.listResults;
  const realListReview = api.listReviewQueue;
  const realListAnnotations = api.listAnnotations;
  const realListEvaluators = api.listEvaluators;
  try {
    const resultRows = id => ({ items: [{ result_id: id, session_id: 'source-' + id, metric_name: 'm', provenance: 'automatic',
      status: 'value', typed_value: 1, created_at: '' }], next_cursor: null });
    const resultsResolvers = [];
    api.listResults = () => new Promise((resolve, reject) => resultsResolvers.push({ resolve, reject }));

    // 分支 1：B 先成功、A 后成功，A 不得覆盖 B
    const renderA = moduleApi.refresh(state('results'));
    await flush();
    let fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-01T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    assert.equal(resultsResolvers.length, 2, '筛选变更须发起第二次取数');
    resultsResolvers[1].resolve(resultRows('fresh-B'));
    await flush();
    assert.match(root.textContent, /fresh-B/);
    resultsResolvers[0].resolve(resultRows('stale-A'));
    await flush();
    assert.doesNotMatch(root.textContent, /stale-A/, 'A 晚于 B 完成不得覆盖');
    assert.match(root.textContent, /fresh-B/);
    await renderA;

    // 分支 2：B 成功后 A 失败，A 的错误不得覆盖 B（两次筛选制造重叠请求）
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-02T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-05T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    assert.equal(resultsResolvers.length, 4);
    resultsResolvers[3].resolve(resultRows('fresh-B2'));
    await flush();
    resultsResolvers[2].reject(new Error('request_failed'));
    await flush();
    assert.match(root.textContent, /fresh-B2/);
    assert.doesNotMatch(root.textContent, /结果加载失败/, '旧请求失败不得覆盖新数据');

    // 分支 4：B 挂起时 A 先结算，A 丢弃；B 结算后展示 B
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-04T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-07T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    assert.equal(resultsResolvers.length, 6);
    resultsResolvers[4].resolve(resultRows('stale-A4'));
    await flush();
    assert.doesNotMatch(root.textContent, /stale-A4/, 'B 仍在加载，A 先结算须丢弃');
    resultsResolvers[5].resolve(resultRows('fresh-B4'));
    await flush();
    assert.match(root.textContent, /fresh-B4/);

    // 分支 3：B 失败后 A 成功，B 的错误态保留不被 A 覆盖（置末：错误态
    // 会清空数据区，后续分支不再依赖筛选控件）
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-03T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    fromFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    fromFilter.value = '2026-11-06T00:00:00+00:00';
    fromFilter.handlers.change();
    await flush();
    assert.equal(resultsResolvers.length, 8);
    resultsResolvers[7].reject(new Error('request_failed'));
    await flush();
    assert.match(root.textContent, /结果加载失败/);
    resultsResolvers[6].resolve(resultRows('stale-A3'));
    await flush();
    assert.doesNotMatch(root.textContent, /stale-A3/, '旧请求成功不得覆盖新错误态');
    assert.match(root.textContent, /结果加载失败/);

    // 分支 5：deactivate/切视图后 A 结算，root 与旧容器均无新写入
    const pendingView = moduleApi.refresh(state('results'));
    await flush();
    await moduleApi.refresh(state('datasets'));
    await flush();
    const lastResolver = resultsResolvers.at(-1);
    lastResolver.resolve(resultRows('late-after-leave'));
    await pendingView;
    await flush();
    assert.doesNotMatch(root.textContent, /late-after-leave/, '离页后结算不得写 DOM');
    assert.match(root.textContent, /暂无数据集/);

    // 其余可重叠视图：各走真实重渲染入口，验证同一序号守卫
    const staleGuard = async (viewName, trigger, apiSlot, realApi, rowIdField) => {
      const resolvers = [];
      api[apiSlot] = () => new Promise((resolve, reject) => resolvers.push({ resolve, reject }));
      const first = moduleApi.refresh(state(viewName));
      await flush();
      await trigger();
      await flush();
      assert.equal(resolvers.length, 2, viewName + ' 重渲染须发起第二次取数');
      resolvers[1].resolve({ items: [{ [rowIdField]: 'fresh-' + viewName }], next_cursor: null });
      await flush();
      resolvers[0].resolve({ items: [{ [rowIdField]: 'stale-' + viewName }], next_cursor: null });
      await first;
      await flush();
      assert.match(root.textContent, new RegExp('fresh-' + viewName), viewName + ' 新数据保留');
      assert.doesNotMatch(root.textContent, new RegExp('stale-' + viewName), viewName + ' 旧响应丢弃');
      api[apiSlot] = realApi;
    };
    await staleGuard('review', async () => { await findButton('争议').handlers.click(); },
      'listReviewQueue', realListReview, 'result_id');
    await staleGuard('annotations', async () => {
      const reasonDisputed = find(root, node => node.name === 'annotation_reason'
        && node.handlers.change);
      reasonDisputed.value = 'disputed';
      await reasonDisputed.handlers.change();
    }, 'listAnnotations', realListAnnotations, 'source_result_id');
    await staleGuard('evaluators', async () => {
      const method = find(root, node => node.name === 'evaluator_method_filter' && node.handlers.change);
      method.value = 'deterministic';
      await method.handlers.change();
    }, 'listEvaluators', realListEvaluators, 'definition_id');

    // 分支 6：旧请求失败走共享 body 的 renderErrorState，不得覆盖新成功态
    const evalResolvers = [];
    api.listEvaluators = () => new Promise((resolve, reject) => evalResolvers.push({ resolve, reject }));
    const evalFirst = moduleApi.refresh(state('evaluators'));
    await flush();
    const methodFilter2 = find(root, node => node.name === 'evaluator_method_filter' && node.handlers.change);
    methodFilter2.value = 'llm_judge';
    await methodFilter2.handlers.change();
    await flush();
    assert.equal(evalResolvers.length, 2);
    evalResolvers[1].resolve({ items: [{ definition_id: 'fresh-eval-fail' }], next_cursor: null });
    await flush();
    evalResolvers[0].reject(new Error('request_failed'));
    await evalFirst;
    await flush();
    assert.match(root.textContent, /fresh-eval-fail/);
    assert.doesNotMatch(root.textContent, /评估器列表加载失败/, '旧请求失败不得覆盖新视图');
    api.listEvaluators = realListEvaluators;
  } finally {
    api.listResults = realListResults;
    api.listReviewQueue = realListReview;
    api.listAnnotations = realListAnnotations;
    api.listEvaluators = realListEvaluators;
  }

  // G5) Loading 生命周期：pending 有真实 loading-state；成功/空/失败均清除
  const makeDeferred = () => {
    const d = {};
    d.promise = new Promise((resolve, reject) => { d.resolve = resolve; d.reject = reject; });
    return d;
  };
  const hasLoadingState = scope => findAll(scope, node =>
    typeof node.className === 'string' && node.className.split(/\s+/).includes('loading-state')).length > 0;
  const noLoadingState = scope => findAll(scope, node =>
    typeof node.className === 'string' && node.className.split(/\s+/).includes('loading-state')).length === 0;
  const savedApi = {
    status: api.status, listDatasets: api.listDatasets, listExperiments: api.listExperiments,
    listResults: api.listResults, listReviewQueue: api.listReviewQueue,
    listAnnotations: api.listAnnotations, listEvaluators: api.listEvaluators,
    getCapabilities: api.getCapabilities, getConfig: api.getConfig, overview: api.overview,
    getAnalytics: api.getAnalytics,
  };
  try {
    // G5a) render() 层 status：pending Loading；enabled=false 与 reject 均清除
    let sd = makeDeferred();
    api.status = () => sd.promise;
    let p = moduleApi.refresh(state('datasets'));
    await flush();
    assert.ok(hasLoadingState(root), 'status 挂起期间展示 Loading');
    sd.resolve({ enabled: false });
    await flush(); await p;
    assert.ok(noLoadingState(root), '总闸关闭后 Loading 清除');
    assert.match(root.textContent, /评估功能未启用/);

    sd = makeDeferred();
    api.status = () => sd.promise;
    p = moduleApi.refresh(state('datasets'));
    await flush();
    assert.ok(hasLoadingState(root));
    sd.reject(new Error('boom'));
    await flush(); await p;
    assert.ok(noLoadingState(root), 'status 失败后 Loading 清除');
    assert.match(root.textContent, /评估状态加载失败/);
    api.status = savedApi.status;

    // G5b) 单 API 视图：pending/空成功/失败三态 Loading 生命周期
    const singleApiViews = [
      ['datasets', 'listDatasets', { items: [] }, /暂无数据集/, '数据集加载失败'],
      ['experiments', 'listExperiments', { items: [], next_cursor: null }, /暂无实验/, '实验列表加载失败'],
      ['results', 'listResults', { items: [], next_cursor: null }, /暂无评估结果/, '结果加载失败'],
      ['review', 'listReviewQueue', { items: [], next_cursor: null }, /当前筛选暂无待复核结果/, '待复核队列加载失败'],
      ['annotations', 'listAnnotations', { items: [], next_cursor: null }, /当前筛选暂无待标注结果/, '标注队列加载失败'],
      // 能力目录独立后与评估器列表均为单 API 视图（原组合请求已拆除）
      ['evaluators', 'listEvaluators', { items: [], next_cursor: null }, /暂无评估器/, '评估器列表加载失败'],
      ['capabilities', 'getCapabilities', { entries: [], judge_configured: false }, /暂无能力目录/, '能力目录加载失败'],
    ];
    for (const [viewName, apiName, emptyPayload, emptyRegex, errorFragment] of singleApiViews) {
      let d = makeDeferred();
      api[apiName] = () => d.promise;
      const pending = moduleApi.refresh(state(viewName));
      await flush();
      assert.ok(hasLoadingState(root), viewName + ' 挂起期间展示 Loading');
      d.resolve(emptyPayload);
      await flush(); await pending;
      assert.ok(noLoadingState(root), viewName + ' 空成功后 Loading 清除');
      assert.match(root.textContent, emptyRegex, viewName + ' 空态文案');

      d = makeDeferred();
      api[apiName] = () => d.promise;
      const failing = moduleApi.refresh(state(viewName));
      await flush();
      assert.ok(hasLoadingState(root), viewName + ' 二次挂起仍展示 Loading');
      d.reject(new Error('boom'));
      await flush(); await failing;
      assert.ok(noLoadingState(root), viewName + ' 失败后 Loading 清除');
      assert.match(root.textContent, new RegExp(errorFragment.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
        viewName + ' 错误态文案');
      assert.ok(findButton('重试', root), viewName + ' 错误态提供重试');
      api[apiName] = savedApi[apiName];
    }

    // G5c) overview 组合请求：未全部成功保持 Loading，任一失败转错误
    let cfgD = makeDeferred();
    let ovD = makeDeferred();
    let expD = makeDeferred();
    let anD = makeDeferred();
    api.getConfig = () => cfgD.promise;
    api.overview = () => ovD.promise;
    api.listExperiments = () => expD.promise;
    api.getAnalytics = () => anD.promise;
    const overviewPending = moduleApi.refresh(state('overview'));
    await flush();
    assert.ok(hasLoadingState(root));
    cfgD.resolve({ config: {}, version: 1, updated_at: '' });
    ovD.resolve({ capacity: {}, budget: {}, evidence_retention_days: 7, experiment_results: {}, producer_states: [] });
    expD.resolve({ items: [], next_cursor: null });
    await flush();
    assert.ok(hasLoadingState(root), '组合请求未全部结算时保持 Loading');
    anD.resolve({ groups: [], buckets: [], coverage: { status: 'unknown' } });
    await flush(); await overviewPending;
    assert.ok(noLoadingState(root), 'overview 全成功后 Loading 清除');

    cfgD = makeDeferred(); ovD = makeDeferred(); expD = makeDeferred(); anD = makeDeferred();
    api.getConfig = () => cfgD.promise;
    api.overview = () => ovD.promise;
    api.listExperiments = () => expD.promise;
    api.getAnalytics = () => anD.promise;
    const overviewFailing = moduleApi.refresh(state('overview'));
    await flush();
    anD.reject(new Error('boom'));
    await flush(); await overviewFailing;
    assert.ok(noLoadingState(root), 'overview 任一失败后 Loading 清除');
    assert.match(root.textContent, /评估概览加载失败/);

    // G5d) evaluators/capabilities 已在 G5b 单 API 视图表覆盖三态生命周期
    // （原 listEvaluators + getCapabilities 组合请求随能力目录拆视图移除）。

    // G5e) 失败不清筛选：results 错误态保留筛选控件，重试携带原过滤
    const failD = makeDeferred();
    api.listResults = () => failD.promise;
    const failRender = moduleApi.refresh(state('results'));
    await flush();
    const resultsFilter = find(root, node => node.name === 'results_created_from' && node.handlers.change);
    assert.ok(resultsFilter, '挂起期间筛选控件已渲染');
    resultsFilter.value = '2026-11-01T00:00:00+00:00';
    await resultsFilter.handlers.change();
    await flush();
    failD.reject(new Error('boom'));
    await flush(); await failRender;
    assert.ok(find(root, node => node.name === 'results_created_from'), '失败后筛选控件保留');
    assert.ok(noLoadingState(root));
    const retryD = makeDeferred();
    const retryParams = [];
    api.listResults = params => { retryParams.push(params); return retryD.promise; };
    // 不直接 await click：渲染 Promise 依赖后续 retryD 兑现，先持有再结算
    const retryClick = findButton('重试', root).handlers.click();
    await flush();
    retryD.resolve({ items: [], next_cursor: null });
    await flush();
    await retryClick;
    assert.deepEqual(JSON.parse(JSON.stringify(retryParams.at(-1))).created_from,
      '2026-11-01T00:00:00+00:00', '重试保留筛选条件');
  } finally {
    Object.assign(api, savedApi);
  }

  // G5f) 独立 fixture：ui.renderLoading 共享路径同样可被清理
  {
    const uiRoot2 = new Element();
    const loadingCreated = [];
    const uiContext = {
      Node: Element,
      document: {
        getElementById: () => uiRoot2,
        createElement: tag => new Element(tag),
        body: new Element(),
      },
      NAGENT: {
        api: { evaluations: new Proxy({}, { get: () => async () => ({}) }) },
        ui: {
          el: (tag, className) => {
            const node = new Element(tag);
            if (className) node.className = className;
            return node;
          },
          renderLoading: (parent, message) => {
            const node = new Element('div');
            node.className = 'muted loading-state';
            node.textContent = message;
            loadingCreated.push(node);
            parent.appendChild(node);
          },
        },
        modal: { alert() {} },
      },
    };
    uiContext.window = uiContext;
    const datasetD = makeDeferred();
    uiContext.NAGENT.api.evaluations = {
      status: async () => ({ enabled: true }),
      listDatasets: () => datasetD.promise,
    };
    vm.runInNewContext(rawHelperSource, uiContext);
    const uiModule = uiContext.NAGENT.evaluations;
    const pending = uiModule.refresh(state('datasets'));
    await new Promise(resolve => setImmediate(resolve));
    // render() 状态 Loading 与 datasets 视图 Loading 各一次，均走共享 helper
    assert.equal(loadingCreated.length, 2, '共享 ui.renderLoading 被调用');
    assert.ok(hasLoadingState(uiRoot2));
    datasetD.resolve({ items: [] });
    await pending;
    assert.ok(noLoadingState(uiRoot2), '共享路径 Loading 随 dataBody 清除');
    assert.match(uiRoot2.textContent, /暂无数据集/);
  }

  // G8) S5/S8/S9/S10 展示合同：header actions、titleGroup 区块标题、
  // 数字列声明、空态三要素、投递去徽章、scrollTable、对比七列 numeric
  const g8Saved = {};
  ['getConfig', 'overview', 'listExperiments', 'getAnalytics', 'getExperiment',
    'compareExperiments', 'listDatasets', 'listResults', 'getResult',
    'listRunScores'].forEach((name) => {
    g8Saved[name] = api[name];
  });
  const hasClass = (node, token) => typeof node.className === 'string'
    && node.className.split(/\s+/).includes(token);
  const findTh = (scope, label) => find(scope, node => node.tag === 'th' && node.textContent === label);
  try {
    // G8a) overview S5：修订配置挂运行配置 Sector 右上角（无"概览"外壳）；
    // 趋势/Producer titleGroup 与 numeric 列；无有效评分空态三要素
    api.getConfig = async () => ({ config: { evaluation_enabled: true }, version: 7, updated_at: '' });
    api.overview = async () => ({
      capacity: { probe_available: false }, budget: {}, evidence_retention_days: 7,
      experiment_results: {},
      producer_states: [{
        producer_id: 'p-1', counter_epoch: 1234, captured_count: 5678,
        capture_error_count: 0, queue_full_count: 2, observed_at: '2026-11-12T00:00:00+00:00',
      }],
    });
    api.listExperiments = async () => ({ items: [], next_cursor: null });
    api.getAnalytics = async () => ({
      snapshot_at: '', window: { from: '', to: '' }, groups: [],
      coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
    });
    await moduleApi.refresh(state('overview'));
    // 概览页不套"概览"标题外壳（PRD 160 行精调）；修订配置挂运行配置 Sector 右上角
    assert.equal(find(root, node => hasClass(node, 'panel-title')
      && node.textContent === '概览'), undefined,
      '概览页不再渲染"概览"标题外壳面板');
    const configPanel = find(root, node => hasClass(node, 'status-panel')
      && find(node, n => hasClass(n, 'panel-title') && n.textContent === '运行配置'));
    assert.ok(configPanel, '运行配置面板存在');
    assert.ok(find(configPanel, node => hasClass(node, 'panel-actions')
      && node.children.some(c => c.textContent === '修订配置' && c.handlers.click)),
      '修订配置按钮位于运行配置 Sector 右上角');
    assert.ok(find(root, node => hasClass(node, 'panel-title') && node.textContent === '评分趋势'),
      '评分趋势区块使用 titleGroup');
    assert.ok(find(root, node => hasClass(node, 'panel-title') && node.textContent === 'Producer 心跳'),
      'Producer 心跳区块使用 titleGroup');
    const trendEmpty = find(root, node => hasClass(node, 'empty-state') && /暂无有效评分/.test(node.textContent));
    assert.ok(trendEmpty, '空态保留暂无有效评分前缀');
    assert.match(trendEmpty.textContent, /评估作业|评估完成/, '空态说明下一步');
    assert.match(trendEmpty.textContent, /筛选/, '空态说明无筛选影响');
    for (const label of ['Epoch', '累计捕获', '捕获错误', '队列满']) {
      const th = findTh(root, label);
      assert.ok(th && hasClass(th, 'document-table__numeric'), 'Producer numeric 列: ' + label);
    }
    assert.match(root.textContent, /1,234/, 'Epoch 千分位');
    assert.match(root.textContent, /5,678/, '累计捕获千分位');
    // 概览 Sector 顺序：两个列表 Sector 在前，备注 Sector 移至下方；
    // 趋势空列表与 Producer 单页均显第 1/1 页且按钮禁用占位
    const overviewTitles = findAll(root, node => node.tag === 'span'
      && hasClass(node, 'panel-title')).map(node => node.textContent);
    assert.deepEqual(overviewTitles,
      ['评分趋势', 'Producer 心跳', '运行配置', '容量与预算'],
      '无"概览"外壳标题，备注 Sector 位于列表 Sector 之后');
    const overviewPagerInfos = findAll(root, node => hasClass(node, 'evaluations-pager__info'));
    assert.equal(overviewPagerInfos.length, 2, '趋势与 Producer 各一个 pager');
    overviewPagerInfos.forEach(node => assert.equal(node.textContent, '第 1/1 页'));
    const disabledPagerButtons = findAll(root,
      node => node.tag === 'button' && (node.textContent === '上一页' || node.textContent === '下一页'));
    assert.equal(disabledPagerButtons.length, 4, '两个 pager 共四个始终占位按钮');
    assert.ok(disabledPagerButtons.every(node => node.disabled === true), '单页按钮全部禁用');

    // 趋势有分组：样本数列 numeric
    api.getAnalytics = async () => ({
      snapshot_at: '', window: { from: '', to: '' },
      groups: [{
        definition_id: 'm-1', definition_version: 'v1', provenance: 'automatic',
        output_type: 'number', total_count: 2000, count: 1, mean: 0.5, min: 0.5, max: 0.5,
        status_counts: { value: 1 }, daily_counts: {},
      }],
      coverage: { status: 'unknown', reason: '缺少应评估目标总数' },
    });
    await moduleApi.refresh(state('overview'));
    const sampleTh = findTh(root, '样本数');
    assert.ok(sampleTh && hasClass(sampleTh, 'document-table__numeric'), '趋势样本数 numeric');
    assert.match(root.textContent, /2,000/, '样本数千分位');

    // G8b) datasets S8：导入按钮入 header actions；空态三要素；表格 scrollTable
    api.listDatasets = async () => ({ items: [] });
    await moduleApi.refresh(state('datasets'));
    const datasetActions = find(root, node => hasClass(node, 'panel-actions'));
    assert.ok(find(datasetActions, node => node.textContent === '导入标注 JSON' && node.handlers.click),
      '导入按钮位于 header actions');
    const datasetEmpty = find(root, node => hasClass(node, 'empty-state') && /暂无数据集/.test(node.textContent));
    assert.ok(datasetEmpty, '数据集空态保留前缀');
    assert.match(datasetEmpty.textContent, /导入|导出/, '空态说明下一步');
    assert.match(datasetEmpty.textContent, /筛选/, '空态说明无筛选影响');
    api.listDatasets = async () => ({
      items: [{
        dataset_id: 'ds-1', dataset_version: 'v1', target_kind: 'agent_run',
        case_count: 10, status: 'valid',
      }],
    });
    await moduleApi.refresh(state('datasets'));
    const scrollWrap = find(root, node => hasClass(node, 'evaluations-table-scroll')
      && find(node, child => child.tag === 'table'));
    assert.ok(scrollWrap, '数据集表格包 scrollTable');

    // G8c) experiments S9：空态文案；详情分布 numeric、投递去徽章、titleGroup
    api.listExperiments = async () => ({ items: [], next_cursor: null });
    await moduleApi.refresh(state('experiments'));
    const expEmpty = find(root, node => hasClass(node, 'empty-state') && /暂无实验/.test(node.textContent));
    assert.ok(expEmpty, '实验空态保留前缀');
    assert.match(expEmpty.textContent, /execute\/replay/, '空态说明实验来源');
    assert.match(expEmpty.textContent, /筛选/, '空态说明筛选情况');

    api.listExperiments = async () => ({
      items: [{
        experiment_id: 'exp-g8', dataset_id: 'ds-1', dataset_version: 'v1',
        mode: 'replay', status: 'running', created_at: '',
      }], next_cursor: null,
    });
    api.getExperiment = async () => ({
      experiment: {
        experiment_id: 'exp-g8', dataset_id: 'ds-1', dataset_version: 'v1',
        mode: 'replay', status: 'running', created_at: '',
      },
      coverage: { results_total: 1234, value_results: 1000, error_or_skipped_results: 234,
        scan_truncated: true },
      distribution: {
        'm-1': { results_total: 1234, passed: 1000, failed: 200, error_or_skipped: 34 },
        'numeric-perfect': { results_total: 1, passed: 0, failed: 0, error_or_skipped: 0,
          numeric_count: 1, numeric_mean: 1, numeric_min: 1, numeric_max: 1 },
        'numeric-zero': { results_total: 1, passed: 0, failed: 0, error_or_skipped: 0,
          numeric_count: 1, numeric_mean: 0, numeric_min: 0, numeric_max: 0 },
      },
      delivery_status: {
        langfuse: { total: 1234, verified: 1000, pending: 230, dead_letter: 4 },
        webhook: { total: 5, verified: 2, pending: 3, dead_letter: 0 },
      },
      baseline: { baseline_id: 'base-g8' }, gate_report_ref: 'gate-g8',
    });
    // G8c 详情页化：连接 root + pathname 驱动 init 分流，finally 恢复现场
    const savedG8c = { location: context.location, connected: connectedBody };
    try {
      connectedBody = root;
      context.location = { pathname: '/evaluations/experiments/exp-g8', search: '' };
      await moduleApi.init(state('experiments'));
      assert.ok(find(root, node => hasClass(node, 'panel-title') && node.textContent === '指标分布'),
        '指标分布区块使用 titleGroup');
      assert.ok(find(root, node => hasClass(node, 'panel-title') && node.textContent === '投递状态'),
        '投递状态区块使用 titleGroup');
      for (const label of ['结果数', '通过', '质量不通过', '异常跳过']) {
        const th = findTh(root, label);
        assert.ok(th && hasClass(th, 'document-table__numeric'), '分布 numeric 列: ' + label);
      }
      for (const [metric, score] of [['numeric-perfect', '1'], ['numeric-zero', '0']]) {
        const row = find(root, node => node.tag === 'tr'
          && node.children.some(child => child.textContent === metric));
        assert.deepEqual(row.children.map(child => child.textContent),
          [metric, '1', '-', '-', '1', score, score, score, '0'],
          '数值评分显示真实分数，布尔通过数为不适用');
      }
      assert.match(root.textContent, /Baseline：base-g8/, '详情页保留 Baseline 引用');
      assert.match(root.textContent, /Gate 报告引用：gate-g8/, '详情页保留 Gate 报告引用');
      assert.match(root.textContent, /结果数超出扫描上限（5000）/, '扫描帽截断提示');
      assert.match(root.textContent, /通过\/质量不通过仅统计已有布尔判定/, '评分说明保留');
      const langfuseRow = find(root, node => node.tag === 'tr'
        && node.children.some(child => child.textContent === 'langfuse'));
      assert.ok(langfuseRow
        && find(langfuseRow, n => n.tag === 'a' && n.textContent === '查看 Langfuse 会话'),
        'langfuse 行保留配置地址链接');
      const webhookRow = find(root, node => node.tag === 'tr'
        && node.children.some(child => child.textContent === 'webhook'));
      assert.ok(webhookRow && !find(webhookRow, n => n.tag === 'a'),
        'webhook 行不渲染外链');
      const deliveryCounts = find(root, node => hasClass(node, 'evaluations-delivery-counts'));
      assert.ok(deliveryCounts, '投递计数去徽章化容器');
      assert.ok(!find(deliveryCounts, node => typeof node.className === 'string'
        && node.className.split(/\s+/).includes('badge')), '投递计数不得使用徽章');
      assert.match(deliveryCounts.textContent, /1,234/);
      assert.match(deliveryCounts.textContent, /dead_letter/);
    } finally {
      connectedBody = savedG8c.connected;
      context.location = savedG8c.location;
    }

    // G8c-2) openResultModal：尝试列 numeric，0 与 null 分别落 0 与 -
    api.listResults = async () => ({
      items: [{
        result_id: 'res-g8', metric_name: 'm-1', provenance: 'automatic',
        status: 'value', passed: true, typed_value: 0.9, created_at: '',
        session_id: 'detail-session',
      }], next_cursor: null,
    });
    api.getResult = async () => ({
      result: {
        result_id: 'res-g8', metric_name: 'm-1', provenance: 'automatic',
        status: 'value', passed: true, typed_value: 0.9,
        explanation: 'tool contract satisfied', created_at: '',
      },
      evidence_summary: { target: { service: 'n-agent', session_id: 'detail-session', run_id: 'detail-run' } },
      deliveries: [
        { sink: 'langfuse', projection_version: 'p1', status: 'verified', attempt_count: 0 },
        { sink: 'webhook', projection_version: 'p1', status: 'pending', attempt_count: null },
      ],
    });
    await moduleApi.refresh(state('results'));
    // Langfuse 会话直达入口在评分明细列表操作列（自详情弹窗移入）：
    // 携带具体 session_id、新标签页打开、noopener
    const listLangfuseLink = find(root, node => node.tag === 'a'
      && node.textContent === 'Langfuse');
    assert.ok(listLangfuseLink, '有来源会话时操作列展示 Langfuse 入口');
    assert.equal(listLangfuseLink.href,
      'http://langfuse.localhost/project/n-agent-local-project/sessions/detail-session',
      'Langfuse 链接携带具体 session_id');
    assert.equal(listLangfuseLink.target, '_blank', 'Langfuse 会话新标签页打开');
    assert.equal(listLangfuseLink.rel, 'noopener noreferrer', 'Langfuse 外链保持 noopener');
    await findButton('详情', root).handlers.click();
    await flush();
    const attemptTh = findTh(body, '尝试');
    assert.match(body.textContent, /res-g8/, '结果ID保留在详情');
    assert.match(body.textContent, /detail-run/, '详情展示真实 Run ID');
    assert.ok(find(body, node => node.tag === 'a'
      && node.href === '/observations/sessions/detail-session'
      && node.textContent === '详情会话标题'), '详情来源会话展示会话名称并保留直达链接');
    assert.ok(attemptTh && hasClass(attemptTh, 'document-table__numeric'), '投递尝试列 numeric');
    const attemptTds = findAll(body, node => node.tag === 'td' && hasClass(node, 'document-table__numeric'))
      .map(node => node.textContent);
    assert.ok(attemptTds.includes('0'), 'attempt_count=0 显示 0');
    assert.ok(attemptTds.includes('-'), 'attempt_count=null 回落 -');
    // Langfuse 入口已移至列表操作列，详情弹窗不再渲染（按弹窗 frame 范围核对，
    // 避免命中列表操作列的 Langfuse 链接）
    const langfuseModalFrame = find(body, node => hasClass(node, 'modal-backdrop')
      && hasClass(node, 'evaluations-modal')
      && find(node, inner => inner.tag === 'h4' && inner.textContent === '评分详情'));
    assert.ok(langfuseModalFrame, '评分详情弹窗已打开');
    assert.equal(find(langfuseModalFrame, node => node.tag === 'a'
      && node.textContent === 'Langfuse'), undefined,
      '详情弹窗不再渲染 Langfuse 会话入口');
    // run 粒度等无 session_id 的评分不渲染误导性 List 入口
    const langfuseBaseGetResult = api.getResult;
    api.getResult = async () => ({
      result: { result_id: 'res-run', metric_name: 'm-1', provenance: 'automatic',
        status: 'value', passed: true, typed_value: 0.9, created_at: '' },
      evidence_summary: { target: { service: 'n-agent', run_id: 'run-only' } },
      deliveries: [
        { sink: 'langfuse', projection_version: 'p1', status: 'verified', attempt_count: 1 },
      ],
    });
    const noSessionClose = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
    if (noSessionClose) await noSessionClose.handlers.click();
    await flush();
    await findButton('详情', root).handlers.click();
    await flush();
    const noSessionModalFrame = find(body, node => hasClass(node, 'modal-backdrop')
      && hasClass(node, 'evaluations-modal')
      && find(node, inner => inner.tag === 'h4' && inner.textContent === '评分详情'));
    assert.equal(noSessionModalFrame
      && find(noSessionModalFrame, node => node.tag === 'a' && node.textContent === 'Langfuse'),
      undefined, '无 session_id 时详情弹窗不渲染 Langfuse 入口');
    // 列表行无 session_id 时操作列同样不渲染 Langfuse 入口
    const langfuseBaseListResults = api.listResults;
    api.listResults = async () => ({
      items: [{
        result_id: 'res-run', metric_name: 'm-1', provenance: 'automatic',
        status: 'value', passed: true, typed_value: 0.9, created_at: '',
      }], next_cursor: null,
    });
    await moduleApi.refresh(state('results'));
    assert.equal(find(root, node => node.tag === 'a' && node.textContent === 'Langfuse'), undefined,
      '无 session_id 行操作列不渲染 Langfuse 入口');
    api.listResults = langfuseBaseListResults;
    await moduleApi.refresh(state('results'));
    // 恢复 G8c-2 fixture 并重开详情，后续基准 value 用例依赖该 modal 处于打开态
    api.getResult = langfuseBaseGetResult;
    const restoreSessionClose = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
    if (restoreSessionClose) await restoreSessionClose.handlers.click();
    await flush();
    await findButton('详情', root).handlers.click();
    await flush();

    // spec-261123："结果"文字框：状态含义/判定值/说明/跳过原因/失败分类/
    // 作业状态/领取次数，段间空行，textContent 安全渲染
    // T1：保存原始 mock 与 alerts 快照，try/finally 恢复，避免异常场景
    // 污染后续用例；openResultModal 异常路径收尾后由既有 resultClose 关闭
    const baseGetResult = api.getResult;
    const baseAlerts = alerts.slice();
    const createdTagsBeforeResultBox = createdTags.length;
    let getResultCalls = 0;
    const resultFrameCount = () => findAll(body, node => hasClass(node, 'modal-backdrop')
      && hasClass(node, 'evaluations-modal')
      && find(node, inner => inner.tag === 'h4'
        && inner.textContent === '评分详情')).length;
    const findResultBox = () => find(body,
      node => node.tag === 'pre' && hasClass(node, 'evaluations-result-detail'));
    try {
      const reopenResultDetail = async () => {
        const closeBtn = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
        if (closeBtn) await closeBtn.handlers.click();
        await flush();
        assert.equal(resultFrameCount(), 0, '关闭后评分详情 frame 已移除');
        await findButton('详情', root).handlers.click();
        await flush();
      };
      const findResultBoxCount = () => findAll(body,
        node => node.tag === 'pre' && hasClass(node, 'evaluations-result-detail')).length;

      // 表驱动 runner：resultBoxCases 循环与下方独立用例共用同一套断言
      // （一次性 getResult 计数、无错误提示、文字框存在、segments join
      // 逐字核对）。options.light=true 供 resultBoxCases 循环保持既有
      // 覆盖口径：跳过唯一文字框计数、关闭后 frame 移除与响应快照核对。
      const runResultBoxCase = async (c, options) => {
        const light = !!(options && options.light);
        const response = {
          result: Object.assign({
            result_id: 'res-box', metric_name: 'm-1', provenance: 'automatic',
            created_at: '',
          }, c.result),
          job: c.job === undefined ? null : c.job,
          evidence_summary: {},
          deliveries: c.deliveries || [],
          attempts: c.attempts,
        };
        const responseSnapshot = (c.noSnapshot || light)
          ? null : JSON.parse(JSON.stringify(response));
        api.getResult = async () => response;
        const runnerGetResult = api.getResult;
        api.getResult = async () => { getResultCalls += 1; return runnerGetResult(); };
        getResultCalls = 0;
        const runnerAlertsBefore = alerts.length;
        await reopenResultDetail();
        assert.equal(getResultCalls, 1, '打开详情只调用一次 getResult: ' + c.name);
        assert.equal(alerts.length, runnerAlertsBefore, '合法降级数据不新增错误提示: ' + c.name);
        const box = findResultBox();
        assert.ok(box, '结果文字框存在: ' + c.name);
        if (!light) {
          assert.equal(findResultBoxCount(), 1, '结果文字框恰为一个: ' + c.name);
        }
        assert.equal(box.children.length, 0, '结果文字框无子元素: ' + c.name);
        for (const re of (c.expect || [])) {
          assert.match(box.textContent, re, c.name);
        }
        for (const absentText of (c.absent || [])) {
          assert.doesNotMatch(box.textContent, new RegExp(absentText),
            c.name + ' 不应出现: ' + absentText);
        }
        assert.equal(box.textContent, c.segments.join('\n\n'),
          '结果文字框段落顺序与空行分隔: ' + c.name);
        if (!light) {
          const runnerClose = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
          if (runnerClose) await runnerClose.handlers.click();
          await flush();
          assert.equal(resultFrameCount(), 0, '关闭后评分详情 frame 已移除: ' + c.name);
          if (!c.noSnapshot) {
            assert.deepEqual(JSON.parse(JSON.stringify(response)), responseSnapshot,
              '渲染不修改 getResult 响应: ' + c.name);
          }
        }
      };

      // 基准 value 用例（passed=true）
      {
        const resultBox = findResultBox();
        assert.ok(resultBox, '结果详情须提供"结果"文字框（pre.evaluations-result-detail）');
        assert.equal(resultBox.children.length, 0, '结果文字框 textContent 安全渲染，无子元素');
        assert.ok(/\n\n/.test(resultBox.textContent), '结果文字框各段以空行分隔');
        assert.match(resultBox.textContent, /状态：通过 — 评估器产出了判定值，质量判定通过/);
        assert.match(resultBox.textContent, /判定值：0\.90；门禁判定：通过/);
        assert.match(resultBox.textContent, /结果说明：tool contract satisfied/);
        assert.equal(resultFrameCount(), 1, '评分详情 frame 打开时恰好挂载一个');
        assert.equal(findResultBoxCount(), 1, '结果文字框在详情弹窗内恰为一个');
        // 区块顺序：kv 区 -> "结果"标题 -> pre 文字框 -> 投递标题（基准
        // fixture 含两条投递，顺序必须在有投递数据时成立）
        const detailKids = resultBox.parentElement.children;
        const kvBlock = detailKids.find(node => hasClass(node, 'policy-list'));
        const resultTitle = detailKids.find(node => hasClass(node, 'evaluations-block-title')
          && find(node, inner => hasClass(inner, 'panel-title') && inner.textContent === '结果'));
        const deliveryTitle = detailKids.find(node => hasClass(node, 'evaluations-block-title')
          && find(node, inner => hasClass(inner, 'panel-title') && inner.textContent === '投递'));
        assert.ok(kvBlock && resultTitle && deliveryTitle, 'kv 区、结果标题与投递标题均在弹窗内');
        assert.equal(detailKids.indexOf(resultTitle), detailKids.indexOf(kvBlock) + 1,
          '结果区块紧跟 kv 区');
        assert.equal(detailKids.indexOf(resultBox), detailKids.indexOf(resultTitle) + 1,
          '结果文字框紧跟结果区块标题');
        assert.equal(detailKids.indexOf(deliveryTitle), detailKids.indexOf(resultBox) + 1,
          '投递区块紧跟结果文字框');
        // 按预期段落数组核对顺序与 join('\n\n')（基准 fixture 全段确定）
        assert.equal(resultBox.textContent, [
          '状态：通过 — 评估器产出了判定值，质量判定通过',
          '判定值：0.90；门禁判定：通过',
          '结果说明：tool contract satisfied',
        ].join('\n\n'), '基准用例段落顺序与空行分隔');
      }

      // 分状态/降级用例表（segments 为按 spec 构造的预期段落数组，逐字固定）
      const skipStatusText = '状态：跳过 — 该指标对此样本未执行或不可评估，'
        + '原因可来自评估器或调度预算等前置检查（不是 0 分也不是失败，统计分母不含它）';
      const errorStatusText = '状态：评估失败 — 本条结果未形成有效质量判定，'
        + '可能来自执行异常或作业终止（不计入统计分母，单独计入异常）；'
        + '不据此断言整个作业从未产生其它指标的判定';
      const valueNeutralText = '状态：数值 — 已产出判定值，未提供门禁判定，不推断通过或质量不通过';
      const resultBoxCases = [
        { name: 'value-passed-false',
          result: { status: 'value', passed: false, typed_value: false }, job: null,
          segments: ['状态：质量不通过 — 评估器产出了判定值，但未达到通过标准',
            '判定值：false；门禁判定：不通过'],
          expect: [/状态：质量不通过 — 评估器产出了判定值，但未达到通过标准/, /判定值：false；门禁判定：不通过/] },
        { name: 'value-passed-null-zero',
          result: { status: 'value', passed: null, typed_value: 0 }, job: null,
          segments: [valueNeutralText, '判定值：0.00；门禁判定：无门禁判定'],
          expect: [/状态：数值 — 已产出判定值，未提供门禁判定，不推断通过或质量不通过/, /判定值：0.00；门禁判定：无门禁判定/] },
        { name: 'value-passed-undefined-dash',
          result: { status: 'value', passed: undefined, typed_value: null }, job: null,
          segments: [valueNeutralText, '判定值：-；门禁判定：无门禁判定'],
          expect: [/状态：数值 — /, /判定值：-；门禁判定：无门禁判定/] },
        { name: 'skipped-full',
          result: { status: 'skipped', skip_reason: 'evidence_missing', passed: null, typed_value: null, explanation: '缺少可核实的副作用证据，不能仅凭完成自述判定', evaluation_trace_id: 'trace-abc-0000' },
          job: { status: 'skipped', error_type: null, attempt_count: 1 },
          segments: [skipStatusText,
            '结果说明：缺少可核实的副作用证据，不能仅凭完成自述判定',
            '跳过原因：evidence_missing（缺少可核实证据）',
            '作业状态：skipped', '作业领取次数：1', '评估 Trace：trace-abc-0000'],
          expect: [/状态：跳过 — /, /跳过原因：evidence_missing（缺少可核实证据）/, /结果说明：缺少可核实的副作用证据，不能仅凭完成自述判定/, /作业状态：skipped/, /作业领取次数：1/, /评估 Trace：trace-abc-0000/],
          absent: ['判定值', '失败分类'] },
        { name: 'error-network',
          result: { status: 'error', passed: null, typed_value: null, explanation: 'job failed: network' },
          job: { status: 'error', error_type: 'network', attempt_count: 4 },
          segments: [errorStatusText, '结果说明：job failed: network',
            '失败分类：network（网络错误）', '作业状态：error', '作业领取次数：4'],
          expect: [/状态：评估失败 — /, /失败分类：network（网络错误）/, /作业状态：error/, /作业领取次数：4/],
          absent: ['已重试', '判定值', '跳过原因'] },
        { name: 'skipped-missing-reason-and-explanation',
          result: { status: 'skipped', skip_reason: undefined, passed: null, typed_value: null },
          job: { status: 'error', error_type: '', attempt_count: 0 },
          segments: [skipStatusText, '跳过原因：未记录', '作业状态：error', '作业领取次数：0'],
          expect: [/跳过原因：未记录/, /作业领取次数：0/],
          absent: ['结果说明', '失败分类'] },
        { name: 'error-unknown-type-bad-count',
          result: { status: 'error', passed: null, typed_value: null, explanation: 'job failed: unknown_kind' },
          job: { status: 'error', error_type: 'unknown_kind', attempt_count: 'x' },
          segments: [errorStatusText, '结果说明：job failed: unknown_kind',
            '失败分类：unknown_kind', '作业状态：error', '作业领取次数：未记录'],
          expect: [/失败分类：unknown_kind/, /作业领取次数：未记录/, /作业状态：error/] },
        { name: 'error-non-integer-count-html-explanation',
          result: { status: 'error', passed: null, typed_value: null, explanation: '<img src=x onerror=alert(1)>' },
          job: { status: 'error', error_type: 'network', attempt_count: 1.5 },
          segments: [errorStatusText, '结果说明：<img src=x onerror=alert(1)>',
            '失败分类：network（网络错误）', '作业状态：error', '作业领取次数：未记录'],
          expect: [/结果说明：<img src=x onerror=alert\(1\)>/, /作业领取次数：未记录/] },
        { name: 'error-negative-count',
          result: { status: 'error', passed: null, typed_value: null, explanation: 'job failed: network' },
          job: { status: 'error', error_type: 'timeout', attempt_count: -1 },
          segments: [errorStatusText, '结果说明：job failed: network',
            '失败分类：timeout（超时）', '作业状态：error', '作业领取次数：未记录'],
          expect: [/失败分类：timeout（超时）/, /作业领取次数：未记录/] },
        { name: 'human-provenance-no-job',
          result: { status: 'value', passed: true, typed_value: true, provenance: 'human', explanation: '人工复核通过' },
          job: null,
          segments: ['状态：通过 — 评估器产出了判定值，质量判定通过',
            '判定值：true；门禁判定：通过', '结果说明：人工复核通过'],
          expect: [/状态：通过 — /, /结果说明：人工复核通过/],
          absent: ['失败分类', '作业状态', '作业领取次数'] },
        { name: 'skipped-unknown-reason-injection-fields',
          result: { status: 'skipped', skip_reason: '<script>alert(1)</script>', passed: null, typed_value: null, explanation: '长'.repeat(500), evaluation_trace_id: '<img src=x>' },
          job: { status: 'skipped', error_type: null, attempt_count: 2 },
          segments: [skipStatusText, '结果说明：' + '长'.repeat(500),
            '跳过原因：<script>alert(1)</script>', '作业状态：skipped',
            '作业领取次数：2', '评估 Trace：<img src=x>'],
          expect: [/跳过原因：<script>alert\(1\)<\/script>/, /评估 Trace：<img src=x>/, /作业领取次数：2/],
          absent: ['失败分类'] },
        { name: 'error-unknown-type-injection',
          result: { status: 'error', passed: null, typed_value: null, explanation: 'job failed: <b>x</b>' },
          job: { status: 'error', error_type: '<b>x</b>', attempt_count: 2 },
          segments: [errorStatusText, '结果说明：job failed: <b>x</b>',
            '失败分类：<b>x</b>', '作业状态：error', '作业领取次数：2'],
          expect: [/失败分类：<b>x<\/b>/, /结果说明：job failed: <b>x<\/b>/] },
        { name: 'unknown-status-no-job',
          result: { status: 'weird', passed: undefined, typed_value: false }, job: null,
          segments: ['状态：weird — 无法解释该结果状态，不映射为通过、跳过或失败'],
          expect: [/状态：weird — 无法解释该结果状态，不映射为通过、跳过或失败/],
          absent: ['判定值', '失败分类', '作业状态', '作业领取次数', 'undefined'] },
      ];
      for (const c of resultBoxCases) {
        await runResultBoxCase(c, { light: true });
      }

      // 全部八个 skip_reason 已知标签 + 未知/原型名/缺失降级（期望文案
      // 固定字面量，不从被测映射生成）
      const skipReasonCopies = [
        ['missing_reference', '缺少参考答案'],
        ['not_applicable', '指标不适用'],
        ['no_answer', '参考相关性标注中无相关项'],
        ['evidence_missing', '缺少可核实证据'],
        ['redacted_evidence', '证据已脱敏'],
        ['evidence_oversized', '证据超出大小上限'],
        ['budget_exhausted', '评估预算耗尽'],
        ['consistency', '一致性检查未通过'],
      ];
      for (const [reason, label] of skipReasonCopies) {
        await runResultBoxCase({
          name: 'skip-reason-' + reason,
          result: { status: 'skipped', skip_reason: reason },
          segments: [skipStatusText, '跳过原因：' + reason + '（' + label + '）'],
        });
      }
      for (const rawReason of ['toString', 'constructor', '__proto__', 'unknown_kind']) {
        await runResultBoxCase({
          name: 'skip-reason-raw-' + rawReason,
          result: { status: 'skipped', skip_reason: rawReason },
          segments: [skipStatusText, '跳过原因：' + rawReason],
        });
      }
      await runResultBoxCase({
        name: 'skip-reason-null', result: { status: 'skipped', skip_reason: null },
        segments: [skipStatusText, '跳过原因：未记录'],
      });
      await runResultBoxCase({
        name: 'skip-reason-blank', result: { status: 'skipped', skip_reason: '   ' },
        segments: [skipStatusText, '跳过原因：未记录'],
      });

      // 全部十二个 error_type 已知标签 + other/未知/缺失降级 + 投递冲突字段
      const errorTypeCopies = [
        ['network', '网络错误'], ['rate_limit', '限流'], ['timeout', '超时'],
        ['format_error', '响应格式错误'], ['deadline_exceeded', '作业超期'],
        ['attempt_cap_exceeded', '尝试次数上限耗尽'], ['budget_exhausted', '预算耗尽'],
        ['auth', '认证失败'], ['conflict', '冲突'], ['judge_error', 'Judge 调用错误'],
        ['worker_error', 'worker 内部错误'], ['cancelled', '已取消'],
      ];
      for (const [type, label] of errorTypeCopies) {
        await runResultBoxCase({
          name: 'error-type-' + type,
          result: { status: 'error' },
          job: { status: 'error', error_type: type, attempt_count: 2 },
          segments: [errorStatusText, '失败分类：' + type + '（' + label + '）',
            '作业状态：error', '作业领取次数：2'],
        });
      }
      await runResultBoxCase({
        name: 'error-type-other', result: { status: 'error' },
        job: { status: 'error', error_type: 'other', attempt_count: 2 },
        segments: [errorStatusText, '失败分类：other', '作业状态：error', '作业领取次数：2'],
      });
      await runResultBoxCase({
        name: 'error-type-blank', result: { status: 'error' },
        job: { status: 'error', error_type: '   ', attempt_count: 0 },
        segments: [errorStatusText, '失败分类：未记录', '作业状态：error', '作业领取次数：0'],
      });
      await runResultBoxCase({
        name: 'error-type-null', result: { status: 'error' },
        job: { status: 'error', error_type: null, attempt_count: 3 },
        segments: [errorStatusText, '失败分类：未记录', '作业状态：error', '作业领取次数：3'],
      });
      await runResultBoxCase({
        name: 'error-type-missing', result: { status: 'error' },
        job: { status: 'error', attempt_count: 1 },
        segments: [errorStatusText, '失败分类：未记录', '作业状态：error', '作业领取次数：1'],
      });
      // deliveries 上的 last_error_type/dead_letter 与 job.error_type 冲突时，
      // 文本只允许使用 job.error_type（投递状态仅在投递区展示）
      await runResultBoxCase({
        name: 'error-type-delivery-conflict', result: { status: 'error' },
        job: { status: 'error', error_type: 'auth', attempt_count: 1 },
        deliveries: [{ sink: 'langfuse', projection_version: 'p1', status: 'dead_letter',
          last_error_type: 'timeout', dead_letter: true }],
        segments: [errorStatusText, '失败分类：auth（认证失败）',
          '作业状态：error', '作业领取次数：1'],
        absent: ['timeout', '超时'],
      });

      // passed 意外类型走中性"数值"与"无门禁判定"；typed_value 对象/数组 JSON
      await runResultBoxCase({
        name: 'value-passed-string-true',
        result: { status: 'value', passed: 'true', typed_value: 1 },
        segments: [valueNeutralText, '判定值：1.00；门禁判定：无门禁判定'],
      });
      await runResultBoxCase({
        name: 'value-passed-number-1',
        result: { status: 'value', passed: 1, typed_value: 2.5 },
        segments: [valueNeutralText, '判定值：2.50；门禁判定：无门禁判定'],
      });
      await runResultBoxCase({
        name: 'value-passed-object-typed-object',
        result: { status: 'value', passed: {}, typed_value: { a: 1 } },
        segments: [valueNeutralText, '判定值：{"a":1}；门禁判定：无门禁判定'],
      });
      await runResultBoxCase({
        name: 'value-typed-array',
        result: { status: 'value', passed: null, typed_value: [1, 'x'] },
        segments: [valueNeutralText, '判定值：[1,"x"]；门禁判定：无门禁判定'],
      });

      // 缺失/空白结果状态显示"状态未知"，且不显示判定值段
      const unknownStatusText = '状态：状态未知 — 无法解释该结果状态，不映射为通过、跳过或失败';
      await runResultBoxCase({
        name: 'status-missing', result: { typed_value: false },
        segments: [unknownStatusText], absent: ['判定值'],
      });
      await runResultBoxCase({
        name: 'status-blank', result: { status: '   ', typed_value: false },
        segments: [unknownStatusText], absent: ['判定值'],
      });

      // job.status 缺失/空白/未知/进行中原值；成功结果有 job 时同样展示
      await runResultBoxCase({
        name: 'job-status-missing', result: { status: 'error' },
        job: { error_type: 'network', attempt_count: 1 },
        segments: [errorStatusText, '失败分类：network（网络错误）',
          '作业状态：未记录', '作业领取次数：1'],
      });
      await runResultBoxCase({
        name: 'job-status-blank', result: { status: 'error' },
        job: { status: '', error_type: 'network', attempt_count: 1 },
        segments: [errorStatusText, '失败分类：network（网络错误）',
          '作业状态：未记录', '作业领取次数：1'],
      });
      await runResultBoxCase({
        name: 'job-status-unknown', result: { status: 'error' },
        job: { status: 'weird-job', error_type: 'network', attempt_count: 1 },
        segments: [errorStatusText, '失败分类：network（网络错误）',
          '作业状态：weird-job', '作业领取次数：1'],
      });
      await runResultBoxCase({
        name: 'job-status-running', result: { status: 'error' },
        job: { status: 'running', error_type: 'network', attempt_count: 1 },
        segments: [errorStatusText, '失败分类：network（网络错误）',
          '作业状态：running', '作业领取次数：1'],
      });
      await runResultBoxCase({
        name: 'value-with-succeeded-job-attempts',
        result: { status: 'value', passed: true, typed_value: true },
        job: { status: 'succeeded', attempt_count: 0 },
        attempts: [{ attempt_no: 1 }, { attempt_no: 2 }, { attempt_no: 3 },
          { attempt_no: 4 }, { attempt_no: 5 }],
        segments: ['状态：通过 — 评估器产出了判定值，质量判定通过',
          '判定值：true；门禁判定：通过', '作业状态：succeeded', '作业领取次数：0'],
        absent: ['作业领取次数：5'],
      });

      // attempt_count 缺失/null/数字字符串/超出安全整数 -> 未记录
      // （0/1/2/负数/小数/'x' 已由上方用例覆盖）
      const attemptCountCases = [
        ['missing', undefined], ['null', null], ['string-2', '2'],
        ['above-max-safe', Number.MAX_SAFE_INTEGER + 1],
      ];
      for (const [countName, countValue] of attemptCountCases) {
        await runResultBoxCase({
          name: 'attempt-count-' + countName, result: { status: 'error' },
          job: { status: 'error', error_type: 'network', attempt_count: countValue },
          segments: [errorStatusText, '失败分类：network（网络错误）',
            '作业状态：error', '作业领取次数：未记录'],
        });
      }

      // Trace 缺失/null/空白时整段省略（非空原样已由 skipped-full 覆盖）
      const traceAbsentSegments = [skipStatusText,
        '跳过原因：evidence_missing（缺少可核实证据）'];
      await runResultBoxCase({
        name: 'trace-missing', result: { status: 'skipped', skip_reason: 'evidence_missing' },
        segments: traceAbsentSegments, absent: ['评估 Trace'],
      });
      await runResultBoxCase({
        name: 'trace-null',
        result: { status: 'skipped', skip_reason: 'evidence_missing', evaluation_trace_id: null },
        segments: traceAbsentSegments, absent: ['评估 Trace'],
      });
      await runResultBoxCase({
        name: 'trace-blank',
        result: { status: 'skipped', skip_reason: 'evidence_missing', evaluation_trace_id: '   ' },
        segments: traceAbsentSegments, absent: ['评估 Trace'],
      });

      // 可选文本字段意外类型：标量转 String，对象/数组 JSON，循环引用与
      // 抛错 toJSON 落"无法展示"；异常序列化 fixture 放在 explanation，
      // 避免无意要求重构既有 kvRow
      const circularExplanation = {};
      circularExplanation.self = circularExplanation;
      const explanationCases = [
        ['boolean-true', true, '结果说明：true', false],
        ['number', 42, '结果说明：42', false],
        ['object-json', { a: 1 }, '结果说明：{"a":1}', false],
        ['array-json', [1, 'x'], '结果说明：[1,"x"]', false],
        // 循环引用与抛错 toJSON 无法 JSON 快照，跳过响应不可变比较
        ['circular', circularExplanation, '结果说明：无法展示', true],
        ['tojson-throws', { toJSON: () => { throw new Error('nope'); } }, '结果说明：无法展示', true],
      ];
      for (const [explainName, explainValue, explainExpected, explainNoSnapshot] of explanationCases) {
        await runResultBoxCase({
          name: 'explanation-' + explainName,
          result: { status: 'error', explanation: explainValue },
          segments: [errorStatusText, explainExpected],
          noSnapshot: explainNoSnapshot,
        });
      }
      await runResultBoxCase({
        name: 'explanation-blank', result: { status: 'error', explanation: '   ' },
        segments: [errorStatusText], absent: ['结果说明'],
      });

      // status=error 且无 job（human 来源兜底）：失败分类与作业段省略
      await runResultBoxCase({
        name: 'error-no-job', result: { status: 'error', explanation: 'x' },
        segments: [errorStatusText, '结果说明：x'],
        absent: ['失败分类', '作业状态', '作业领取次数'],
      });

      // 长说明断言须放在独立 fixture；上一循环最后一项不含长说明。
      {
        // 此处先重开指定长说明 fixture，再断言，不能读取上一轮未知状态 fixture。
        api.getResult = async () => ({
          result: { status: 'value', passed: null, typed_value: 0,
            explanation: '首行\n' + '长'.repeat(500) + '\n末行' },
          job: null, evidence_summary: {}, deliveries: [],
        });
        await reopenResultDetail();
        assert.ok(findResultBox().textContent.includes('结果说明：首行\n' + '长'.repeat(500) + '\n末行'),
          '长说明和原始换行完整保留不截断');
        assert.equal(findResultBox().textContent, [
          valueNeutralText,
          '判定值：0.00；门禁判定：无门禁判定',
          '结果说明：首行\n' + '长'.repeat(500) + '\n末行',
        ].join('\n\n'), '长说明段落顺序与空行分隔完整');
      }
      // 注入字符串不得创建 img/script 元素（复检错误路径 mock）
      api.getResult = async () => ({
        result: { result_id: 'res-box', metric_name: 'm-1', provenance: 'automatic',
          status: 'error', passed: null, typed_value: null,
          explanation: '<img src=x onerror=alert(1)>', created_at: '' },
        job: { status: 'error', error_type: 'network', attempt_count: 1.5 },
        evidence_summary: {}, deliveries: [],
      });
      await reopenResultDetail();
      {
        const injectedBox = findResultBox();
        assert.ok(injectedBox, '注入复检用例结果文字框存在');
        assert.ok(!find(injectedBox, node => node.tag === 'img' || node.tag === 'script'),
          '注入 HTML 字符串不得创建 img/script 元素');
      }

      // 请求失败：沿用既有提示，不挂载弹窗
      alerts.length = 0;
      api.getResult = async () => { throw new Error('boom'); };
      await reopenResultDetail();
      assert.match(alerts.join('\n'), /结果详情加载失败/, '请求失败沿用既有提示');
      assert.ok(!findResultBox(), '请求失败不挂载结果文字框');

      // 非法响应（null）：同样提示加载失败并返回
      alerts.length = 0;
      api.getResult = async () => null;
      await reopenResultDetail();
      assert.match(alerts.join('\n'), /结果详情加载失败/, '非法响应提示加载失败');
      assert.equal(alerts.length, 1, '非法响应只提示一次加载失败');
      assert.equal(resultFrameCount(), 0, '非法响应不挂载评分详情 frame');
      assert.ok(!findResultBox(), '非法响应不挂载结果文字框');

      // 非法响应逐项覆盖（null 由上方用例覆盖）：标量/数组/空对象与
      // result 字段非法；每次记录评分详情 frame 数量与 alerts 长度，
      // 断言仅追加一次加载失败提示且未挂载评分详情 frame
      const invalidResultResponses = [
        ['标量数字', 42], ['标量字符串', 'nope'],
        ['数组', [{ result: { status: 'value' } }]], ['空对象', {}],
        ['result-null', { result: null }], ['result-数字', { result: 42 }],
        ['result-数组', { result: [] }], ['result-字符串', { result: 'x' }],
      ];
      for (const [badName, bad] of invalidResultResponses) {
        alerts.length = 0;
        api.getResult = async () => bad;
        await reopenResultDetail();
        assert.match(alerts.join('\n'), /结果详情加载失败/, '非法响应提示加载失败: ' + badName);
        assert.equal(alerts.length, 1, '非法响应只提示一次加载失败: ' + badName);
        assert.equal(resultFrameCount(), 0, '非法响应不挂载评分详情 frame: ' + badName);
        assert.ok(!findResultBox(), '非法响应不挂载结果文字框: ' + badName);
      }

      // 收尾：恢复合法详情并验证关闭，交由下方既有 resultClose 再次打开收尾
      api.getResult = baseGetResult;
      await reopenResultDetail();
      assert.ok(findResultBox(), '恢复合法 mock 后结果文字框正常渲染');
      const preCloseBtn = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
      if (preCloseBtn) await preCloseBtn.handlers.click();
      await flush();
      assert.equal(resultFrameCount(), 0, '收尾关闭后评分详情 frame 已移除');
      // 打开详情全过程不新增 Trace 请求类元素（img/script/iframe）
      const newCreatedTags = createdTags.slice(createdTagsBeforeResultBox);
      assert.ok(!newCreatedTags.some(tag => tag === 'img' || tag === 'script' || tag === 'iframe'),
        '打开详情未新增 Trace 请求类元素');
      await reopenResultDetail();
    } finally {
      api.getResult = baseGetResult;
      alerts.length = 0;
      for (const baseAlert of baseAlerts) alerts.push(baseAlert);
    }

    const resultClose = find(body, node => hasClass(node, 'modal-close') && node.handlers.click);
    if (resultClose) await resultClose.handlers.click();

    // G8d) compare S10：七列 numeric、null 回落 -、区块 titleGroup
    api.listExperiments = async () => ({
      items: [
        { experiment_id: 'exp-g8', dataset_id: 'ds-1', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' },
        { experiment_id: 'exp-base', dataset_id: 'ds-1', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' },
      ], next_cursor: null,
    });
    api.getExperiment = async id => ({
      experiment: {
        experiment_id: id, dataset_id: 'ds-1', dataset_version: 'v1',
        mode: 'replay', status: 'completed', created_at: '',
      },
      coverage: { results_total: 0, value_results: 0, error_or_skipped_results: 0 },
      distribution: {}, delivery_status: {}, baseline: null, gate_report_ref: null,
    });
    // G8d 详情页化：连接 root + pathname 驱动 init 分流；对比基线入口在
    // 实验汇总操作列，详情页仅保留低覆盖断言，finally 恢复现场
    const savedG8d = { location: context.location, connected: connectedBody };
    try {
      connectedBody = root;
      context.location = { pathname: '/evaluations/experiments/exp-g8', search: '' };
      await moduleApi.init(state('experiments'));
      assert.match(root.textContent, /低覆盖：该实验尚无评估结果/, '零结果低覆盖提示');
      assert.ok(!findButton('与基线对比', root), '详情页无与基线对比按钮');
      context.location = { pathname: '/evaluations/experiments', search: '' };
      await moduleApi.refresh(state('experiments'));
      await findButton('对比基线', root).handlers.click();
      await flush();
      const g8CompareForm = find(body, node => node.tag === 'form');
    api.compareExperiments = async () => ({
      evidence_basis: 'ledger_reconstruction', denominator_basis: 'observed',
      candidate: { experiment_id: 'exp-g8' }, baseline: { experiment_id: 'exp-base' },
      metrics: [{
        metric_name: 'm-1', paired_cases: 1000,
        candidate: { value_count: 500, macro_value: null },
        baseline: { value_count: 500, macro_value: 0.42 },
        diff: null, paired_ci_lower: null,
      }],
      delivery_status_counts: { langfuse: { verified: 1, pending: 0 } },
      policy_fingerprint: 'fp-g8',
      conclusion: { state: 'inconclusive', reasons: ['r1'], denominator_basis: 'observed' },
    });
    await g8CompareForm.handlers.submit({ preventDefault() {} });
    await flush();
    assert.ok(find(body, node => hasClass(node, 'panel-title') && node.textContent === '配对指标'),
      '配对指标区块使用 titleGroup');
    assert.ok(find(body, node => hasClass(node, 'panel-title') && /投递状态/.test(node.textContent)),
      '投递状态区块使用 titleGroup');
    assert.ok(find(body, node => hasClass(node, 'panel-title') && node.textContent === '门禁结论'),
      '门禁结论区块使用 titleGroup');
    for (const label of ['配对case', '候选样本', '候选均值', '基线样本', '基线均值', '差值', 'CI下界']) {
      const th = findTh(body, label);
      assert.ok(th && hasClass(th, 'document-table__numeric'), '对比 numeric 列: ' + label);
    }
    const compareTds = findAll(body, node => node.tag === 'td' && hasClass(node, 'document-table__numeric'))
      .map(node => node.textContent);
    const dashCount = compareTds.filter(text => text === '-').length;
    assert.ok(dashCount >= 3, 'null 数值回落 -（macro_value/diff/ci）');
    assert.ok(compareTds.includes('1,000'), '配对样本千分位');
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
    } finally {
      connectedBody = savedG8d.connected;
      context.location = savedG8d.location;
    }
  } finally {
    Object.assign(api, g8Saved);
  }

  // G6) human 评估器：停用按钮置灰不隐藏、无 click、常驻说明、不发请求；
  // 非 human 行操作顺序启停→详情，CAS 合同不回归
  {
    const savedListEvaluators = api.listEvaluators;
    const savedListResult = listResult;
    const usageBefore = usageCalls.length;
    try {
      listResult = { items: [
        { definition_id: 'human.feedback', version: 'v1', metric_name: '*',
          target_kind: 'agent_run', method: 'human',
          usage: { online_enabled: false, revision: 0 } },
        { definition_id: 'kb.recall_at_5', version: 'v1', metric_name: 'kb.recall_at_5',
          target_kind: 'retrieval', method: 'deterministic',
          usage: { online_enabled: true, revision: 2 } },
      ], next_cursor: null };
      api.listEvaluators = async params => {
        calls.push(['listEvaluators']);
        listParamsHistory.push(params);
        return listResult;
      };
      await moduleApi.refresh(state('evaluators'));
      const stopButtons = findAll(root, node => node.tag === 'button' && node.textContent === '停用');
      assert.equal(stopButtons.length, 2, 'human 与已启用自动评估器各有一个停用按钮');
      const humanRow = stopButtons.map(btn => {
        let cursor = btn;
        while (cursor && cursor.tag !== 'tr') cursor = cursor.parentElement;
        return cursor;
      }).find(tr => tr && /human\.feedback/.test(tr.textContent));
      assert.ok(humanRow, 'human 行存在');
      const humanStop = find(humanRow, node => node.tag === 'button' && node.textContent === '停用');
      assert.equal(humanStop.disabled, true, 'human 停用按钮置灰');
      assert.ok(!humanStop.handlers.click, 'human 停用按钮无 click handler');
      assert.doesNotMatch(humanRow.textContent, /人工评估器不支持自动使用启停/, 'human 行不展示操作备注');
      assert.ok(findButton('详情', humanRow), 'human 行仍可打开详情');
      assert.equal(usageCalls.length, usageBefore, 'human 渲染不发起启停请求');

      const autoRow = (() => {
        let cursor = findButton('停用', root);
        while (cursor && cursor.tag !== 'tr') cursor = cursor.parentElement;
        return cursor;
      })();
      assert.ok(autoRow && /kb\.recall_at_5/.test(autoRow.textContent), '自动评估器行存在');
      const autoButtons = findAll(autoRow, node => node.tag === 'button').map(node => node.textContent);
      assert.ok(autoButtons.indexOf('停用') < autoButtons.indexOf('详情'), '操作列顺序启停→详情');
      const autoStop = findButton('停用', autoRow);
      assert.ok(autoStop && autoStop.disabled !== true, '自动评估器停用按钮可点击');
      await autoStop.handlers.click();
      assert.deepEqual(JSON.parse(JSON.stringify(usageCalls.at(-1))),
        ['kb.recall_at_5', 'v1', { online_enabled: false, expected_revision: 2 }],
        '自动评估器停用 CAS 载荷不变');
    } finally {
      api.listEvaluators = savedListEvaluators;
      listResult = savedListResult;
    }
  }

  // G7) ARIA 语义与 Tips/HelpText id 唯一：choiceGroup role=group +
  // aria-pressed 单 true；tooltip/help id 批内唯一且跨刷新无交集
  {
    const collectIdSnapshot = (scope) => {
      const groups = findAll(scope, node => node.attributes && node.attributes.role === 'group');
      const tooltips = findAll(scope, node => node.attributes && node.attributes.role === 'tooltip');
      const helps = findAll(scope, node => typeof node.className === 'string'
        && node.className.split(/\s+/).includes('evaluations-filter__help'));
      return { groups, tooltips, helps };
    };
    const assertAnnotationSelectSemantics = () => {
      // 人工标注两个筛选为同筛选行内的可搜索 combobox（20261220 规范：
      // 筛选下拉必须允许输入文字搜索选项）
      const stateSelect = find(root, node => node.name === 'annotation_state'
        && node.handlers.change);
      const reasonSelect = find(root, node => node.name === 'annotation_reason'
        && node.handlers.change);
      assert.ok(stateSelect && reasonSelect, '状态/原因两个筛选下拉同时存在');
      [stateSelect, reasonSelect].forEach((input) => {
        assert.equal(input.parentElement.className, 'evaluations-combobox',
          '筛选下拉须为 combobox 单控件（输入 + 菜单）');
        const menu = input.parentElement.children
          .find(node => node.attributes && node.attributes.role === 'listbox');
        const options = menu.children
          .filter(node => node.attributes && node.attributes['data-value'] !== undefined);
        assert.ok(options.length >= 2, '每个下拉至少两个选项');
        const committed = input.getAttribute('data-value');
        assert.ok(committed, '下拉始终有选中值');
        assert.ok(options.some(option => option.attributes['data-value'] === committed),
          '选中值必须是选项之一');
        assert.ok(input.name, 'combobox 输入框须有 name 提交键');
      });
      const reasonValues = reasonSelect.parentElement.children
        .find(node => node.attributes && node.attributes.role === 'listbox')
        .children.filter(node => node.attributes && node.attributes['data-value'] !== undefined)
        .map(node => node.attributes['data-value']);
      assert.ok(!reasonValues.includes('all'), '原因下拉禁止造 all 项');
      // 下拉筛选不再渲染 role=group 控件组
      assert.equal(find(root, node => node.attributes && node.attributes.role === 'group'
        && (node.attributes['aria-label'] === '标注状态'
          || node.attributes['aria-label'] === '标注原因')), undefined,
        '人工标注不再使用 role=group 筛选组');
    };
    const assertPressedGroupSemantics = (groups) => {
      assert.ok(groups.length >= 1, 'review 至少保留一个按钮选择组');
      groups.forEach((group) => {
        const buttons = group.children.filter(node => node.tag === 'button');
        const pressed = buttons.map(btn => btn.attributes['aria-pressed']);
        assert.ok(pressed.every(value => value === 'true' || value === 'false'),
          'aria-pressed 仅 true/false');
        assert.equal(pressed.filter(value => value === 'true').length, 1,
          '每组恰一个选中态');
        assert.ok(group.attributes['aria-label'], '组须有可访问名称');
      });
    };
    const assertTipContracts = (scope) => {
      const titledGroups = findAll(scope, node => hasClass(node, 'panel-title-group'));
      titledGroups.forEach((group) => {
        const tip = find(group, node => node.attributes && node.attributes.role === 'tooltip');
        if (tip) {
          assert.equal(group.attributes['aria-describedby'], tip.id, 'tip 关联 aria-describedby');
          assert.equal(group.attributes.tabindex, '0', '带 tip 组可聚焦');
        } else {
          assert.equal(group.attributes.tabindex, undefined, '无 tip 组不设 tabindex');
          assert.equal(group.attributes['aria-describedby'], undefined, '无 tip 组无 describedby');
        }
      });
    };

    await moduleApi.refresh(state('annotations'));
    const first = collectIdSnapshot(root);
    assertAnnotationSelectSemantics();
    const firstTipIds = first.tooltips.map(node => node.id).filter(Boolean);
    const firstHelpIds = first.helps.map(node => node.id).filter(Boolean);
    assert.equal(new Set(firstTipIds).size, firstTipIds.length, 'tooltip id 批内唯一');
    assert.equal(new Set(firstHelpIds).size, firstHelpIds.length, 'help id 批内唯一');
    assertTipContracts(root);
    // HelpText 必须被控件 aria-describedby 引用
    first.helps.forEach((help) => {
      const control = find(root, node => node.attributes
        && node.attributes['aria-describedby'] === help.id);
      assert.ok(control, 'help id 存在控制器引用: ' + help.id);
    });

    await moduleApi.refresh(state('annotations'));
    const second = collectIdSnapshot(root);
    assertAnnotationSelectSemantics();
    const secondTipIds = second.tooltips.map(node => node.id).filter(Boolean);
    const secondHelpIds = second.helps.map(node => node.id).filter(Boolean);
    assert.equal(new Set(secondTipIds).size, secondTipIds.length, '第二批 tooltip id 唯一');
    assert.equal(new Set(secondHelpIds).size, secondHelpIds.length, '第二批 help id 唯一');
    assert.equal(secondTipIds.some(id => firstTipIds.includes(id)), false, 'tooltip id 跨刷新无交集');
    assert.equal(secondHelpIds.some(id => firstHelpIds.includes(id)), false, 'help id 跨刷新无交集');

    // results 视图七个筛选项（plan-261213 T7 新增会话筛选；20261220 会话
    // 筛选升级为单控件搜索下拉 combobox，仍是一个 filterItem）：无标题
    //（aria-label 承载）、不带 HelpText，且无 tablist
    await moduleApi.refresh(state('results'));
    const resultsItems = findAll(root, node => hasClass(node, 'evaluations-filter__item'));
    assert.equal(resultsItems.length, 7, '线上七个筛选项结构化为 filterItem');
    const resultsHelps = findAll(root, node => hasClass(node, 'evaluations-filter__help'));
    assert.equal(resultsHelps.length, 0, 'results 筛选项不带 HelpText 备注');
    assert.equal(findAll(root, node => hasClass(node, 'evaluations-filter__label')).length, 0,
      'results 筛选项不渲染上方标题');
    assert.ok(!find(root, node => node.attributes && node.attributes.role === 'tablist'),
      '禁止 tablist 角色');

    // 20261220 筛选顺序规范：三视图共有筛选项（开始时间/结束时间/会话）
    // 固定靠左，视图特化项靠右，跨视图保持一致认知
    const filterOrderOf = () => findAll(root, node => hasClass(node, 'evaluations-filter__item'))
      .map(item => (find(item, node => node.name) || {}).name);
    await moduleApi.refresh(state('results'));
    await flush();
    assert.deepEqual(filterOrderOf(),
      ['results_created_from', 'results_created_to', 'results_session_id',
        'results_target_kind', 'results_status', 'results_provenance',
        'results_definition_id'],
      '评分明细：共有项（日期/会话）靠左，状态/来源依次排目标右侧，DefinitionKey 收尾');
    await moduleApi.refresh(state('run-scores'));
    await flush();
    assert.deepEqual(filterOrderOf(),
      ['results_created_from', 'results_created_to', 'results_session_id',
        'results_score_filter', 'results_status', 'results_provenance',
        'results_definition_id'],
      '运行评分：共有项靠左，评分筛选紧随会话右侧，状态/来源依次排其右，DefinitionKey 收尾');
    await moduleApi.refresh(state('session-scores'));
    await flush();
    assert.deepEqual(filterOrderOf(),
      ['results_created_from', 'results_created_to', 'results_session_id',
        'results_score_filter', 'results_traffic'],
      '会话评分：共有项靠左，评分筛选靠右');

    // review 视图保留 focusableChoiceGroup：role=group + aria-pressed 按钮组
    await moduleApi.refresh(state('review'));
    const reviewGroups = collectIdSnapshot(root).groups;
    assertPressedGroupSemantics(reviewGroups);
    assert.ok(find(root, node => node.tag === 'button'
      && node.attributes['aria-pressed'] !== undefined), 'review 保留 aria-pressed 选择按钮');
  }

  // G9) 焦点行为：annotations 筛选改为原生 select 后不做焦点恢复，用户
  // change 触发重渲染不抢焦，程序 refresh/初次加载也不自动聚焦，两个下拉
  // 互不串焦。review 仍为 focusableChoiceGroup 按钮组，焦点合同保持不变。
  {
    const findGroup = label => find(root, node => node.attributes
      && node.attributes.role === 'group' && node.attributes['aria-label'] === label);
    const groupButton = (group, value) => group.children
      .find(node => node.tag === 'button' && node.getAttribute('data-value') === value);
    const annotationSelect = name => find(root, node => node.name === name
      && node.handlers.change);

    // 初次/程序加载不聚焦：新树内无聚焦节点，残留焦点只可能在已分离旧节点
    await moduleApi.refresh(state('annotations'));
    assert.ok(!find(root, node => node.focused === true), '程序 refresh 新视图无聚焦节点');
    if (getActiveElement()) {
      // 向下遍历判定真实挂载（harness 的向上 parent 链在 textContent 清空后仍保留）
      assert.ok(!find(root, node => node === getActiveElement()),
        '程序 refresh 不把焦点移入新树');
    }

    // 前置：更早的迟到响应用例可能把原因留在 disputed，先经 UI 复位到
    // low_score，保证后续 disputed 选择是真实切换
    const resetReason = annotationSelect('annotation_reason');
    if (resetReason.getAttribute('data-value') !== 'low_score') {
      resetReason.value = 'low_score';
      await resetReason.handlers.change();
      await flush();
    }

    // 标注原因下拉切换：重渲染生成新 combobox 输入节点、保留用户选择，但不抢焦
    const oldReasonSelect = annotationSelect('annotation_reason');
    oldReasonSelect.value = 'disputed';
    await oldReasonSelect.handlers.change();
    await flush();
    const newReasonSelect = annotationSelect('annotation_reason');
    assert.ok(newReasonSelect !== oldReasonSelect, '重渲染生成新筛选输入节点');
    assert.equal(newReasonSelect.getAttribute('data-value'), 'disputed', '重渲染保留原因选择');
    assert.ok(!newReasonSelect.focused, '原因下拉重渲染不抢焦点');
    const stateSelect = annotationSelect('annotation_state');
    assert.ok(!stateSelect.focused, '状态下拉不串焦');

    // 标注状态下拉独立切换，同样不抢焦且保留选择
    const oldStateSelect = annotationSelect('annotation_state');
    oldStateSelect.value = 'pending';
    await oldStateSelect.handlers.change();
    await flush();
    const newStateSelect = annotationSelect('annotation_state');
    assert.ok(newStateSelect !== oldStateSelect, '重渲染生成新状态筛选输入节点');
    assert.equal(newStateSelect.getAttribute('data-value'), 'pending', '重渲染保留状态选择');
    assert.ok(!newStateSelect.focused, '状态下拉重渲染不抢焦点');

    // review 原因组保持按钮焦点恢复；程序 refresh 后新树无聚焦
    await moduleApi.refresh(state('review'));
    assert.ok(!find(root, node => node.focused === true), '程序 refresh 不保留焦点');
    const reviewOld = groupButton(findGroup('待复核原因'), 'anomalous');
    await reviewOld.handlers.click();
    await flush();
    const reviewNew = groupButton(findGroup('待复核原因'), 'anomalous');
    assert.equal(reviewNew.focused, true, 'review 同组同值新按钮获得焦点');
    assert.equal(getActiveElement(), reviewNew);
  }

  // -------------------------------------------------------------------------
  // Part H：统一分页合同（plan-261115 T1 S5/S9）
  // H1/H2 cursor 视图（evaluators/annotations）：栈式前进回退、limit=20、
  // 筛选/重入重置、cursor_invalid 重新查询、非游标 422 不误清栈；
  // H3 翻页/筛选重叠的迟到响应；H4-H7 slice 视图矩阵/聚合/窗口/夹紧；
  // H8 实验视图内执行控制器（evaluation-executions.js）接入。
  // -------------------------------------------------------------------------
  {
    const pagerOf = scope => find(scope || root, node => node.className === 'evaluations-pager');
    const pagerBtn = (label, scope) =>
      find(pagerOf(scope), node => node.tag === 'button' && node.textContent === label);
    // 人工标注筛选为原生 select 下拉：经 name 定位后设值并触发 change
    const annFilter = (name, value) => {
      const input = find(root, node => node.name === name && node.handlers.change);
      input.value = value;
      return input.handlers.change();
    };
    const countCalls = name => calls.filter(call => call[0] === name).length;
    const dataBodyOf = className => find(root, node => node.className === className);
    const viewScope = {
      datasets: 'evaluations-data-body',
      experiments: 'evaluations-data-body',
      capabilities: 'evaluations-data-body',
      review: 'evaluations-review__list',
    };
    const rowsIn = scope => {
      const tableNode = find(scope, node => node.tag === 'table');
      return tableNode
        ? findAll(tableNode, node => node.tag === 'tr' && node.parentElement.tag === 'tbody')
        : [];
    };
    const realApis = {
      listEvaluators: api.listEvaluators,
      listAnnotations: api.listAnnotations,
      listDatasets: api.listDatasets,
      listExperiments: api.listExperiments,
      getCapabilities: api.getCapabilities,
      listReviewQueue: api.listReviewQueue,
    };
    const evalItem = id => ({ definition_id: id, version: 'v1', metric_name: id,
      target_kind: 'agent_run', method: 'deterministic',
      usage: { online_enabled: false, revision: 1 } });
    const annItem = id => Object.assign({}, baseQueueItem, { source_result_id: id });
    try {
      // H1) evaluators cursor 栈：首页 limit=20 无游标，前进带游标，回退清游标
      // 注意：每次重渲染都重建筛选节点，控件必须在点击时重新查找，不能缓存
      const evalMethodFilter = () =>
        find(root, node => node.name === 'evaluator_method_filter' && node.handlers.change);
      const evalKindFilter = () =>
        find(root, node => node.name === 'evaluator_target_kind_filter' && node.handlers.change);
      await moduleApi.refresh(state('evaluators'));
      evalMethodFilter().value = '';
      await evalMethodFilter().handlers.change();
      evalKindFilter().value = '';
      await evalKindFilter().handlers.change();
      listParamsHistory.length = 0;
      listResult = { items: [evalItem('eval-page1')], next_cursor: 'eval-c2', total_pages: 7 };
      await moduleApi.refresh(state('evaluators'));
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))), { limit: 20 },
        'evaluators 首页只发 limit=20');
      assert.match(pagerOf().textContent, /第 1\/7 页/, '评估器使用后端总页数');
      assert.equal(pagerBtn('上一页').disabled, true);
      assert.equal(pagerBtn('下一页').disabled, false);
      api.listEvaluators = async params => {
        listParamsHistory.push(params);
        if (params.cursor === 'eval-c2') {
          return { items: [evalItem('eval-page2')], next_cursor: null };
        }
        return listResult;
      };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))),
        { limit: 20, cursor: 'eval-c2' }, '下一页携带栈顶游标');
      assert.match(root.textContent, /eval-page2/);
      assert.match(pagerOf().textContent, /第 2 页/);
      assert.equal(pagerBtn('上一页').disabled, false);
      assert.equal(pagerBtn('下一页').disabled, true, '无 next_cursor 末页禁用占位');
      listResult = { items: [evalItem('eval-page1')], next_cursor: 'eval-c2' };
      await pagerBtn('上一页').handlers.click();
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))), { limit: 20 },
        '上一页从游标栈回退到无游标首页');
      // 筛选变更重置回第 1 页
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.equal(listParamsHistory.at(-1).cursor, 'eval-c2');
      evalMethodFilter().value = 'deterministic';
      await evalMethodFilter().handlers.change();
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))),
        { limit: 20, method: 'deterministic' }, '筛选变更清空游标栈');
      assert.match(pagerOf().textContent, /第 1 页/);
      // 视图重入重置
      await pagerBtn('下一页').handlers.click();
      await flush();
      await moduleApi.refresh(state('evaluators'));
      assert.equal(listParamsHistory.at(-1).cursor, undefined, '重入视图回第 1 页');
      // cursor_invalid：携带游标失败出现「重新查询」，点击清栈重发首页
      listResult = { items: [evalItem('eval-page1')], next_cursor: 'eval-bad' };
      evalMethodFilter().value = '';
      await evalMethodFilter().handlers.change();
      await flush();
      api.listEvaluators = async params => {
        listParamsHistory.push(params);
        if (params.cursor) throw new Error('cursor_invalid');
        return listResult;
      };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.match(root.textContent, /游标已失效/);
      assert.ok(findButton('重新查询', root), '游标失效提供显式重新查询入口');
      await findButton('重新查询', root).handlers.click();
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))), { limit: 20 },
        '重新查询清空游标栈回首页');
      // plan-261125 T7：旧格式游标（服务端游标格式版本 v=1 起返回 422
      // protocol_invalid）——携带游标时自动恢复一次：清空游标栈、保留筛选，
      // 立即重取首页，不渲染「重新查询」按钮
      evalMethodFilter().value = 'deterministic';
      await evalMethodFilter().handlers.change();
      await flush();
      listParamsHistory.length = 0;
      api.listEvaluators = async params => {
        listParamsHistory.push(params);
        if (params.cursor) throw new Error('protocol_invalid');
        return listResult;
      };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(listParamsHistory.at(-1))),
        { limit: 20, method: 'deterministic' }, 'protocol_invalid 自动清栈并带原筛选重取首页');
      assert.equal(findButton('重新查询', root), undefined, '自动恢复不渲染重新查询按钮');
      assert.match(root.textContent, /eval-page1/, '恢复后渲染首页内容');
      // 恢复仅执行一次：带游标失败触发一次重取；重取（无游标）仍失败时走
      // 通用同页重试，不形成清栈循环
      api.listEvaluators = async () => { throw new Error('protocol_invalid'); };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.match(root.textContent, /评估器列表加载失败/, '恢复仅一次：重取失败走通用重试');
      assert.ok(findButton('重试', root), '无游标 protocol_invalid 保留同页重试');
      // 非游标 422（protocol_invalid 也用于参数校验）：不得走重新查询清栈分支
      api.listEvaluators = async () => { throw new Error('protocol_invalid'); };
      await moduleApi.refresh(state('evaluators'));
      assert.equal(findButton('重新查询', root), undefined, '非游标错误不渲染重新查询');
      assert.ok(findButton('重试', root), '普通错误走同页重试');
      assert.match(root.textContent, /评估器列表加载失败/);
      api.listEvaluators = realApis.listEvaluators;

      // H2) annotations cursor 栈：同构合同，参数经 annParams() 断言
      await moduleApi.refresh(state('annotations'));
      await annFilter('annotation_state', 'all');
      await flush();
      await annFilter('annotation_reason', 'low_score');
      await flush();
      annParamsHistory.length = 0;
      annQueue = { items: [annItem('ann-page1')], next_cursor: 'ann-c2', total_pages: 8 };
      await moduleApi.refresh(state('annotations'));
      assert.deepEqual(annParams(), { state: 'all', reason: 'low_score', threshold: '0.5', limit: 20 });
      assert.match(pagerOf().textContent, /第 1\/8 页/, '人工标注使用后端总页数');
      assert.equal(pagerBtn('上一页').disabled, true);
      api.listAnnotations = async params => {
        annParamsHistory.push(params);
        if (params.cursor === 'ann-c2') {
          return { items: [annItem('ann-page2')], next_cursor: null };
        }
        return annQueue;
      };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.equal(annParams().cursor, 'ann-c2');
      assert.equal(annParams().limit, 20);
      assert.match(root.textContent, /ann-page2/);
      assert.equal(pagerBtn('下一页').disabled, true);
      annQueue = { items: [annItem('ann-page1')], next_cursor: 'ann-c2' };
      await pagerBtn('上一页').handlers.click();
      await flush();
      assert.equal(annParams().cursor, undefined, '回退清游标');
      // 原因筛选变更重置
      await pagerBtn('下一页').handlers.click();
      await flush();
      await annFilter('annotation_reason', 'disputed');
      await flush();
      assert.equal(annParams().cursor, undefined, '原因变更重置游标栈');
      assert.equal(annParams().reason, 'disputed');
      assert.match(pagerOf().textContent, /第 1 页/);
      // 状态筛选变更同样重置游标栈；低分阈值固定 0.5，页面无阈值控件
      await annFilter('annotation_reason', 'low_score');
      await flush();
      await annFilter('annotation_state', 'pending');
      await flush();
      assert.equal(annParams().cursor, undefined, '状态变更重置游标栈');
      assert.equal(annParams().state, 'pending');
      assert.equal(annParams().threshold, '0.5', '阈值固定 0.5 随查询参数发送');
      await annFilter('annotation_state', 'all');
      await flush();
      // cursor_invalid 重新查询
      annQueue = { items: [annItem('ann-page1')], next_cursor: 'ann-bad' };
      api.listAnnotations = async params => {
        annParamsHistory.push(params);
        if (params.cursor) throw new Error('cursor_invalid');
        return annQueue;
      };
      await pagerBtn('下一页').handlers.click();
      await flush();
      assert.ok(findButton('重新查询', root));
      await findButton('重新查询', root).handlers.click();
      await flush();
      assert.equal(annParams().cursor, undefined, '重新查询回无游标首页');
      // 非游标参数错误不走清栈分支
      api.listAnnotations = async () => { throw new Error('protocol_invalid'); };
      await moduleApi.refresh(state('annotations'));
      assert.equal(findButton('重新查询', root), undefined);
      assert.ok(findButton('重试', root));
      assert.match(root.textContent, /标注队列加载失败/);
      api.listAnnotations = realApis.listAnnotations;
      annQueue = { items: [], next_cursor: null };

      // H3) 翻页/筛选重叠：加载期无陈旧 pager；旧响应晚结算不得覆盖新页
      const pagingRace = async ({ view, slot, trigger, idField }) => {
        const resolvers = [];
        api[slot] = () => new Promise((resolve, reject) => resolvers.push({ resolve, reject }));
        const first = moduleApi.refresh(state(view));
        await flush();
        assert.ok(find(root, node => typeof node.className === 'string'
          && node.className.includes('loading-state')), view + ' 加载态展示 loading-state');
        assert.equal(pagerOf(), undefined, view + ' 加载态不渲染陈旧 pager，无按钮可误点');
        await trigger();
        await flush();
        assert.equal(resolvers.length, 2, view + ' 筛选触发第二次取数');
        resolvers[1].resolve({ items: [{ [idField]: 'race-fresh-' + view }], next_cursor: null });
        await flush();
        resolvers[0].resolve({ items: [{ [idField]: 'race-stale-' + view }], next_cursor: 'late-cursor' });
        await first;
        await flush();
        assert.match(root.textContent, new RegExp('race-fresh-' + view));
        assert.doesNotMatch(root.textContent, new RegExp('race-stale-' + view),
          view + ' 迟到成功响应不得覆盖新页 DOM');
        assert.match(pagerOf().textContent, /第 1 页/, view + ' 迟到响应不得改变 pager 状态');
        api[slot] = realApis[slot];
      };
      await pagingRace({
        view: 'evaluators', slot: 'listEvaluators', idField: 'definition_id',
        trigger: async () => {
          const select = evalMethodFilter();
          select.value = 'llm_judge';
          await select.handlers.change();
        },
      });
      await pagingRace({
        view: 'annotations', slot: 'listAnnotations', idField: 'source_result_id',
        trigger: async () => annFilter('annotation_reason', 'disputed'),
      });

      // H4) slice 四视图行为矩阵：0/1/20/21/40/41 → 总页数 1/1/1/2/2/3
      const matrix = [
        { view: 'datasets', slot: 'listDatasets',
          make: n => Array.from({ length: n }, (_, i) => ({
            dataset_id: 'ds-m' + i, dataset_version: 'v1', target_kind: 'agent_run',
            case_count: 1, status: 'valid',
          })),
          wrap: items => ({ items }) },
        { view: 'experiments', slot: 'listExperiments',
          make: n => Array.from({ length: n }, (_, i) => ({
            experiment_id: 'exp-m' + i, dataset_id: 'd', dataset_version: 'v1',
            mode: 'replay', status: 'running', created_at: '',
          })),
          wrap: items => ({ items, next_cursor: null }) },
        { view: 'capabilities', slot: 'getCapabilities',
          make: n => Array.from({ length: n }, (_, i) => ({
            metric_name: 'metric-m' + i, method: 'deterministic', target_kind: 'agent_run',
            output_type: 'number', executable: true, judge_required: false, online_forbidden: false,
          })),
          wrap: entries => ({ judge_configured: true, entries }) },
        { view: 'review', slot: 'listReviewQueue',
          make: n => Array.from({ length: n }, (_, i) => ({
            result_id: 'rv-m' + i, metric_name: 'm', provenance: 'automatic',
            query: 'q', typed_value: 1, created_at: '',
          })),
          wrap: items => ({ items, next_cursor: null }) },
      ];
      const sizes = [[0, 1], [1, 1], [20, 1], [21, 2], [40, 2], [41, 3]];
      for (const spec of matrix) {
        const scope = () => dataBodyOf(viewScope[spec.view]);
        for (const [size, pages] of sizes) {
          api[spec.slot] = async () => spec.wrap(spec.make(size));
          await moduleApi.refresh(state(spec.view));
          await flush();
          const pager = pagerOf(scope());
          assert.ok(pager, spec.view + ' 空/非空均常驻 pager（size=' + size + '）');
          assert.match(pager.textContent, new RegExp('第 1/' + pages + ' 页'),
            spec.view + ' size=' + size + ' 总页数 ' + pages);
          assert.equal(pagerBtn('上一页', scope()).disabled, true);
          assert.equal(pagerBtn('下一页', scope()).disabled, pages === 1);
          assert.equal(rowsIn(scope()).length, Math.min(size, 20),
            spec.view + ' 首屏切片行数 size=' + size);
          if (size === 0) {
            assert.ok(find(scope(), node => typeof node.className === 'string'
              && node.className.includes('empty-state')), spec.view + ' 空态与 pager 共存');
          }
          // 翻页只做内存切片：全程不新增 API 调用
          const callsAfterRender = countCalls(spec.slot);
          for (let page = 2; page <= pages; page += 1) {
            await pagerBtn('下一页', scope()).handlers.click();
            assert.match(pagerOf(scope()).textContent, new RegExp('第 ' + page + '/' + pages + ' 页'));
            assert.equal(rowsIn(scope()).length, (page === pages) ? (size - 20 * (pages - 1)) : 20);
          }
          assert.equal(countCalls(spec.slot), callsAfterRender,
            spec.view + ' 翻页不重新取数（size=' + size + '）');
          if (pages > 1) {
            assert.equal(pagerBtn('下一页', scope()).disabled, true, '末页下一页禁用');
            for (let page = pages - 1; page >= 1; page -= 1) {
              await pagerBtn('上一页', scope()).handlers.click();
              assert.match(pagerOf(scope()).textContent,
                new RegExp('第 ' + page + '/' + pages + ' 页'));
            }
            assert.equal(pagerBtn('上一页', scope()).disabled, true, '回到首页后上一页禁用');
          }
        }
      }
      // 还原矩阵视图 mock
      api.listDatasets = realApis.listDatasets;
      api.listExperiments = realApis.listExperiments;
      api.getCapabilities = realApis.getCapabilities;
      api.listReviewQueue = realApis.listReviewQueue;

      // H5) datasets 聚合后分页：21 个不同 dataset_id、各两版本且顺序交错，
      //     42 原始行聚合为 21 行 → 20+1，同一数据集不跨页，翻页零新请求
      const aggRows = [];
      const aggId = i => 'agg-' + String(i).padStart(2, '0');
      for (let i = 0; i < 21; i += 1) {
        aggRows.push({ dataset_id: aggId(i), dataset_version: 'v1', target_kind: 'agent_run',
          case_count: 1, status: 'valid' });
      }
      for (let i = 20; i >= 0; i -= 1) {
        aggRows.push({ dataset_id: aggId(i), dataset_version: 'v2', target_kind: 'agent_run',
          case_count: 2, status: 'valid' });
      }
      api.listDatasets = async () => ({ items: aggRows });
      await moduleApi.refresh(state('datasets'));
      await flush();
      const dsScope = () => dataBodyOf('evaluations-data-body');
      const rowIds = scopeNode => rowsIn(scopeNode).map(row => findAll(row, node => node.tag === 'td')[0].textContent);
      let pageIds = rowIds(dsScope());
      assert.equal(pageIds.length, 20, '聚合后首屏 20 个数据集行');
      assert.equal(new Set(pageIds).size, 20, '首屏无重复 dataset_id');
      assert.match(pagerOf(dsScope()).textContent, /第 1\/2 页/);
      const dsCallsAfterRender = countCalls('listDatasets');
      await pagerBtn('下一页', dsScope()).handlers.click();
      const secondIds = rowIds(dsScope());
      assert.equal(secondIds.length, 1, '第二页仅 1 个聚合行');
      assert.equal(new Set(secondIds).size, 1);
      assert.ok(!pageIds.includes(secondIds[0]), '同一 dataset_id 不跨页重复');
      assert.equal(countCalls('listDatasets'), dsCallsAfterRender, '聚合视图翻页不重新取数');
      api.listDatasets = realApis.listDatasets;

      // H6) review 窗口合同：请求 limit=50（REVIEW_WINDOW_LIMIT），窗口说明
      //     文案常驻，50 条窗口内切 20/20/10 三页，翻页不增请求
      reviewQueuePage = {
        items: Array.from({ length: 50 }, (_, i) => ({
          result_id: 'win-' + i, metric_name: 'm', provenance: 'automatic',
          query: 'q', typed_value: 1, created_at: '',
        })),
        next_cursor: null,
      };
      reviewParamsHistory.length = 0;
      await moduleApi.refresh(state('review'));
      await flush();
      assert.equal(reviewParamsHistory.at(-1).limit, 50, '待复核窗口请求保持 50');
      assert.match(root.textContent, /仅对本次返回窗口分页，最多 50 条/);
      const reviewScope = () => dataBodyOf('evaluations-review__list');
      assert.match(pagerOf(reviewScope()).textContent, /第 1\/3 页/);
      const reviewCallsAfterRender = countCalls('listReviewQueue');
      await pagerBtn('下一页', reviewScope()).handlers.click();
      assert.equal(rowsIn(reviewScope()).length, 20);
      await pagerBtn('下一页', reviewScope()).handlers.click();
      assert.equal(rowsIn(reviewScope()).length, 10, '窗口末页 10 条');
      assert.equal(countCalls('listReviewQueue'), reviewCallsAfterRender, '窗口内翻页不增请求');
      reviewQueuePage = { items: [], next_cursor: null };

      // H7) 数据缩减与生命周期：停在第 2 页时刷新返回更少 items，重入夹紧
      //     回第 1 页，不越界、不报错（四视图刷新均重置 pageIndex=0）
      api.listDatasets = async () => ({
        items: Array.from({ length: 21 }, (_, i) => ({
          dataset_id: 'shrink-' + i, dataset_version: 'v1', target_kind: 'agent_run',
          case_count: 1, status: 'valid',
        })),
      });
      await moduleApi.refresh(state('datasets'));
      await flush();
      await pagerBtn('下一页', dsScope()).handlers.click();
      assert.match(pagerOf(dsScope()).textContent, /第 2\/2 页/);
      api.listDatasets = async () => ({
        items: Array.from({ length: 5 }, (_, i) => ({
          dataset_id: 'shrink-small-' + i, dataset_version: 'v1', target_kind: 'agent_run',
          case_count: 1, status: 'valid',
        })),
      });
      await moduleApi.refresh(state('datasets'));
      await flush();
      assert.match(pagerOf(dsScope()).textContent, /第 1\/1 页/, '刷新后页码夹紧回第 1 页');
      assert.equal(rowsIn(dsScope()).length, 5);
      assert.equal(pagerBtn('下一页', dsScope()).disabled, true);
      assert.equal(find(root, node => typeof node.className === 'string'
        && node.className.includes('error-state')), undefined, '缩减刷新不产生错误态');
      api.listDatasets = realApis.listDatasets;

      // H8) 实验子域拆分为双顶导入口（plan-261115 T2 S5）：
      //     executions 视图承载执行任务（执行表 cursor pager；发起实验入口
      //     仅保留数据集页），experiments 视图只保留实验结果表，不再内嵌
      //     执行区块与发起入口。
      execParamsHistory.length = 0;
      calls.length = 0;
      execListPage = {
        items: [{ execution_id: 'exec-wb-1', name: 'wb exec', dataset_id: 'd1',
          dataset_version: 'v1', phase: 'running', created_at: '' }],
        next_cursor: 'exec-c2',
      };
      await moduleApi.refresh(state('executions'));
      await flush();
      assert.deepEqual(JSON.parse(JSON.stringify(execParamsHistory.at(-1))), { limit: 20 },
        '执行任务视图首请 limit=20 无游标');
      assert.ok(calls.some(c => c[0] === 'listExecutions'), '执行任务视图调用 listExecutions');
      assert.ok(!calls.some(c => c[0] === 'listExperiments'),
        '执行任务视图不得请求实验结果列表');
      const headerActions = find(root, node => node.className === 'panel-actions');
      assert.ok(headerActions, '面板提供 Sector Header 操作区');
      assert.equal(find(headerActions, node => node.tag === 'button'
        && node.textContent === '发起实验'), undefined,
        '执行任务视图 Header 不再提供发起实验入口（仅保留数据集页）');
      const execBlock = find(root, node => node.className === 'evaluations-block-title'
        && node.textContent === '实验执行');
      assert.equal(execBlock, undefined, '执行任务视图不再渲染实验执行区块标题行');
      const execPager = () => find(root, node => node.className === 'evaluations-pager');
      assert.ok(execPager(), '执行区块使用共享 evaluations-pager');
      assert.match(execPager().textContent, /第 1 页/);
      assert.ok(!find(root, node => node.tag === 'th' && node.textContent === '实验ID'),
        '执行任务视图不渲染实验结果表列头');
      const execPagers = findAll(root, node => node.className === 'evaluations-pager');
      assert.equal(execPagers.length, 1, '执行任务视图只有执行 cursor pager');
      execListPage = {
        items: [{ execution_id: 'exec-wb-2', name: 'wb exec 2', dataset_id: 'd1',
          dataset_version: 'v1', phase: 'completed', created_at: '' }],
        next_cursor: null,
      };
      await find(execPager(), node => node.tag === 'button' && node.textContent === '下一页').handlers.click();
      await flush();
      assert.equal(execParamsHistory.at(-1).cursor, 'exec-c2', '执行区下一页携带游标');
      assert.match(root.textContent, /wb exec 2/, '执行区渲染第二页执行名称');
      // experiments 视图瘦身：只有实验结果 slice 表，无发起入口与执行区块
      calls.length = 0;
      execParamsHistory.length = 0;
      await moduleApi.refresh(state('experiments'));
      await flush();
      assert.ok(calls.some(c => c[0] === 'listExperiments'), '实验结果视图调用 listExperiments');
      assert.ok(!calls.some(c => c[0] === 'listExecutions'),
        '实验结果视图不得再内嵌执行列表请求');
      assert.equal(execParamsHistory.length, 0, '实验结果视图不触发 listExecutions');
      assert.ok(!find(root, node => node.tag === 'button' && node.textContent === '发起实验'),
        '实验结果视图不提供发起实验按钮');
      assert.ok(!find(root, node => node.className === 'evaluations-block'),
        '实验结果视图移除执行区块');
      assert.ok(find(root, node => node.tag === 'th' && node.textContent === '实验ID'),
        '实验结果视图保留实验结果表');
      const expPagers = findAll(root, node => node.className === 'evaluations-pager');
      assert.equal(expPagers.length, 1, '实验结果视图只剩实验 slice pager');
      execListPage = { items: [], next_cursor: null };
    } finally {
      api.listEvaluators = realApis.listEvaluators;
      api.listAnnotations = realApis.listAnnotations;
      api.listDatasets = realApis.listDatasets;
      api.listExperiments = realApis.listExperiments;
      api.getCapabilities = realApis.getCapabilities;
      api.listReviewQueue = realApis.listReviewQueue;
      listResult = { items: [], next_cursor: null };
      annQueue = { items: [], next_cursor: null, snapshot_at: '' };
      reviewQueuePage = { items: [], next_cursor: null };
      execListPage = { items: [], next_cursor: null };
    }
  }

  // -------------------------------------------------------------------------
  // Part I：模型页 Provider 列表形态（plan-261116 T6 + PRD 159 行精调）。
  // I1 总闸关闭不调管理 API；I2 Provider 列表 Sector + 供给精简 Sector
  //    （表格列含"默认"是/否/无"模型列表"区/供给字段/is_active 禁删）；
  // I3 编辑 modal 勾选设默认 CAS 载荷 + 成功重载列表与投影；I3b 下一次
  //    expected_version 取服务端返回版本；I3c 取消默认空串 + 回落提示；
  // I4 pending 防重复提交；I5 默认 CAS 409 不自动重放（Provider 已保存，
  //    modal 关闭）；I6 listProviders/getJudgeModel 失败 skeleton + 重试恢复；
  // I7 modal CRUD（共用提示/独立 DOM id/名称置于控件上方/默认勾选
  //    anthropic 禁用/API Key 三态/失败保留草稿/确认删除/is_active 禁删/
  //    默认非 active 可删/关闭清空密钥）；I8 datalist 候选与预填
  //    （effective_model 优先/来源冻结值优先/触碰不回填/方法切换保留草稿/
  //    无供给留空且提交省略）；I9 显式输入校验不变；I10 切页/关 modal 迟到
  //    响应隔离；I12 Provider 列表共享翻页（slice 模式/翻页/刷新回第 1 页）；
  //    I11 全程 activateProvider 零调用。
  // -------------------------------------------------------------------------
  {
    const providerCallsOf = kind => providerCalls.filter(c => c[0] === kind).length;
    const saveCallCount = () => calls.filter(c => c[0] === 'patchConfig').length;
    const jmCallCount = () => calls.filter(c => c[0] === 'getJudgeModel').length;
    const retryBtn = () => find(root, node => node.tag === 'button'
      && node.textContent === '重试' && node.handlers.click);
    const judgeModelInputOf = form => find(form, node => node.name === 'judge_model');
    const datalistOf = form => find(form, node => node.tag === 'datalist');

    // I1) 总闸关闭（子域未启用）：走既有 status 探测展示未启用，不调管理
    //     API，不出现 Provider 列表
    api.status = async () => { calls.push(['status']); return { enabled: false }; };
    calls.length = 0;
    await moduleApi.refresh(state('judge-model'));
    assert.deepEqual(JSON.parse(JSON.stringify(calls)), [['status']],
      '子域未启用不得调用管理 API');
    assert.match(root.textContent, /评估功能未启用/);
    assert.doesNotMatch(root.textContent, /Provider 列表/, '未启用不得出现 Provider 列表');
    api.status = async () => { calls.push(['status']); return { enabled: true }; };

    // I2) Provider 列表 Sector（表格列/默认列/操作列）+ 供给精简 Sector
    calls.length = 0;
    providerCalls.length = 0;
    await moduleApi.refresh(state('judge-model'));
    assert.ok(calls.some(c => c[0] === 'getJudgeModel'), '模型页加载 getJudgeModel');
    assert.ok(providerCalls.some(c => c[0] === 'listProviders'), '模型页加载 listProviders');
    assert.match(root.textContent, /Provider 列表/, 'Sector 1 为 Provider 列表');
    for (const label of ['名称', '类型', 'Base URL', 'Model', 'Key', 'Vision', '默认', '操作']) {
      assert.ok(root.textContent.includes(label), 'Provider 表格缺少列: ' + label);
    }
    // "默认"列取值 是/否，仅当前默认行（prov-1）为"是"；不用 badge 重复展示
    const jmProviderTable = find(root, node => node.tag === 'table'
      && node.children[0] && node.children[0].children[0]
      && node.children[0].children[0].children.some(
        th => th.textContent === '默认'));
    assert.ok(jmProviderTable, '存在含"默认"列的 Provider 表格');
    const defaultColumnOf = tableNode => tableNode.children[1].children
      .map(tr => tr.children[6] && tr.children[6].textContent);
    const defaultColumn = defaultColumnOf(jmProviderTable);
    assert.ok(defaultColumn.includes('是') && defaultColumn.includes('否'),
      '默认列取值为 是/否');
    assert.equal(defaultColumn.filter(v => v === '是').length, 1, '仅默认行取值是');
    assert.equal(findAll(root, node => node.className === 'badge badge--success'
      && node.textContent === '评估默认').length, 0, '默认行不再用 badge 展示');
    assert.match(root.textContent, /api\.example\.com/, 'Base URL 展示');
    assert.doesNotMatch(root.textContent, /模型列表（当前Provider）/, '不渲染模型列表区');
    // 供给精简区：judge_ready/supply_source/effective_model/env 基线/host
    assert.match(root.textContent, /已就绪/, 'judge_ready 状态文案');
    assert.match(root.textContent, /gpt-provider-model/, 'effective_model 展示');
    assert.match(root.textContent, /env-model-x/, 'env_baseline_model 展示');
    assert.match(root.textContent, /B 类 env-only，Dashboard 不可改/);
    assert.doesNotMatch(root.textContent, /未设置默认 Provider，回落 env 基线/,
      '已设默认时不显示回落提示');
    // 操作列只保留编辑/删除；"设为评估默认"入口移入编辑 modal
    assert.equal(findButton('设为评估默认'), undefined,
      '行内不提供设为评估默认按钮');
    assert.equal(findButton('取消默认'), undefined, '行内不提供取消默认按钮');
    assert.equal(findAll(root, node => node.className === 'muted'
      && node.textContent === 'Agent 启用中').length, 0,
      'is_active 行不展示冗余启用提示');
    assert.equal(findAll(root, node => node.tag === 'button'
      && node.textContent === '启用').length, 0, '不提供 Agent 启用操作');

    // 编辑 modal 打开辅助：行序同 providers 数组（0=prov-1, 1=anthropic, 2=prov-3）
    const defaultCheckboxOf = form => find(form,
      node => node.id === 'eval-provider-default');
    const openEditModal = async rowIndex => {
      const editBtns = findAll(root, node => node.tag === 'button'
        && node.textContent === '编辑' && node.handlers.click);
      await editBtns[rowIndex].handlers.click();
      return find(body, node => node.tag === 'form');
    };

    // I3) 编辑 modal 勾选"设为评估默认"：Provider 保存成功后按需 PATCH
    //     config CAS；成功后重拉列表与供给投影，默认列跟随新默认行
    calls.length = 0;
    providerCalls.length = 0;
    let provForm3 = await openEditModal(2); // prov-3（非默认 openai 行）
    assert.ok(defaultCheckboxOf(provForm3), '编辑 modal 提供设为评估默认勾选项');
    assert.equal(defaultCheckboxOf(provForm3).checked, false, '非默认行勾选态为否');
    assert.equal(defaultCheckboxOf(provForm3).disabled, false, 'openai 行勾选可用');
    defaultCheckboxOf(provForm3).checked = true;
    const alertsBeforeSet = alerts.length;
    await provForm3.handlers.submit({ preventDefault() {} });
    assert.equal(saveCallCount(), 1);
    assert.deepEqual(JSON.parse(JSON.stringify(jmPatchCalls.at(-1))),
      { expected_version: 3, patch: { evaluation_judge_provider_id: 'prov-3' } },
      'PATCH 载荷必须为 {expected_version, patch:{evaluation_judge_provider_id}}');
    assert.equal(jmCallCount(), 1, '成功后重载供给投影（版本未变也刷新）');
    assert.equal(providerCallsOf('listProviders'), 1, '成功后重拉列表');
    assert.equal(alerts.length, alertsBeforeSet,
      '保存成功不弹提示 modal（modal 关闭 + 默认列刷新即是反馈）');
    assert.equal(body.children.length, 0, '保存成功后 modal 关闭');
    const jmTableAfterSet = find(root, node => node.tag === 'table'
      && node.children[0] && node.children[0].children[0]
      && node.children[0].children[0].children.some(
        th => th.textContent === '默认'));
    assert.ok(jmTableAfterSet, '重拉后 Provider 表格存在');
    const defaultColAfterSet = defaultColumnOf(jmTableAfterSet);
    assert.equal(defaultColAfterSet[2], '是', '新默认行（prov-3）默认列取值是');
    assert.equal(defaultColAfterSet[0], '否', '原默认行（prov-1）默认列取值否');

    // I3b) 下一次设默认 expected_version 取服务端返回版本（prov-1）
    calls.length = 0;
    let provForm1 = await openEditModal(0);
    assert.equal(defaultCheckboxOf(provForm1).checked, false,
      '原默认行在新默认生效后勾选态为否');
    defaultCheckboxOf(provForm1).checked = true;
    await provForm1.handlers.submit({ preventDefault() {} });
    assert.deepEqual(JSON.parse(JSON.stringify(jmPatchCalls.at(-1))),
      { expected_version: 4, patch: { evaluation_judge_provider_id: 'prov-1' } },
      '下次 CAS expected_version 必须取服务端返回版本');

    // I3c) 取消默认：modal 取消勾选，patch 传空串；成功后显示回落 env 提示
    calls.length = 0;
    provForm1 = await openEditModal(0);
    assert.equal(defaultCheckboxOf(provForm1).checked, true, '默认行勾选态跟随投影');
    defaultCheckboxOf(provForm1).checked = false;
    await provForm1.handlers.submit({ preventDefault() {} });
    assert.deepEqual(JSON.parse(JSON.stringify(jmPatchCalls.at(-1))),
      { expected_version: 4, patch: { evaluation_judge_provider_id: '' } },
      '取消默认必须传空串清除引用');
    assert.equal(alerts.length, alertsBeforeSet,
      '取消默认成功同样不弹提示 modal');
    assert.match(root.textContent, /未设置默认 Provider，回落 env 基线/);

    // I4) pending 期间禁用重复提交（modal 保存按钮 disabled 守卫）
    const realPatchConfig = api.patchConfig;
    let releaseDefault;
    api.patchConfig = payload => {
      calls.push(['patchConfig']);
      jmPatchCalls.push(payload);
      return new Promise(resolve => { releaseDefault = resolve; });
    };
    calls.length = 0;
    const pendingForm = await openEditModal(2); // prov-3 非默认
    defaultCheckboxOf(pendingForm).checked = true;
    const pendingSubmit = pendingForm.handlers.submit({ preventDefault() {} });
    await flush();
    assert.equal(saveCallCount(), 1, 'pending 中仅一次请求');
    await pendingForm.handlers.submit({ preventDefault() {} });
    assert.equal(saveCallCount(), 1, '操作期间禁用重复提交');
    api.patchConfig = realPatchConfig;
    releaseDefault(jmPatchResult);
    await pendingSubmit;
    await flush();

    // I5) 默认 CAS 409：Provider 已保存、modal 关闭，提示显式刷新；
    //     禁止自动重放（patchConfig 不再调用），视图仍重拉一次
    jmPatchBehavior = 'conflict';
    calls.length = 0;
    alerts.length = 0;
    const conflictForm = await openEditModal(0); // prov-1（当前非默认）
    defaultCheckboxOf(conflictForm).checked = true;
    await conflictForm.handlers.submit({ preventDefault() {} });
    jmPatchBehavior = 'ok';
    assert.equal(saveCallCount(), 1, '409 不得自动重放');
    assert.equal(jmCallCount(), 1, 'Provider 已保存后仍重拉视图');
    assert.equal(body.children.length, 0, 'Provider 已保存，modal 关闭');
    assert.match(alerts.join('\n'), /409|冲突/);
    assert.match(alerts.join('\n'), /刷新/);

    // I6) listProviders / getJudgeModel 失败：保留 skeleton + 可点击重试；
    //     重试成功恢复默认操作
    providersFail = true;
    await moduleApi.refresh(state('judge-model'));
    assert.match(root.textContent, /加载失败/);
    assert.ok(retryBtn(), '加载失败提供可点击重试');
    providersFail = false;
    await retryBtn().handlers.click();
    assert.match(root.textContent, /Provider 列表/, '重试成功恢复 Provider 列表');
    assert.ok(findButton('新增'), '重试成功恢复默认操作');
    const realGetJudgeModel = api.getJudgeModel;
    api.getJudgeModel = async () => {
      calls.push(['getJudgeModel']);
      throw new Error('request_failed');
    };
    await moduleApi.refresh(state('judge-model'));
    assert.match(root.textContent, /加载失败/, '投影失败同样报错');
    assert.match(root.textContent, /评估供给加载中/, '供给区保留加载 skeleton');
    assert.ok(retryBtn());
    api.getJudgeModel = realGetJudgeModel;
    await retryBtn().handlers.click();
    assert.match(root.textContent, /已就绪|未就绪/, '重试成功恢复供给区');

    // I7a) 新增 modal：独立 DOM id + 共用提示 + 名称置于控件上方 + 新增
    //      API Key 必填（空白拒绝）；未勾选默认时不触发 config CAS
    calls.length = 0;
    providerCalls.length = 0;
    await findButton('新增').handlers.click();
    let provForm = find(body, node => node.tag === 'form');
    assert.ok(provForm, '新增 Provider modal 未打开');
    assert.match(body.textContent,
      /Provider 配置与 Agent 共用，修改会影响共用该 Provider 的调用/);
    for (const domId of ['eval-provider-name', 'eval-provider-type',
      'eval-provider-base-url', 'eval-provider-model',
      'eval-provider-api-key', 'eval-provider-vision',
      'eval-provider-default']) {
      assert.ok(find(provForm, node => node.id === domId), '缺少独立 DOM id: ' + domId);
    }
    // 布局对齐主模型页 providers-form：字段名称置于控件上方（label 包裹），
    // 不复用评估器表单的 policy-item 左侧标签
    assert.ok(find(provForm, node => node.tag === 'label'
      && node.children.some(c => c.id === 'eval-provider-name')),
      '名称控件由 label 包裹（名称在控件上方）');
    assert.equal(find(provForm, node => node.className === 'policy-k'), undefined,
      'Provider modal 不使用左侧标签布局');
    assert.equal(defaultCheckboxOf(provForm).checked, false, '新增默认不勾选');
    assert.equal(defaultCheckboxOf(provForm).disabled, false, '新增 openai 默认可勾选');
    find(provForm, node => node.id === 'eval-provider-name').value = 'Eval Prov';
    find(provForm, node => node.id === 'eval-provider-base-url').value = 'https://api.eval.com/v1';
    find(provForm, node => node.id === 'eval-provider-model').value = 'gpt-eval';
    await provForm.handlers.submit({ preventDefault() {} });
    assert.equal(providerCallsOf('createProvider'), 0, '新增空白 API Key 不得提交');
    assert.match(body.textContent, /API Key 必填/);
    find(provForm, node => node.id === 'eval-provider-api-key').value = 'sk-eval-1';
    await provForm.handlers.submit({ preventDefault() {} });
    assert.equal(providerCallsOf('createProvider'), 1);
    assert.equal(saveCallCount(), 0, '未勾选默认时创建不触发 config CAS');
    assert.deepEqual(JSON.parse(JSON.stringify(providerCalls.find(c => c[0] === 'createProvider')[1])), {
      name: 'Eval Prov', provider_type: 'openai-compatible',
      base_url: 'https://api.eval.com/v1', model: 'gpt-eval',
      supports_vision: true, api_key: 'sk-eval-1',
    }, '创建载荷形状对齐主注册表 API');
    assert.equal(body.children.length, 0, '创建成功后 modal 关闭');
    assert.equal(providerCallsOf('listProviders'), 1, '创建成功重拉列表');
    assert.equal(jmCallCount(), 1, '创建成功重拉供给投影');

    // I7a-默认勾选可用性：anthropic 行禁用并提示；类型切换同步清空/恢复
    const anthropicForm = await openEditModal(1); // prov-2（anthropic）
    const anthCheckbox = defaultCheckboxOf(anthropicForm);
    assert.equal(anthCheckbox.disabled, true, 'anthropic 行默认勾选禁用');
    assert.equal(anthCheckbox.checked, false, 'anthropic 行默认勾选不勾选');
    assert.match(body.textContent, /协议不支持作为评估默认/);
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
    await openEditModal(0); // prov-1（openai）
    const openaiForm = find(body, node => node.tag === 'form');
    const openaiTypeSelect = find(openaiForm, node => node.id === 'eval-provider-type');
    const openaiCheckbox = defaultCheckboxOf(openaiForm);
    assert.equal(openaiCheckbox.disabled, false, 'openai 行默认勾选可用');
    openaiTypeSelect.value = 'anthropic';
    openaiTypeSelect.handlers.change();
    assert.equal(openaiCheckbox.disabled, true, '切换 anthropic 后勾选禁用');
    assert.equal(openaiCheckbox.checked, false, '切换 anthropic 后勾选清空');
    assert.match(body.textContent, /协议不支持作为评估默认/);
    openaiTypeSelect.value = 'openai-compatible';
    openaiTypeSelect.handlers.change();
    assert.equal(openaiCheckbox.disabled, false, '切回 openai 后勾选恢复可用');
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

    // I7b) 编辑 modal：预填 + API Key 三态（留空省略 / 纯空白清空 / 值更新）
    await findButton('编辑').handlers.click();
    let editForm = find(body, node => node.tag === 'form');
    assert.equal(find(editForm, node => node.id === 'eval-provider-name').value, 'Prov One',
      '编辑 modal 预填名称');
    assert.equal(find(editForm, node => node.id === 'eval-provider-api-key').value, '',
      '密钥脱敏：不回填');
    find(editForm, node => node.id === 'eval-provider-model').value = 'gpt-provider-model-2';
    await editForm.handlers.submit({ preventDefault() {} });
    let lastUpdate = providerCalls.filter(c => c[0] === 'updateProvider').at(-1);
    assert.equal(lastUpdate[1], 'prov-1', '编辑提交 updateProvider（目标 id）');
    assert.ok(!('api_key' in lastUpdate[2]), '编辑留空时请求省略 api_key');
    assert.equal(lastUpdate[2].model, 'gpt-provider-model-2');
    assert.equal(body.children.length, 0, '编辑成功后 modal 关闭');
    assert.equal(jmCallCount(), 2, '编辑成功重拉供给投影');

    await findButton('编辑').handlers.click();
    editForm = find(body, node => node.tag === 'form');
    find(editForm, node => node.id === 'eval-provider-api-key').value = '  ';
    await editForm.handlers.submit({ preventDefault() {} });
    lastUpdate = providerCalls.filter(c => c[0] === 'updateProvider').at(-1);
    assert.equal(lastUpdate[2].api_key, '', '纯空白输入发送 api_key=""');

    await findButton('编辑').handlers.click();
    editForm = find(body, node => node.tag === 'form');
    find(editForm, node => node.id === 'eval-provider-api-key').value = 'sk-rotated';
    providerBehavior = 'request_failed';
    await editForm.handlers.submit({ preventDefault() {} });
    assert.equal(body.children.length, 1, 'CRUD 失败保留表单草稿（modal 不关闭）');
    assert.match(body.textContent, /保存失败/);
    providerBehavior = 'ok';
    await editForm.handlers.submit({ preventDefault() {} });
    lastUpdate = providerCalls.filter(c => c[0] === 'updateProvider').at(-1);
    assert.equal(lastUpdate[2].api_key, 'sk-rotated', '重试提交保留的密钥输入');
    assert.equal(body.children.length, 0, '成功后 modal 关闭');

    // I7c) 关闭 modal 清空密钥输入（× 与 取消 两条路径行为一致）
    await findButton('编辑').handlers.click();
    editForm = find(body, node => node.tag === 'form');
    const raceKeyInput = find(editForm, node => node.id === 'eval-provider-api-key');
    raceKeyInput.value = 'sk-temp';
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
    assert.equal(raceKeyInput.value, '', '关闭后密钥输入清空');
    assert.equal(body.children.length, 0);
    await findButton('编辑').handlers.click();
    editForm = find(body, node => node.tag === 'form');
    const cancelKeyInput = find(editForm, node => node.id === 'eval-provider-api-key');
    cancelKeyInput.value = 'sk-temp-2';
    findButton('取消', editForm).handlers.click();
    assert.equal(cancelKeyInput.value, '', '取消路径同样清空密钥输入');
    assert.equal(body.children.length, 0);
    // backdrop 空白点击关闭同样清空密钥输入
    await findButton('编辑').handlers.click();
    editForm = find(body, node => node.tag === 'form');
    const backdropKeyInput = find(editForm, node => node.id === 'eval-provider-api-key');
    backdropKeyInput.value = 'sk-temp-3';
    const backdropNode = find(body,
      node => node.className === 'modal-backdrop evaluations-modal');
    assert.ok(backdropNode, 'modal backdrop 挂载于 body');
    backdropNode.handlers.click({ target: backdropNode });
    assert.equal(backdropKeyInput.value, '', 'backdrop 空白点击关闭同样清空密钥输入');
    assert.equal(body.children.length, 0);

    // I7d) 删除走确认 modal；is_active 行禁删；默认但非 active 行允许删除
    // prov-1 重新设为默认（编辑 modal 勾选路径）
    const resetDefaultForm = await openEditModal(0);
    defaultCheckboxOf(resetDefaultForm).checked = true;
    await resetDefaultForm.handlers.submit({ preventDefault() {} });
    await flush();
    confirmAnswer = false;
    const delDefaultRow = findButton('删除');
    assert.ok(delDefaultRow, '默认但非 active 的行允许删除');
    await delDefaultRow.handlers.click();
    assert.equal(providerCallsOf('deleteProvider'), 0, '取消确认不删除');
    assert.match(confirmCalls.at(-1), /Prov One/, '确认弹窗指明删除对象');
    confirmAnswer = true;
    await delDefaultRow.handlers.click();
    assert.equal(providerCallsOf('deleteProvider'), 1);
    assert.equal(providerCalls.find(c => c[0] === 'deleteProvider')[1], 'prov-1');
    assert.ok(findAll(root, node => node.tag === 'button'
      && node.textContent === '删除' && !node.handlers.click).length >= 1,
      'is_active 行删除按钮禁用');
    assert.equal(findAll(root, node => node.className === 'muted'
      && node.textContent === 'Agent 启用中').length, 0,
      'is_active 禁删不带冗余提示');
    // 切页后才返回的确认：不执行删除（renderToken 失效校验）
    let releaseConfirm;
    const realModalConfirm = context.NAGENT.modal.confirm;
    context.NAGENT.modal.confirm = () => new Promise(resolve => { releaseConfirm = resolve; });
    const delTokenBtn = findButton('删除');
    const delTokenClick = delTokenBtn.handlers.click();
    await flush();
    const delCallsBeforeToken = providerCallsOf('deleteProvider');
    await moduleApi.refresh(state('evaluators')); // 切页使 renderToken 失效
    releaseConfirm(true);
    await delTokenClick;
    assert.equal(providerCallsOf('deleteProvider'), delCallsBeforeToken,
      '切页后确认不执行删除');
    context.NAGENT.modal.confirm = realModalConfirm;

    // 已配置 Provider 也不允许在定义内绑定模型。
    jmProjection = { judge_ready: true, supply_source: 'provider',
      effective_model: 'gpt-provider-model', env_baseline_model: 'env-model-x',
      provider_base_url_host: 'api.example.com', default_provider_id: 'prov-1',
      default_provider_name: 'Prov One', default_provider_model: 'gpt-provider-model',
      default_provider_missing: false, config_version: 7 };
    listResult = { items: [
      { definition_id: 'e1', version: 'v1', metric_name: 'agent.answer_relevance',
        target_kind: 'agent_run', method: 'llm_judge', judge_model: 'gpt-a',
        usage: { online_enabled: false, revision: 1 } },
      { definition_id: 'e2', version: 'v1', metric_name: 'agent.answer_relevance',
        target_kind: 'agent_run', method: 'llm_judge', judge_model: 'gpt-a',
        usage: { online_enabled: false, revision: 1 } },
      { definition_id: 'e3', version: 'v1', metric_name: 'agent.answer_relevance',
        target_kind: 'agent_run', method: 'llm_judge', judge_model: '',
        usage: { online_enabled: false, revision: 1 } },
      { definition_id: 'e4', version: 'v1', metric_name: 'agent.answer_relevance',
        target_kind: 'agent_run', method: 'llm_judge',
        judge_model: '<script>unsafe</script>',
        usage: { online_enabled: false, revision: 1 } },
    ], next_cursor: null };
    await moduleApi.refresh(state('evaluators'));
    alerts.length = 0;
    await findButton('新建评估器').handlers.click();
    await flush();
    const dlForm = find(body, node => node.tag === 'form');
    assert.ok(dlForm, '新建表单未打开');
    const dlMethod = find(dlForm, node => node.name === 'method');
    dlMethod.value = 'llm_judge';
    dlMethod.handlers.change();
    assert.ok(!judgeModelInputOf(dlForm));
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();

    // 复制旧定义不得继承历史模型。
    const realDetail = api.getEvaluator;
    api.getEvaluator = async () => ({ definition: {
      definition_id: 'agent.answer_relevance', version: 'v1',
      metric_name: 'agent.answer_relevance', target_kind: 'agent_run',
      method: 'llm_judge', output_type: 'number', direction: 'higher',
      required_fields: [], judge_model: 'gpt-source-model',
      judge_params: { rubric: 'r' }, timeout_seconds: 30, material_hash: 'h',
    }, usage: { online_enabled: false, revision: 1 }, calibration: null });
    await moduleApi.refresh(state('evaluators'));
    await findButton('详情').handlers.click();
    await findButton('基于此版本新建', body).handlers.click();
    await flush();
    const srcForm = find(body, node => node.tag === 'form');
    assert.ok(!judgeModelInputOf(srcForm));
    find(srcForm, node => node.name === 'version').value = 'v9';

    createdPayloads = [];
    await srcForm.handlers.submit({ preventDefault() {} });
    assert.equal(createdPayloads.length, 1);
    assert.ok(!('judge_model' in createdPayloads[0]));
    assert.equal(body.children.length, 0, '注册成功后弹窗关闭');

    // I9b) 方法切离 llm_judge：judge_model 字段不得进入提交载荷
    await moduleApi.refresh(state('evaluators'));
    await findButton('详情').handlers.click();
    await findButton('基于此版本新建', body).handlers.click();
    const srcForm2 = find(body, node => node.tag === 'form');
    const srcMethod2 = find(srcForm2, node => node.name === 'method');
    srcMethod2.value = 'deterministic';
    srcMethod2.handlers.change();
    find(srcForm2, node => node.name === 'version').value = 'v9';
    // plan-261125 T7：multi_target 多选——方法切到 deterministic 后来源的
    // agent_run 成员失效被清除，不自动重选，须显式勾选目录兼容成员再提交
    const kind2 = find(srcForm2, node => node.name === 'target_kind' && node.tag === 'input');
    assert.ok(kind2 && !kind2.checked, '失效成员清除后不自动重选');
    kind2.checked = true;
    await kind2.handlers.change();
    createdPayloads = [];
    await srcForm2.handlers.submit({ preventDefault() {} });
    assert.equal(createdPayloads.length, 1, 'deterministic 合法提交');
    assert.ok(!('judge_model' in createdPayloads[0]),
      '方法切离 llm_judge 不得提交 judge_model');
    api.getEvaluator = realDetail;

    // I8c) 无有效供给：预填留空；未触碰提交省略 judge_model（后端归一 None）
    jmProjection = { judge_ready: false, supply_source: null, effective_model: null,
      env_baseline_model: '', provider_base_url_host: null,
      default_provider_id: '', default_provider_name: null,
      default_provider_model: null, default_provider_missing: false,
      config_version: 8 };
    listResult = { items: [], next_cursor: null };
    await moduleApi.refresh(state('evaluators'));
    alerts.length = 0;
    await findButton('新建评估器').handlers.click();
    await flush();
    const emptyForm = find(body, node => node.tag === 'form');
    const emptyMethod = find(emptyForm, node => node.name === 'method');
    emptyMethod.value = 'llm_judge';
    emptyMethod.handlers.change();
    assert.ok(!judgeModelInputOf(emptyForm));
    find(emptyForm, node => node.name === 'definition_id').value = 'judge.none';
    find(emptyForm, node => node.name === 'version').value = 'v1';
    // plan-261125 T7：目标为多选控件，提交前须显式勾选
    const emptyKind = find(emptyForm, node => node.name === 'target_kind' && node.tag === 'input');
    assert.ok(emptyKind, 'llm_judge 表单提供目标多选控件');
    emptyKind.checked = true;
    await emptyKind.handlers.change();
    createdPayloads = [];
    await emptyForm.handlers.submit({ preventDefault() {} });
    assert.equal(createdPayloads.length, 1, '无供给留空可提交');
    assert.ok(!('judge_model' in createdPayloads[0]),
      '未触碰且无供给时提交省略 judge_model');
    assert.equal(body.children.length, 0, '注册成功后弹窗关闭');

    // I10) 竞态：切页后迟到响应不改写新视图（renderToken 沿用现有键）
    let releaseLateProjection;
    const realGetJudgeModel2 = api.getJudgeModel;
    api.getJudgeModel = () => new Promise(resolve => { releaseLateProjection = resolve; });
    const lateRender = moduleApi.refresh(state('judge-model'));
    await flush();
    await moduleApi.refresh(state('evaluators'));
    api.getJudgeModel = realGetJudgeModel2;
    releaseLateProjection(jmProjection);
    await lateRender;
    assert.ok(findButton('新建评估器'), '切页后新视图保持评估器页');
    assert.doesNotMatch(root.textContent, /评估供给/, '迟到响应不得改写新视图');
    // 关 modal 后迟到失败：错误不回写、视图不改写
    await moduleApi.refresh(state('judge-model'));
    await findButton('编辑').handlers.click();
    const raceForm = find(body, node => node.tag === 'form');
    let rejectUpdate;
    const realUpdateProvider = topLevelApi.updateProvider;
    topLevelApi.updateProvider = () => new Promise((_, reject) => { rejectUpdate = reject; });
    const raceSubmit = raceForm.handlers.submit({ preventDefault() {} });
    await flush();
    const alertsBeforeRace = alerts.length;
    find(body, node => node.textContent === '×' && node.handlers.click).handlers.click();
    rejectUpdate(new Error('request_failed'));
    await raceSubmit;
    await flush();
    assert.equal(alerts.length, alertsBeforeRace, '关 modal 后迟到失败不弹错');
    assert.equal(body.children.length, 0, '关 modal 后迟到失败不重开弹窗');
    topLevelApi.updateProvider = realUpdateProvider;

    // I12) Provider 列表共享翻页（组件 2，slice 模式）：多于 LIST_PAGE_SIZE
    //      （20）时仅渲染 20 行且 pagerBar 显示正确页码；翻页渲染下一批；
    //      刷新列表（CRUD 成功同路径）后回第 1 页
    const realProvidersForPaging = providers;
    providers = [];
    for (let i = 1; i <= 25; i++) {
      providers.push({ id: 'prov-page-' + i,
        name: 'PageProv-' + String(i).padStart(2, '0'),
        provider_type: 'openai-compatible', base_url: 'https://p.example.com/v1',
        model: 'm-' + i, api_key_present: false, supports_vision: false,
        is_active: false });
    }
    providerCalls.length = 0;
    await moduleApi.refresh(state('judge-model'));
    const providerDeleteButtons = () => findAll(root, node => node.tag === 'button'
      && node.textContent === '删除' && node.handlers.click).length;
    assert.equal(providerDeleteButtons(), 20, '第 1 页仅渲染 LIST_PAGE_SIZE 行');
    assert.match(root.textContent, /第 1\/2 页/, 'pagerBar 显示第 1/2 页');
    assert.match(root.textContent, /PageProv-01/, '第 1 页含首批数据');
    assert.doesNotMatch(root.textContent, /PageProv-21/, '第 1 页不含第二批数据');
    const providerNextBtn = () => findAll(root, node => node.tag === 'button'
      && node.textContent === '下一页' && node.handlers.click)[0];
    assert.ok(providerNextBtn(), '第 1 页提供可点击的下一页');
    providerNextBtn().handlers.click();
    assert.equal(providerDeleteButtons(), 5, '翻页后第 2 页渲染剩余行');
    assert.match(root.textContent, /第 2\/2 页/, '翻页后 pagerBar 显示第 2/2 页');
    assert.match(root.textContent, /PageProv-21/, '第 2 页含第二批数据');
    assert.doesNotMatch(root.textContent, /PageProv-01/, '第 2 页不含第一批数据');
    // 刷新列表（首次进入/刷新/CRUD 成功都走 renderJudgeModel 重拉路径）回第 1 页
    await moduleApi.refresh(state('judge-model'));
    assert.equal(providerDeleteButtons(), 20, '刷新列表后回第 1 页仅渲染 20 行');
    assert.match(root.textContent, /第 1\/2 页/, '刷新列表后 pagerBar 回第 1/2 页');
    providers = realProvidersForPaging;

    // I11) 全程断言：评估默认/CRUD 操作零 activateProvider 调用
    assert.equal(activateCalls.length, 0,
      '评估页所有操作不得调用 Agent activate API');
    // 还原 mock 状态，避免污染后续（Part I 为最后一个 Part）
  }

  // -------------------------------------------------------------------------
  // Part J: 会话与运行综合分、独立筛选分页、详情和乱序保护。
  const scoreWeights = {
    'agent.answer_relevance': 30, 'agent.answer_faithfulness': 35,
    'agent.task_success': 25, 'agent.tool_contract': 10,
  };
  const sessionRow = (sessionId, overrides) => Object.assign({
    session_id: sessionId, target_service: 'n-agent',
    last_created_at: '2026-11-19T00:00:00+00:00',
    human_feedback: [],
    composite: { status: 'value', value: 0.75, scored_runs: 2, total_runs: 3 },
  }, overrides);
  const sessionParamsHistory = [];
  let sessionScoresPage = { items: [], next_cursor: null };
  const lastSessionParams = () => JSON.parse(JSON.stringify(sessionParamsHistory.at(-1) || {}));
  api.listSessionScores = async params => {
    calls.push(['listSessionScores']);
    sessionParamsHistory.push(params);
    return { ...sessionScoresPage, score_weights: scoreWeights };
  };
  const lockedRow = (metricName, sessionId) => ({
    result_id: 'res-lock-' + metricName, metric_name: metricName, provenance: 'human',
    session_id: sessionId || 'source-session-1', target_service: 'n-agent', run_id: 'run-1',
    status: 'value', passed: true, typed_value: 0.9, created_at: '2026-11-19T00:00:00+00:00',
  });
  const lockedViewTitles = () => findAll(root, node => node.tag === 'span'
    && hasClassName(node, 'panel-title')).map(node => node.textContent);
  const lastResultsParams = () => JSON.parse(JSON.stringify(resultsParamsHistory.at(-1) || {}));
  // run 粒度行（plan-261124 T3 后端聚合形状）：{target_service, run_id,
  // session_id, metrics[], result_count, last_created_at}，metrics 逐条含
  // result_id/metric_name/typed_value/status/passed/provenance/created_at
  const runMetric = (name, typedValue, status, passed) => ({
    result_id: 'res-run-' + name + '-' + String(status) + '-' + String(passed),
    metric_name: name, typed_value: typedValue, status: status, passed: passed,
    provenance: 'automatic', created_at: '2026-11-19T00:00:00+00:00',
  });
  const runRow = (metricName, runId, overrides) => Object.assign({
    target_service: 'n-agent', run_id: runId || 'run-1',
    session_id: 'source-session-1',
    metrics: [runMetric(metricName, 0.9, 'value', true)],
    composite: { status: 'value', value: 0.9 },
    result_count: 1, last_created_at: '2026-11-19T00:00:00+00:00',
  }, overrides || {});
  const lastRunParams = () => JSON.parse(JSON.stringify(runParamsHistory.at(-1) || {}));
  const runBodyRows = () => findAll(root, node => node.tag === 'tr'
    && node.children.some(c => c.tag === 'td'));

  // J1) 会话综合分、覆盖率与独立的人评详情
  sessionScoresPage = { items: [sessionRow('j1.session', {
    human_feedback: [{ result_id: 'j1.feedback', typed_value: true, status: 'value' }],
  }), sessionRow('j1.unknown', {
    composite: { status: 'value', value: 0.6, scored_runs: 1, total_runs: null },
  }), sessionRow('j1.zero', {
    composite: { status: 'value', value: 0, scored_runs: 1, total_runs: 1, notices: ['text_only_image', 'task_request', 'unsupported_claims', 'unknown_code'] },
  })], next_cursor: null };
  resultsParamsHistory.length = 0;
  calls.length = 0;
  await moduleApi.refresh(state('session-scores'));
  await flush();
  assert.equal(lastSessionParams().target_kind, undefined, '会话端点不传目标类型');
  assert.equal(resultsParamsHistory.length, 0, '会话综合分不查询原始结果列表');
  assert.equal(find(root, node => node.name === 'results_target_kind'), undefined);
  assert.ok(lockedViewTitles().includes('会话评分'));
  assert.match(root.textContent, /0\.75（已评分 2\/3）/);
  assert.match(root.textContent, /0\.60（覆盖率未知）/);
  assert.match(root.textContent, /0\.00（已评分 1\/1）/);
  assert.doesNotMatch(root.textContent, /相关性评分未使用图片/);
  assert.doesNotMatch(root.textContent, /任务受理.*交付/);
  assert.doesNotMatch(root.textContent, /部分回答缺少检索证据/);
  assert.ok(!root.textContent.includes('unknown_code'));
  assert.match(root.textContent, /回答相关度 30%.*回答忠实度 35%.*任务成功 25%.*工具契约 10%/);
  const previousGetResult = api.getResult;
  let sessionFeedbackId;
  api.getResult = async id => {
    sessionFeedbackId = id;
    return { result: { typed_value: true, status: 'value' } };
  };
  await findButton('有帮助', root).handlers.click();
  assert.equal(sessionFeedbackId, 'j1.feedback');
  find(findAll(body, node => hasClassName(node, 'modal-backdrop')).at(-1),
    node => node.textContent === '×' && node.handlers.click).handlers.click();
  api.getResult = previousGetResult;

  // J2) run-scores：独立 run 粒度端点 listRunScores + 5 列渲染
  runScoresPage = { items: [runRow('j2.run.metric', 'run-j2-1')],
    next_cursor: null, total_pages: 1, score_weights: scoreWeights };
  runParamsHistory.length = 0;
  calls.length = 0;
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.ok(calls.some(c => c[0] === 'listRunScores'), 'run-scores 须调用 listRunScores');
  assert.ok(!calls.some(c => c[0] === 'listResults'), 'run-scores 不得再走 listResults');
  assert.equal(runParamsHistory.length, 1, 'run-scores 发起一次 listRunScores');
  assert.ok(!('target_kind' in lastRunParams()), 'run-scores 不外发锁定 target_kind');
  assert.equal(find(root, node => node.name === 'results_target_kind'), undefined,
    '锁定视图不渲染目标类型下拉');
  assert.ok(lockedViewTitles().includes('运行评分'), '页面标题外壳为运行评分');
  const runHeaderLabels = () => findAll(root, node => node.tag === 'th')
    .map(node => (find(node, child => hasClassName(child, 'panel-title')) || node).textContent);
  assert.deepEqual(runHeaderLabels(), ['来源会话', 'AgentRun', '综合分', '最近时间', '操作'],
    'run-scores 5 列表头');
  assert.equal(runBodyRows().length, 1, '一个 run 一行');
  assert.ok(runBodyRows().every(row => row.children.filter(c => c.tag === 'td').length === 5),
    '每行 5 单元格');
  assert.match(root.textContent, /run-j2-1/, 'AgentRun 列显示 run_id');
  assert.equal(runBodyRows()[0].children[2].textContent, '0.90', '评分列仅显示综合分');
  assert.match(root.textContent, /不适用项移出分母.*回答相关度 30%/);
  assert.doesNotMatch(root.textContent, /j2\.run\.metric/, '分项不在列表重复展示');
  assert.ok(find(root, node => node.tag === 'a'
    && node.href === '/observations/sessions/source-session-1'),
    '来源会话列保留 observations 直达链接');

  // J2b) 同一会话两个 run 各自成行，行序与接口返回一致
  runScoresPage = { items: [
    runRow('j2b.run.metricA', 'run-j2b-1'),
    runRow('j2b.run.metricB', 'run-j2b-2'),
  ], next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runBodyRows().length, 2, '同会话两 run 各自成行');
  assert.match(root.textContent, /run-j2b-1/);
  assert.match(root.textContent, /run-j2b-2/);
  assert.ok(root.textContent.indexOf('run-j2b-1') < root.textContent.indexOf('run-j2b-2'),
    '行序与接口返回一致');

  // J2c) 综合分的原因和分项保留在详情
  runScoresPage = { items: [runRow('', 'run-j2c', {
    metrics: [
      runMetric('j2c.zero', 0, 'value', true),
      runMetric('j2c.false', false, 'value', false),
      runMetric('j2c.null', null, 'value', null),
      runMetric('j2c.object', { k: 'v' }, 'value', true),
      runMetric('j2c.skipped', null, 'skipped', null),
      runMetric('j2c.error', null, 'error', null),
    ],
    composite: {
      status: 'insufficient', value: null, notices: ['task_request'],
      components: [
        { metric_name: 'agent.answer_relevance', weight: 30, status: 'value', value: 1 },
        { metric_name: 'agent.answer_faithfulness', weight: 35, status: 'insufficient',
          value: null, reason: '缺少检索原文' },
        { metric_name: 'agent.tool_contract', weight: 10, status: 'not_applicable',
          value: null, reason: '未调用工具' },
      ],
    },
  })], next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runBodyRows()[0].children[2].textContent, '证据不足');
  assert.doesNotMatch(root.textContent, /j2c\.skipped/, '评分列只显示总分状态');
  await findButton('详情', root).handlers.click();
  const skippedDetail = find(body, node => hasClassName(node, 'modal-backdrop')
    && node.textContent.includes('run-j2c'));
  assert.match(skippedDetail.textContent, /任务受理.*交付/);
  assert.match(skippedDetail.textContent, /agent\.answer_relevance30%1\.00/);
  assert.match(skippedDetail.textContent, /agent\.answer_faithfulness35%-证据不足缺少检索原文/);
  assert.match(skippedDetail.textContent, /agent\.tool_contract10%-不适用未调用工具/);
  for (const label of ['j2c.zero0.00', 'j2c.falsefalse', 'j2c.null-', 'j2c.object{"k":"v"}',
    'j2c.skipped-跳过', 'j2c.error-评估失败']) {
    assert.ok(skippedDetail.textContent.includes(label), '详情保留原始评分: ' + label);
  }
  find(skippedDetail, node => node.textContent === '×' && node.handlers.click).handlers.click();

  // J2d) session 冲突/缺失回退：session_id=null 行显示 未关联会话，
  //      不生成 observations 链接
  runScoresPage = { items: [runRow('j2d.run.metric', 'run-j2d', { session_id: null })],
    next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.match(root.textContent, /未关联会话/, 'session 冲突（null）回退未关联会话');
  assert.equal(findAll(root, node => node.tag === 'a'
    && String(node.href || '').indexOf('/observations/sessions/') === 0).length, 0,
    '未关联会话不生成 observations 链接');

  // J2e) XSS：metrics/run_id 含 <img onerror>/& 载荷在列表与弹窗均文本渲染；
  //       打开弹窗零新请求；仅保留合法 observations 直达链接
  const xssPayload = '<img src=x onerror=alert(1)>';
  runScoresPage = { items: [{
    target_service: 'n-agent',
    run_id: 'run-xss&' + xssPayload,
    session_id: 'source-session-1',
    metrics: [runMetric('xss&' + xssPayload, xssPayload + '&amp;', 'value', true)],
    result_count: 1, last_created_at: '2026-11-19T00:00:00+00:00',
  }], next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.ok(root.textContent.includes('run-xss&' + xssPayload), 'run_id 载荷文本渲染');
  assert.ok(!runBodyRows()[0].children[2].textContent.includes(xssPayload), '列表仅显示综合分');
  assert.equal(findAll(root, node => node.tag === 'img' || node.tag === 'script').length, 0,
    '载荷不得注入 img/script 子节点');
  const xssLinks = findAll(root, node => node.tag === 'a').map(node => node.href);
  assert.ok(xssLinks.length >= 1 && xssLinks.every(href =>
    href === '/observations/sessions/' + encodeURIComponent('source-session-1')),
    '仅保留合法 observations 直达链接（session_id 经 encodeURIComponent）');
  const xssBackdropsBefore = findAll(body, node => hasClassName(node, 'modal-backdrop')).length;
  const xssCallsBefore = calls.length;
  await findButton('详情', root).handlers.click();
  await flush();
  const xssBackdrops = findAll(body, node => hasClassName(node, 'modal-backdrop'));
  assert.equal(xssBackdrops.length, xssBackdropsBefore + 1, '详情弹窗已打开');
  assert.equal(calls.length, xssCallsBefore, '打开弹窗零新请求');
  const xssModal = xssBackdrops[xssBackdrops.length - 1];
  assert.match(xssModal.textContent, /运行详情/, 'run 级弹窗标题');
  assert.ok(xssModal.textContent.includes('run-xss&' + xssPayload), '弹窗 run_id 文本渲染');
  assert.ok(xssModal.textContent.includes('xss&' + xssPayload), '弹窗指标文本渲染');
  assert.equal(findAll(xssModal, node => node.tag === 'img' || node.tag === 'script').length, 0,
    '弹窗载荷不得注入 img/script 子节点');
  assert.deepEqual(findAll(xssModal, node => node.tag === 'th').map(node => node.textContent),
    ['指标', '值', '状态', '评分来源', '时间'], '弹窗结果表 5 列');
  find(xssModal, node => node.tag === 'button' && node.textContent === '×').handlers.click();
  await flush();
  assert.equal(findAll(body, node => hasClassName(node, 'modal-backdrop')).length,
    xssBackdropsBefore, '弹窗关闭还原');

  // J3–J5) 会话的活动日期筛选、翻页和运行视图隔离
  sessionScoresPage = { items: [sessionRow('j3.session')], next_cursor: 'tok-j3' };
  await moduleApi.refresh(state('session-scores'));
  await findButton('下一页').handlers.click();
  await flush();
  assert.equal(lastSessionParams().cursor, 'tok-j3');
  const dateFilter = () => find(root, node => node.name === 'results_created_from');
  dateFilter().value = '2026-11-19T00:00:00Z';
  await dateFilter().handlers.change();
  await flush();
  assert.deepEqual(lastSessionParams(), { limit: 20, created_from: '2026-11-19T00:00:00Z' });
  await findButton('下一页').handlers.click();
  await flush();
  assert.equal(lastSessionParams().cursor, 'tok-j3');
  await findButton('上一页').handlers.click();
  await flush();
  assert.equal(lastSessionParams().cursor, undefined);
  runScoresPage = { items: [runRow('j5.run.metric', 'run-j5')],
    next_cursor: null, total_pages: 1 };
  runParamsHistory.length = 0;
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runParamsHistory.length, 1);
  assert.deepEqual(lastRunParams(), { limit: 20 });
  sessionScoresPage = { items: [], next_cursor: null };
  await moduleApi.refresh(state('session-scores'));
  await flush();
  assert.equal(lastSessionParams().created_from, '2026-11-19T00:00:00Z');
  assert.equal(lastSessionParams().cursor, undefined);
  assert.equal(dateFilter().value, '2026-11-19T00:00:00Z');

  // J12) run-scores cursor_invalid：重新查询仍调 listRunScores、清空游标、
  //      保留筛选、不外发 target_kind
  runScoresPage = { items: [runRow('j12.run.metric', 'run-j12')],
    next_cursor: 'tok-j12', total_pages: 2 };
  runParamsHistory.length = 0;
  await moduleApi.refresh(state('run-scores'));
  await flush();
  const j12RunStatus = find(root, node => node.name === 'results_status' && node.handlers.change);
  assert.ok(j12RunStatus, 'run-scores 保留状态筛选控件');
  j12RunStatus.value = 'value';
  await j12RunStatus.handlers.change();
  await flush();
  assert.ok(!('target_kind' in lastRunParams()), '筛选变更不外发 target_kind');
  await findButton('下一页').handlers.click();
  await flush();
  assert.equal(lastRunParams().cursor, 'tok-j12', 'J12 前置：run-scores 已带游标翻页');
  runScoresBehavior = 'cursor_invalid';
  await findButton('下一页').handlers.click();
  await flush();
  runScoresBehavior = 'ok';
  assert.match(root.textContent, /游标已失效/);
  assert.match(root.textContent, /重新查询/);
  runScoresPage = { items: [runRow('j12.run.retry', 'run-j12')],
    next_cursor: null, total_pages: 1 };
  await findButton('重新查询').handlers.click();
  await flush();
  const j12RunParams = lastRunParams();
  assert.equal(j12RunParams.cursor, undefined, '重新查询清空游标');
  assert.equal(j12RunParams.status, 'value', '重新查询保留用户筛选');
  assert.ok(!('target_kind' in j12RunParams), '重新查询仍不外发锁定类型');
  assert.match(root.textContent, /run-j12/, '重新查询渲染 run 粒度行');

  // J6) 乱序防护：后发请求先渲染，迟到的成功响应不落 DOM
  const j6Resolvers = [];
  const realListSessionScoresJ = api.listSessionScores;
  api.listSessionScores = params => {
    calls.push(['listSessionScores']);
    sessionParamsHistory.push(params);
    return new Promise(resolve => j6Resolvers.push(resolve));
  };
  sessionScoresPage = { items: [sessionRow('j6.late.item')], next_cursor: null };
  const j6First = moduleApi.refresh(state('session-scores'));
  await flush();
  assert.equal(j6Resolvers.length, 1, 'J6 首请求已发出');
  const j6OldDataBody = find(root, node => hasClassName(node, 'evaluations-data-body'));
  assert.ok(j6OldDataBody, 'J6 首渲染已构建数据区');
  // 用户变更状态筛选：同视图第二个请求（新 seq）
  sessionScoresPage = { items: [sessionRow('j6.fresh.item')], next_cursor: null };
  const j6Status = find(root, node => node.name === 'results_created_from' && node.handlers.change);
  j6Status.value = '2026-11-20T00:00:00Z';
  j6Status.handlers.change();
  await flush();
  assert.equal(j6Resolvers.length, 2, 'J6 第二请求已发出');
  // 后发请求先完成并渲染
  j6Resolvers[1]({ items: [sessionRow('j6.fresh.item')], next_cursor: null });
  await flush();
  assert.match(root.textContent, /j6\.fresh\.item/, '新请求先渲染');
  // 老请求迟到完成：不得把旧 items 追加回任何存活 DOM
  j6Resolvers[0]({ items: [sessionRow('j6.late.item')], next_cursor: null });
  await flush();
  assert.doesNotMatch(j6OldDataBody.textContent, /j6\.late\.item/,
    '迟到成功响应不得落入旧数据区');
  assert.equal(findAll(j6OldDataBody, node => node.tag === 'table').length, 0,
    '迟到成功响应不得向旧数据区追加表格');
  assert.match(root.textContent, /j6\.fresh\.item/, '迟到响应不得覆盖新渲染');
  api.listSessionScores = realListSessionScoresJ;
  await j6First;

  // J7) 空态：锁定类型不计为用户筛选
  sessionScoresPage = { items: [], next_cursor: null };
  const j7Clear = find(root, node => node.name === 'results_created_from' && node.handlers.change);
  j7Clear.value = '';
  await j7Clear.handlers.change();
  await flush();
  assert.match(root.textContent, /暂无会话评分/, '锁定视图空数据用类型语义空态');
  assert.doesNotMatch(root.textContent, /暂无评估结果，评估作业完成后/,
    '固定类型不得被视为用户筛选以外的默认空态口径');
  const j7Status = find(root, node => node.name === 'results_created_from' && node.handlers.change);
  j7Status.value = '2026-11-21T00:00:00Z';
  await j7Status.handlers.change();
  await flush();
  assert.match(root.textContent, /调整或清空筛选条件/,
    '有用户筛选时提示调整筛选');
  // run-scores 空态分支：先清掉 J12 遗留的运行页状态筛选（会话页/运行页
  // 筛选状态互不继承），空数据且无用户筛选 -> “暂无运行评分”
  runScoresPage = { items: [], next_cursor: null };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  const j7RunClear = find(root, node => node.name === 'results_status' && node.handlers.change);
  j7RunClear.value = '';
  await j7RunClear.handlers.change();
  await flush();
  assert.match(root.textContent, /暂无运行评分/, '运行评分空态语义');
  assert.doesNotMatch(root.textContent, /暂无会话评分/);

  // J11) B 类总闸关闭：仅停用提示，不发起 listResults/listRunScores
  const realStatusJ = api.status;
  api.status = async () => ({ enabled: false });
  calls.length = 0;
  await moduleApi.refresh(state('session-scores'));
  assert.match(root.textContent, /评估功能未启用/);
  assert.ok(!calls.some(c => c[0] === 'listResults'),
    '总闸关闭不发起 listResults（session-scores）');
  await moduleApi.refresh(state('run-scores'));
  assert.match(root.textContent, /评估功能未启用/);
  assert.ok(!calls.some(c => c[0] === 'listResults'),
    '总闸关闭不发起 listResults（run-scores）');
  assert.ok(!calls.some(c => c[0] === 'listRunScores'),
    '总闸关闭不发起 listRunScores（run-scores）');
  api.status = realStatusJ;

  // J8) 评分明细视图不受影响：目标类型下拉保留且补全 session_feedback
  await moduleApi.refresh(state('results'));
  await flush();
  // Part E 遗留 target_kind=agent_run 筛选，先清空还原默认态再断言
  const j8KindPreset = find(root, node => node.name === 'results_target_kind'
    && node.handlers.change);
  j8KindPreset.value = '';
  await j8KindPreset.handlers.change();
  await flush();
  const j8KindSelect = find(root, node => node.name === 'results_target_kind'
    && node.handlers.change);
  assert.ok(j8KindSelect, '评分明细视图保留目标类型下拉');
  const j8KindMenu = j8KindSelect.parentElement.children
    .find(node => node.attributes && node.attributes.role === 'listbox');
  assert.deepEqual(j8KindMenu.children
    .filter(node => node.attributes && node.attributes['data-value'] !== undefined)
    .map(node => node.attributes['data-value']),
    ['', 'agent_run', 'retrieval', 'session_feedback'],
    '目标类型下拉补全 session_feedback');
  assert.equal(j8KindSelect.getAttribute('data-value'), '', 'target_kind 默认空（全部目标）');
  assert.ok(j8KindMenu.children.some(node => node.textContent === '全部目标'));

  // J9) experiment-results 不受影响：仍走 listExperimentResults
  const j9ListResultsCount = calls.filter(c => c[0] === 'listResults').length;
  const j9RunScoresCount = calls.filter(c => c[0] === 'listRunScores').length;
  const j9ExperimentCount = experimentResultParams.length;
  await moduleApi.refresh(state('experiment-results'));
  await flush();
  assert.equal(calls.filter(c => c[0] === 'listResults').length, j9ListResultsCount,
    'experiment-results 不调用 listResults');
  assert.equal(calls.filter(c => c[0] === 'listRunScores').length, j9RunScoresCount,
    'experiment-results 不调用 listRunScores');
  assert.ok(experimentResultParams.length > j9ExperimentCount,
    'experiment-results 仍请求 listExperimentResults');

  // J13) 会话使用综合评分列，普通和实验评分明细继续使用原表头。
  resultsPage = { items: [lockedRow('j13.legacy.metric')], next_cursor: null };
  await moduleApi.refresh(state('results'));
  await flush();
  const j13ResultsHeaders = findAll(root, node => node.tag === 'th')
    .map(node => node.textContent);
  assert.equal(j13ResultsHeaders.length, 8, '评分明细 8 列');
  sessionScoresPage = { items: [sessionRow('j13.session')], next_cursor: null };
  await moduleApi.refresh(state('session-scores'));
  await flush();
  assert.deepEqual(runHeaderLabels(), ['来源会话', '综合分', '会话人评', '最近时间']);
  await moduleApi.refresh(state('experiment-results'));
  await flush();
  assert.deepEqual(findAll(root, node => node.tag === 'th').map(node => node.textContent),
    j13ResultsHeaders, 'experiment-results 列集合不变（8 列）');

  // J10) loadSessionTitles 延迟解析：迟到标题不得把旧 items 追加回已废弃
  //      页面。sessionTitlesPromise 为模块级永久缓存（成功/失败均缓存），
  //      主上下文已缓存 resolved promise，无法构造延迟场景——独立 vm 上下文
  //      运行（复用 Part G helperContext 先例：完整源码 + 最小 api 面）。
  {
    const j10Root = new Element();
    let resolveSessions;
    const j10Context = {
      Node: Element,
      document: {
        getElementById: () => j10Root,
        createElement: tag => new Element(tag),
        body: new Element(),
      },
      NAGENT: {
        api: {
          evaluations: {
            status: async () => ({ enabled: true }),
            listSessionScores: async () =>
              ({ items: [sessionRow('j10.session')], next_cursor: null }),
            listRunScores: async () =>
              ({ items: [runRow('j10.run.metric', 'run-j10')], next_cursor: null }),
          },
          listSessions: () => new Promise(resolve => { resolveSessions = resolve; }),
        },
      },
    };
    j10Context.window = j10Context;
    // 执行控制器在 evaluation.js 模块加载时即 createController，须先加载
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'),
      j10Context);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), j10Context);
    const j10Api = j10Context.NAGENT.evaluations;
    // 首渲染：listResults 立即成功，渲染停挂在 loadSessionTitles
    const j10FirstRender = j10Api.init({ route: { scope: 'session-scores' } });
    await flush();
    await flush();
    const j10OldDataBody = find(j10Root, node => hasClassName(node, 'evaluations-data-body'));
    assert.ok(j10OldDataBody, 'J10 首渲染已构建数据区');
    assert.equal(findAll(j10OldDataBody, node => node.tag === 'table').length, 0,
      '会话标题未解析前表格尚未渲染');
    // 切到 run-scores：旧 token 废弃，新视图也停挂在同一 loadSessionTitles
    const j10SecondRender = j10Api.init({ route: { scope: 'run-scores' } });
    await flush();
    // 迟到解析会话标题：两个挂起渲染同时恢复
    resolveSessions([{ id: 'source-session-1', title: 'J10 会话标题' }]);
    await j10FirstRender;
    await j10SecondRender;
    await flush();
    assert.match(j10Root.textContent, /run-j10/,
      '新视图（run-scores）正常渲染 run 粒度列表');
    assert.equal(findAll(j10OldDataBody, node => node.tag === 'table').length, 0,
      '迟到的会话标题解析不得把旧 items 追加回已废弃页面');
    assert.doesNotMatch(j10OldDataBody.textContent, /j10\.session\.metric/);
  }

  // -------------------------------------------------------------------------
  // J14（plan-261124 T8 S5）：补充前端契约——接口行数及顺序、空 metrics
  // 防御、其他服务会话纯文本 + n-agent encodeURIComponent 编码链接、
  // 下一页/上一页/筛选重置/普通重试仍走 listRunScores、延迟 Promise
  // 覆盖旧列表成功/异常在切换视图及同视图重查后的失效。
  // 弹窗零请求计数沿用 J2e 口径：仅围绕点击前后，列表允许已有标题加载。
  // -------------------------------------------------------------------------

  // J14a) 行数与顺序：3 个 run 三行，行序与接口返回一致
  runScoresPage = { items: [
    runRow('j14.metricA', 'run-j14-a'),
    runRow('j14.metricB', 'run-j14-b'),
    runRow('j14.metricC', 'run-j14-c'),
  ], next_cursor: null, total_pages: 1 };
  runParamsHistory.length = 0;
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runBodyRows().length, 3, 'J14a 行数与接口 items 数一致');
  let j14LastPos = -1;
  for (const runId of ['run-j14-a', 'run-j14-b', 'run-j14-c']) {
    const pos = root.textContent.indexOf(runId);
    assert.ok(pos > j14LastPos, 'J14a 行序与接口返回一致: ' + runId);
    j14LastPos = pos;
  }
  // J14a-2) 弹窗零请求计数仅围绕点击前后（列表标题走已有缓存，允许）
  const j14aCallsBefore = calls.length;
  await findButton('详情', root).handlers.click();
  await flush();
  assert.equal(calls.length, j14aCallsBefore, 'J14a 打开详情弹窗零新请求');
  find(findAll(body, node => hasClassName(node, 'modal-backdrop')).at(-1),
    node => node.tag === 'button' && node.textContent === '×').handlers.click();
  await flush();

  // J14b) 缺少综合分显示未评分，数值零仍显示 0.00。
  runScoresPage = { items: [
    runRow('', 'run-j14-empty', { metrics: [], result_count: 0, composite: null }),
    runRow('', 'run-j14-missing', {
      metrics: null, result_count: 0, composite: { status: 'value', value: 0 },
    }),
  ], next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runBodyRows().length, 2, 'J14b 空 metrics 行数不丢');
  assert.ok(runBodyRows().every(row => row.children.filter(c => c.tag === 'td').length === 5),
    'J14b 空 metrics 每行仍 5 单元格');
  const j14ScoreCells = runBodyRows().map(row => row.children.filter(c => c.tag === 'td')[2]);
  assert.deepEqual(j14ScoreCells.map(cell => cell.textContent), ['未评分', '0.00']);

  // J14c) 其他服务会话纯文本 + n-agent 会话链接经 encodeURIComponent
  runScoresPage = { items: [
    runRow('j14.other.metric', 'run-j14-other',
      { target_service: 'other-svc', session_id: 'sess-other&<x>' }),
    runRow('j14.encoded.metric', 'run-j14-enc', { session_id: 'sess a&b/c' }),
  ], next_cursor: null, total_pages: 1 };
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.ok(root.textContent.includes('sess-other&<x>'),
    'J14c 其他服务会话 ID 纯文本渲染');
  assert.equal(findAll(runBodyRows()[0], node => node.tag === 'a').length, 0,
    'J14c 其他服务会话不生成链接');
  assert.ok(find(root, node => node.tag === 'a'
    && node.href === '/observations/sessions/' + encodeURIComponent('sess a&b/c')),
    'J14c n-agent 会话链接经 encodeURIComponent 编码');

  // J14d) 下一页/上一页/筛选重置/普通重试回调仍走 listRunScores
  runScoresPage = { items: [runRow('j14.p1.metric', 'run-j14-p1')],
    next_cursor: 'tok-j14', total_pages: 2 };
  runParamsHistory.length = 0;
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(runParamsHistory.length, 1, 'J14d 首次加载一次 listRunScores');
  runScoresPage = { items: [runRow('j14.p2.metric', 'run-j14-p2')],
    next_cursor: null, total_pages: 2 };
  await findButton('下一页').handlers.click();
  await flush();
  assert.equal(runParamsHistory.length, 2, 'J14d 下一页仍走 listRunScores');
  assert.equal(lastRunParams().cursor, 'tok-j14', 'J14d 下一页携带游标');
  runScoresPage = { items: [runRow('j14.p1b.metric', 'run-j14-p1b')],
    next_cursor: 'tok-j14', total_pages: 2 };
  await findButton('上一页').handlers.click();
  await flush();
  assert.equal(runParamsHistory.length, 3, 'J14d 上一页仍走 listRunScores');
  assert.ok(!('cursor' in lastRunParams()), 'J14d 上一页回首页不带游标');
  runScoresPage = { items: [runRow('j14.filter.metric', 'run-j14-filter')],
    next_cursor: null, total_pages: 1 };
  const j14Status = find(root, node => node.name === 'results_status' && node.handlers.change);
  j14Status.value = 'error';
  await j14Status.handlers.change();
  await flush();
  assert.equal(runParamsHistory.length, 4, 'J14d 筛选重置仍走 listRunScores');
  assert.ok(!('cursor' in lastRunParams()), 'J14d 筛选变更重置游标');
  assert.equal(lastRunParams().status, 'error', 'J14d 筛选进入查询');
  // 普通重试（非游标类错误）：错误态重试回调仍走 listRunScores
  runScoresPage = { items: [runRow('j14.retry.metric', 'run-j14-retry')],
    next_cursor: null, total_pages: 1 };
  const realRunScoresJ14 = api.listRunScores;
  let j14RetryArmed = true;
  api.listRunScores = async params => {
    calls.push(['listRunScores']);
    runParamsHistory.push(params);
    if (j14RetryArmed) throw new Error('boom');
    return runScoresPage;
  };
  const j14FailRender = moduleApi.refresh(state('run-scores'));
  await flush();
  await j14FailRender;
  assert.match(root.textContent, /结果加载失败：boom/, 'J14d 普通错误进入错误态');
  j14RetryArmed = false;
  await findButton('重试', root).handlers.click();
  await flush();
  assert.match(root.textContent, /run-j14-retry/, 'J14d 普通重试渲染 run 粒度行');
  api.listRunScores = realRunScoresJ14;

  // J14e) 延迟 Promise：旧列表成功/异常在切换视图后的失效
  const j14eResolvers = [];
  const realRunScoresOriginal = api.listRunScores;
  api.listRunScores = params => {
    calls.push(['listRunScores']);
    runParamsHistory.push(params);
    return new Promise((resolve, reject) => j14eResolvers.push({ resolve, reject }));
  };
  sessionScoresPage = { items: [sessionRow('j14.fresh.session')], next_cursor: null };
  const j14eStaleRender = moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(j14eResolvers.length, 1, 'J14e 旧视图请求已挂起');
  await moduleApi.refresh(state('session-scores'));
  await flush();
  assert.match(root.textContent, /j14\.fresh\.session/, 'J14e 切换后新视图已渲染');
  // 迟到的旧视图成功响应：不落 DOM
  j14eResolvers[0].resolve({ items: [runRow('j14.stale.metric', 'run-j14-stale')],
    next_cursor: null, total_pages: 1 });
  await flush();
  await j14eStaleRender;
  assert.doesNotMatch(root.textContent, /run-j14-stale/, 'J14e 迟到成功响应不落 DOM');
  assert.match(root.textContent, /j14\.fresh\.session/, 'J14e 成功失效后新视图保留');
  // 迟到的旧视图异常：不产生错误态
  const j14eStaleErrRender = moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(j14eResolvers.length, 2, 'J14e 第二次挂起请求已发出');
  await moduleApi.refresh(state('session-scores'));
  await flush();
  j14eResolvers[1].reject(new Error('late-error'));
  await flush();
  await j14eStaleErrRender;
  assert.doesNotMatch(root.textContent, /结果加载失败：late-error/,
    'J14e 迟到异常不产生错误态');
  assert.match(root.textContent, /j14\.fresh\.session/, 'J14e 异常失效后新视图保留');
  api.listRunScores = realRunScoresOriginal;

  // J14f) 延迟 Promise：旧列表成功/异常在同视图重查后的失效
  //       （refresh 对同视图 inflight 去重，重查经筛选变更触发）
  const j14fResolvers = [];
  api.listRunScores = params => {
    calls.push(['listRunScores']);
    runParamsHistory.push(params);
    return new Promise((resolve, reject) => j14fResolvers.push({ resolve, reject }));
  };
  const j14fFirstRender = moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(j14fResolvers.length, 1, 'J14f 首请求已挂起');
  const j14fOldDataBody = find(root, node => hasClassName(node, 'evaluations-data-body'));
  assert.ok(j14fOldDataBody, 'J14f 首渲染已构建数据区');
  // 旧成功失效：新请求先渲染，旧请求迟到成功不落 DOM
  const j14fStatus = find(root, node => node.name === 'results_status' && node.handlers.change);
  j14fStatus.value = 'skipped';
  j14fStatus.handlers.change();
  await flush();
  assert.equal(j14fResolvers.length, 2, 'J14f 重查请求已挂起');
  j14fResolvers[1].resolve({ items: [runRow('j14f.fresh.metric', 'run-j14f-fresh')],
    next_cursor: null, total_pages: 1 });
  await flush();
  assert.match(root.textContent, /run-j14f-fresh/, 'J14f 新响应先渲染');
  j14fResolvers[0].resolve({ items: [runRow('j14f.stale.metric', 'run-j14f-stale')],
    next_cursor: null, total_pages: 1 });
  await flush();
  await j14fFirstRender;
  assert.doesNotMatch(j14fOldDataBody.textContent, /run-j14f-stale/,
    'J14f 迟到成功响应不得落入旧数据区');
  assert.equal(findAll(j14fOldDataBody, node => node.tag === 'table').length, 0,
    'J14f 迟到成功响应不得向旧数据区追加表格');
  assert.match(root.textContent, /run-j14f-fresh/, 'J14f 迟到成功不覆盖新渲染');
  // 旧异常失效：新请求成功渲染后，旧请求迟到异常不产生错误态
  j14fStatus.value = '';
  j14fStatus.handlers.change();
  await flush();
  j14fStatus.value = 'value';
  j14fStatus.handlers.change();
  await flush();
  assert.equal(j14fResolvers.length, 4, 'J14f 异常场景两请求已挂起');
  j14fResolvers[3].resolve({ items: [runRow('j14f.errfresh.metric', 'run-j14f-errfresh')],
    next_cursor: null, total_pages: 1 });
  await flush();
  assert.match(root.textContent, /run-j14f-errfresh/, 'J14f 异常场景新响应先渲染');
  j14fResolvers[2].reject(new Error('stale-boom'));
  await flush();
  assert.doesNotMatch(root.textContent, /结果加载失败：stale-boom/,
    'J14f 迟到异常不产生错误态');
  assert.match(root.textContent, /run-j14f-errfresh/, 'J14f 迟到异常不覆盖成功渲染');
  api.listRunScores = realRunScoresOriginal;

  // -------------------------------------------------------------------------
  // J15（plan-261124 T8 S5）：会话标题 XSS。sessionTitlesPromise 为模块级
  // 永久缓存，主上下文无法重置——独立 vm 上下文运行（复用 J10 先例）。
  // 断言：载荷文本渲染、无载荷注入 img/script/a 子节点、合法 observations
  // 链接单独断言（href 经 encodeURIComponent）、弹窗同样安全且零请求。
  // -------------------------------------------------------------------------
  {
    const j15Root = new Element();
    const j15Calls = [];
    const j15TitlePayload = '<img src=x onerror=alert(1)>';
    const j15SessionId = 'a b&c/d';
    const j15Context = {
      Node: Element,
      document: {
        getElementById: () => j15Root,
        createElement: tag => new Element(tag),
        body: new Element(),
      },
      NAGENT: {
        api: {
          evaluations: {
            status: async () => ({ enabled: true }),
            listRunScores: async () => {
              j15Calls.push(['listRunScores']);
              return { items: [Object.assign(runRow('j15.metric', 'run-j15'),
                { session_id: j15SessionId })], next_cursor: null, total_pages: 1 };
            },
          },
          listSessions: async () => {
            j15Calls.push(['listSessions']);
            return [{ id: j15SessionId, title: j15TitlePayload + '&amp;' }];
          },
        },
      },
    };
    j15Context.window = j15Context;
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'),
      j15Context);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), j15Context);
    const j15Api = j15Context.NAGENT.evaluations;
    await j15Api.init({ route: { scope: 'run-scores' } });
    await flush();
    await flush();
    // 文本渲染：载荷与 HTML 实体均为纯文本
    assert.ok(j15Root.textContent.includes(j15TitlePayload), 'J15 会话标题载荷文本渲染');
    assert.ok(j15Root.textContent.includes(j15TitlePayload + '&amp;'),
      'J15 会话标题实体文本渲染');
    assert.equal(findAll(j15Root, node => node.tag === 'img' || node.tag === 'script').length, 0,
      'J15 载荷不得注入 img/script 子节点');
    // 合法 observations 链接单独断言：href 编码正确，链接内无 img/script/a 子节点
    const j15Link = find(j15Root, node => node.tag === 'a'
      && node.href === '/observations/sessions/' + encodeURIComponent(j15SessionId));
    assert.ok(j15Link, 'J15 合法 observations 链接单独断言（encodeURIComponent）');
    assert.equal(findAll(j15Link, node => node.tag === 'img' || node.tag === 'script'
      || node.tag === 'a').filter(node => node !== j15Link).length, 0,
      'J15 链接内无载荷注入 img/script/a 子节点');
    // 弹窗零请求计数仅围绕点击前后（列表标题允许已加载）；弹窗同样文本渲染
    const j15CallsBefore = j15Calls.length;
    await findButton('详情', j15Root).handlers.click();
    await flush();
    assert.equal(j15Calls.length, j15CallsBefore, 'J15 打开弹窗零新请求');
    const j15Modal = findAll(j15Context.document.body,
      node => hasClassName(node, 'modal-backdrop')).at(-1);
    assert.ok(j15Modal, 'J15 详情弹窗已打开');
    assert.ok(j15Modal.textContent.includes(j15TitlePayload), 'J15 弹窗标题载荷文本渲染');
    assert.equal(findAll(j15Modal, node => node.tag === 'img' || node.tag === 'script').length, 0,
      'J15 弹窗载荷不得注入 img/script 子节点');
    assert.ok(find(j15Modal, node => node.tag === 'a'
      && node.href === '/observations/sessions/' + encodeURIComponent(j15SessionId)),
      'J15 弹窗保留合法 observations 链接');
    find(j15Modal, node => node.tag === 'button' && node.textContent === '×').handlers.click();
    await flush();
  }

  // -------------------------------------------------------------------------
  // J16（plan-261124 T8 S5）：标题回调在同视图重查后的失效——延迟解析的
  // 会话标题恢复时，旧渲染（重查前的 seq）不得把旧 items 追加回旧数据区。
  // -------------------------------------------------------------------------
  {
    const j16Root = new Element();
    let resolveSessions16;
    let j16RunPage = { items: [Object.assign(runRow('j16.stale.metric', 'run-j16-a'),
      { session_id: 'j16-sess' })], next_cursor: null, total_pages: 1 };
    const j16Context = {
      Node: Element,
      document: {
        getElementById: () => j16Root,
        createElement: tag => new Element(tag),
        body: new Element(),
      },
      NAGENT: {
        api: {
          evaluations: {
            status: async () => ({ enabled: true }),
            listRunScores: async () => j16RunPage,
          },
          listSessions: () => new Promise(resolve => { resolveSessions16 = resolve; }),
        },
      },
    };
    j16Context.window = j16Context;
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'),
      j16Context);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), j16Context);
    const j16Api = j16Context.NAGENT.evaluations;
    // 首渲染：listRunScores 立即成功，渲染停挂在 loadSessionTitles
    const j16FirstRender = j16Api.init({ route: { scope: 'run-scores' } });
    await flush();
    await flush();
    const j16OldDataBody = find(j16Root, node => hasClassName(node, 'evaluations-data-body'));
    assert.ok(j16OldDataBody, 'J16 首渲染已构建数据区');
    assert.equal(findAll(j16OldDataBody, node => node.tag === 'table').length, 0,
      'J16 会话标题未解析前表格尚未渲染');
    // 同视图重查：筛选变更触发第二次渲染，同样停挂在缓存的标题 Promise
    j16RunPage = { items: [Object.assign(runRow('j16.fresh.metric', 'run-j16-b'),
      { session_id: 'j16-sess' })], next_cursor: null, total_pages: 1 };
    const j16Status = find(j16Root, node => node.name === 'results_status' && node.handlers.change);
    j16Status.value = 'value';
    j16Status.handlers.change();
    await flush();
    await flush();
    const j16NewDataBody = find(j16Root, node => hasClassName(node, 'evaluations-data-body'));
    assert.ok(j16NewDataBody && j16NewDataBody !== j16OldDataBody, 'J16 重查构建新数据区');
    // 迟到解析会话标题：旧渲染 seq 已过期，不得落 DOM；新渲染带标题出表格
    resolveSessions16([{ id: 'j16-sess', title: 'J16 会话标题' }]);
    await j16FirstRender;
    await flush();
    await flush();
    assert.match(j16Root.textContent, /run-j16-b/, 'J16 重查渲染新 items');
    assert.match(j16Root.textContent, /J16 会话标题/, 'J16 标题解析后渲染会话标题');
    assert.equal(findAll(j16OldDataBody, node => node.tag === 'table').length, 0,
      'J16 迟到标题解析不得把旧 items 追加回旧数据区');
    assert.doesNotMatch(j16OldDataBody.textContent, /run-j16-a/);
  }

  // -------------------------------------------------------------------------
  // Part M（plan-261213 T7 + 20261220 搜索下拉）：评分三视图会话筛选与
  // URL 预填。会话筛选为单控件搜索下拉（combobox：输入框 + 过滤菜单合一，
  // mousedown 提交选项）。sessionTitlesPromise 与 URL 应用状态均为模块级
  // 缓存，目录行为需按场景控制——按 J10/J16 先例建独立 VM（先
  // evaluation-executions.js 再 evaluation.js），注入 location.search 与
  // URLSearchParams，避免目录缓存污染。M1 三视图首查预填与 management-api
  // 实际编码 + 实验页无会话痕迹；M2 会话提交/游标重置/清除/空态提示/重新
  // 查询；M3 目录延迟/拒绝/空数组/缺项；M4 挂起重入/手选保留/deactivate
  // 重入；M4c 输入筛选菜单。
  // -------------------------------------------------------------------------
  const encSessionId = encodeURIComponent('A +/B');
  assert.equal(encSessionId, 'A%20%2B%2FB', 'M 前置：样例会话 ID 编码含空格/加号/斜杠');

  // M0) management-api 实际编码：非空 session_id 原样 encodeURIComponent，空值跳过
  await evaluationsApi.listResults({ limit: 20, session_id: 'A +/B' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/results?limit=20&session_id=A%20%2B%2FB',
    'M0 management-api listResults 对 session_id 做 encodeURIComponent');
  await evaluationsApi.listRunScores({ limit: 20, session_id: 'A +/B' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/run-scores?limit=20&session_id=A%20%2B%2FB',
    'M0 management-api listRunScores 编码 session_id');
  await evaluationsApi.listSessionScores({ limit: 20, session_id: 'A +/B' });
  assert.equal(fetchCalls.at(-1).url,
    '/chat/evaluations/session-scores?limit=20&session_id=A%20%2B%2FB',
    'M0 management-api listSessionScores 编码 session_id');
  await evaluationsApi.listResults({ limit: 20, session_id: '' });
  assert.equal(fetchCalls.at(-1).url, '/chat/evaluations/results?limit=20',
    'M0 空会话值不进查询串');

  // 独立 VM 工厂：每场景全新模块实例（目录缓存/URL 应用状态互不污染）；
  // 记录全部列表调用（JSON 归一到宿主 realm）与调用顺序
  const makeFilterVm = (scenario) => {
    const filterRoot = new Element();
    const filterBody = new Element();
    const impls = {
      listResults: () => ({ items: [], next_cursor: null }),
      listRunScores: () => ({ items: [], next_cursor: null }),
      listSessionScores: () => ({ items: [], next_cursor: null }),
      listExperimentResults: () => ({ items: [], next_cursor: null }),
      listExperiments: () => ({ items: [], next_cursor: null }),
      listSessions: () => [],
      // 会话筛选目录准入白名单走 C 类配置端点；默认缺字段 -> dashboard 回落
      getConfig: () => ({ config: {}, version: 1, updated_at: '', updated_by: '' }),
    };
    Object.keys(scenario || {}).forEach((key) => {
      if (Object.prototype.hasOwnProperty.call(impls, key)
        && typeof scenario[key] === 'function') {
        impls[key] = scenario[key];
      }
    });
    const filterCalls = {
      listResults: [], listRunScores: [], listSessionScores: [],
      listExperimentResults: [], listExperiments: [], listSessions: [],
      getConfig: [],
      order: [],
    };
    const record = name => (params) => {
      filterCalls[name].push(JSON.parse(JSON.stringify(params || {})));
      filterCalls.order.push(name);
      return impls[name](params);
    };
    const filterContext = {
      Node: Element,
      document: {
        getElementById: () => filterRoot,
        createElement: tag => new Element(tag),
        createTextNode: text => ({ textContent: String(text), children: [] }),
        body: filterBody,
      },
      location: { pathname: '/evaluations', search: (scenario && scenario.search) || '' },
      URLSearchParams,
      NAGENT: {
        api: {
          evaluations: {
            status: async () => ({ enabled: true }),
            listResults: record('listResults'),
            listRunScores: record('listRunScores'),
            listSessionScores: record('listSessionScores'),
            listExperimentResults: record('listExperimentResults'),
            listExperiments: record('listExperiments'),
            getConfig: record('getConfig'),
          },
          listSessions: () => {
            filterCalls.listSessions.push(null);
            filterCalls.order.push('listSessions');
            return impls.listSessions();
          },
        },
      },
    };
    filterContext.window = filterContext;
    // 执行控制器在 evaluation.js 模块加载时即 createController，须先加载
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'),
      filterContext);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), filterContext);
    const sessionInput = () => find(filterRoot, node => node.name === 'results_session_id'
      && node.tag === 'input');
    const sessionMenu = () => {
      const input = sessionInput();
      if (!input || !input.parentElement) return undefined;
      return input.parentElement.children.find(node => node.tag === 'div'
        && node.attributes.role === 'listbox');
    };
    const sessionOption = value => {
      const menu = sessionMenu();
      return menu
        ? menu.children.find(node => node.attributes['data-value'] === value)
        : undefined;
    };
    return {
      root: filterRoot,
      body: filterBody,
      calls: filterCalls,
      api: filterContext.NAGENT.evaluations,
      state: view => ({ activeTab: 'evaluations-' + view, route: { scope: view } }),
      sessionInput: sessionInput,
      sessionMenu: sessionMenu,
      sessionOption: sessionOption,
      pagerInfo: () => find(filterRoot, node => hasClassName(node, 'evaluations-pager__info')),
      button: label => find(filterRoot, node => node.tag === 'button'
        && node.textContent === label && node.handlers.click),
      location: filterContext.location,
    };
  };

  // M1) 三视图逐一：URL 深链首查仅一次且解码为未裁剪原始值；实验页只
  // 预填 experiment_id，无会话控件与请求键
  {
    const m1 = makeFilterVm({ search: '?session_id=' + encSessionId });
    await m1.api.init(m1.state('results'));
    await flush();
    assert.deepEqual(m1.calls.listResults, [{ limit: 20, session_id: 'A +/B' }],
      'M1 results 首查仅一次且解码 ?session_id 为未裁剪原始值');
    assert.equal(m1.sessionInput().value, 'A +/B', 'M1 会话搜索下拉显示预填值');
    await m1.api.init(m1.state('run-scores'));
    await flush();
    assert.deepEqual(m1.calls.listRunScores, [{ limit: 20, session_id: 'A +/B' }],
      'M1 run-scores 首查仅一次且预填同一会话值');
    await m1.api.init(m1.state('session-scores'));
    await flush();
    assert.deepEqual(m1.calls.listSessionScores, [{ limit: 20, session_id: 'A +/B' }],
      'M1 session-scores 首查仅一次且预填同一会话值');
    assert.equal(m1.location.search, '?session_id=' + encSessionId,
      'M1 URL 状态不被前端改写');
    assert.ok(!m1.calls.order.includes('listExperimentResults'),
      'M1 线上视图不发实验请求');
  }
  {
    const m1e = makeFilterVm({ search: '?experiment_id=exp-m1&session_id=' + encSessionId });
    await m1e.api.init(m1e.state('experiment-results'));
    await flush();
    await flush();
    assert.deepEqual(m1e.calls.listExperimentResults,
      [{ limit: 20, experiment_id: 'exp-m1' }],
      'M1 实验页只预填 experiment_id，不发送 session_id');
    assert.equal(m1e.sessionInput(), undefined, 'M1 实验页无会话搜索下拉');
    assert.equal(find(m1e.root, node => node.name === 'results_experiment_id')
      .getAttribute('data-value'), 'exp-m1', 'M1 实验页实验下拉预填');
    assert.ok(!m1e.calls.order.includes('listResults'), 'M1 实验页不发线上结果请求');
    assert.ok(!m1e.calls.order.includes('listSessionScores'), 'M1 实验页不发会话评分请求');
    assert.ok(!m1e.calls.order.includes('getConfig'), 'M1 实验页不发准入白名单配置请求');
  }

  // M2) 会话搜索下拉：菜单含“全部会话”空值项与目录标题/原 ID 选项；提交
  // （mousedown 选项）后第二页切换/清除均移除游标、保留日期筛选、不改
  // URL、不污染其它视图；目录解析后输入框显示会话标题
  {
    const m2Pages = {
      p1: { items: [resultRow], next_cursor: 'tok-m2', total_pages: 3 },
      p2: { items: [Object.assign({}, resultRow, { result_id: 'res-m2-p2' })],
        next_cursor: 'tok-m2b', total_pages: 3 },
    };
    const m2 = makeFilterVm({
      listSessions: async () => [
        { id: 'sess-1', title: '会话一', source: 'dashboard' },
        { id: 'sess-2', title: '', source: 'dashboard' },
      ],
      listResults: params => (params.cursor ? m2Pages.p2 : m2Pages.p1),
    });
    await m2.api.init(m2.state('results'));
    await flush();
    await flush();
    const m2OptionOf = value => m2.sessionOption(value);
    assert.equal(m2.sessionInput().value, '', 'M2 默认无选中（输入框显示空）');
    assert.ok(m2OptionOf('') && m2OptionOf('').textContent === '全部会话',
      'M2 空值项文案为全部会话');
    assert.ok(m2OptionOf('sess-1') && m2OptionOf('sess-1').textContent === '会话一',
      'M2 目录标题作为选项文案');
    assert.ok(m2OptionOf('sess-2') && m2OptionOf('sess-2').textContent === 'sess-2',
      'M2 目录空标题回退原 ID');
    const m2Date = () => find(m2.root,
      node => node.name === 'results_created_from' && node.handlers.change);
    m2Date().value = '2026-12-01T00:00:00Z';
    await m2Date().handlers.change();
    await flush();
    assert.deepEqual(m2.calls.listResults.at(-1),
      { limit: 20, created_from: '2026-12-01T00:00:00Z' }, 'M2 日期筛选进入查询');
    await m2.button('下一页').handlers.click();
    await flush();
    assert.equal(m2.calls.listResults.at(-1).cursor, 'tok-m2', 'M2 前置：第二页带游标');
    await m2.sessionOption('sess-1').handlers.mousedown();
    await flush();
    await flush();
    assert.deepEqual(m2.calls.listResults.at(-1),
      { limit: 20, created_from: '2026-12-01T00:00:00Z', session_id: 'sess-1' },
      'M2 会话切换移除游标并保留日期筛选');
    assert.equal(m2.location.search, '', 'M2 筛选交互不改写 URL');
    assert.equal(m2.sessionInput().value, '会话一',
      'M2 提交后输入框显示会话标题');
    await m2.sessionOption('').handlers.mousedown();
    await flush();
    assert.deepEqual(m2.calls.listResults.at(-1),
      { limit: 20, created_from: '2026-12-01T00:00:00Z' }, 'M2 清除会话仅去掉会话键');
    await m2.api.init(m2.state('run-scores'));
    await flush();
    assert.ok(!('session_id' in m2.calls.listRunScores.at(-1)),
      'M2 results 会话筛选不污染 run-scores');
    assert.ok(!('created_from' in m2.calls.listRunScores.at(-1)),
      'M2 results 日期筛选不污染 run-scores');
  }
  {
    // 仅会话筛选无匹配（URL 预填）：显示可调整筛选提示；空态保留控件与
    // 清除入口
    const m2s = makeFilterVm({
      search: '?session_id=sess-none',
      listSessionScores: () => ({ items: [], next_cursor: null }),
    });
    await m2s.api.init(m2s.state('session-scores'));
    await flush();
    assert.match(m2s.root.textContent, /调整或清空筛选条件/,
      'M2 仅会话筛选无匹配显示可调整筛选提示');
    assert.ok(m2s.sessionInput(), 'M2 空态保留会话搜索下拉');
    assert.equal(m2s.sessionInput().value, 'sess-none', 'M2 空态保留当前选择显示');
    await m2s.sessionOption('').handlers.mousedown();
    await flush();
    assert.match(m2s.root.textContent, /暂无会话评分/, 'M2 清除后回到类型空态');
  }
  {
    // 带游标错误：点击“重新查询”保留会话筛选并回首页
    let m2cBehavior = 'ok';
    const m2cPage = { items: [resultRow], next_cursor: 'tok-m2c', total_pages: 2 };
    const m2c = makeFilterVm({
      search: '?session_id=sess-cursor',
      listResults: params => {
        if (params.cursor && m2cBehavior === 'cursor_invalid') throw new Error('cursor_invalid');
        return m2cPage;
      },
    });
    await m2c.api.init(m2c.state('results'));
    await flush();
    assert.equal(m2c.sessionInput().value, 'sess-cursor', 'M2 前置：预填会话生效');
    await m2c.button('下一页').handlers.click();
    await flush();
    assert.equal(m2c.calls.listResults.at(-1).cursor, 'tok-m2c', 'M2 前置：带会话筛选翻页');
    m2cBehavior = 'cursor_invalid';
    await m2c.button('下一页').handlers.click();
    await flush();
    m2cBehavior = 'ok';
    assert.match(m2c.root.textContent, /游标已失效/, 'M2 带游标错误提示重新查询');
    assert.ok(m2c.sessionInput(), 'M2 错误态保留会话搜索下拉');
    await m2c.button('重新查询').handlers.click();
    await flush();
    const m2cRetry = m2c.calls.listResults.at(-1);
    assert.ok(!('cursor' in m2cRetry), 'M2 重新查询回首页不带游标');
    assert.equal(m2cRetry.session_id, 'sess-cursor', 'M2 重新查询保留会话筛选');
    assert.match(m2c.root.textContent, /source-session-1/, 'M2 重新查询恢复列表渲染');
  }

  // M3) 目录延迟/拒绝/空数组/缺项：评分调用先发生，成功、空态、错误均
  // 保留控件和清除入口；迟到目录不重置选择、页码，不追加评分请求
  {
    // M3a 目录延迟：评分请求先于目录请求；空页/翻页路径提前返回也能填充；
    // 迟到目录不重置选择/页码/不追加评分请求
    let resolveSessionsM3;
    const m3 = makeFilterVm({
      search: '?session_id=sess-late',
      listSessions: () => new Promise(resolve => { resolveSessionsM3 = resolve; }),
      listResults: params => (params.cursor
        ? { items: [Object.assign({}, resultRow, { result_id: 'res-m3-p2' })],
          next_cursor: null, total_pages: 2 }
        : { items: [], next_cursor: 'tok-m3', total_pages: 2 }),
    });
    const m3Init = m3.api.init(m3.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m3.calls.order, ['listResults', 'listSessions', 'getConfig'],
      'M3 评分调用先于目录请求发生（目录含准入白名单配置）');
    assert.match(m3.root.textContent, /暂无评估结果/,
      'M3 空页提前返回后渲染空态');
    assert.ok(m3.sessionInput(), 'M3 目录未解析时搜索下拉已渲染');
    assert.equal(m3.sessionInput().value, 'sess-late',
      'M3 目录未解析时预填值显示原 ID');
    assert.deepEqual(m3.sessionMenu().children.map(node => node.attributes['data-value']),
      [''], 'M3 目录未解析时菜单仅全部会话');
    // 翻第二页（表格渲染停挂在目录 Promise；点击不 await，等待会挂起整个
    // harness，由后续 flush 与目录解析推进）
    m3.button('下一页').handlers.click();
    await flush();
    await flush();
    assert.equal(m3.calls.listResults.length, 2, 'M3 前置：URL 首查与翻页各一次查询');
    // 迟到目录解析：选项填充、选择/页码保留、不追加评分请求
    resolveSessionsM3([{ id: 'source-session-1', title: 'M3 迟到会话', source: 'dashboard' }]);
    await m3Init;
    await flush();
    await flush();
    assert.equal(m3.pagerInfo().textContent, '第 2/2 页', 'M3 前置：已翻至第二页且迟到目录不重置页码');
    assert.equal(m3.sessionInput().value, 'sess-late', 'M3 迟到目录不重置选择（缺项保持原 ID 显示）');
    assert.ok(m3.sessionMenu().children.some(node => node.attributes['data-value'] === 'source-session-1'
      && node.textContent === 'M3 迟到会话'), 'M3 迟到目录填充标题选项');
    assert.match(m3.root.textContent, /M3 迟到会话/, 'M3 迟到目录解析后表格渲染标题');
  }
  {
    // M3b 目录拒绝：评分错误态与结果渲染不受目录失败影响，控件与清除
    // 入口保留
    let m3bBehavior = 'fail';
    const m3b = makeFilterVm({
      search: '?session_id=sess-missing',
      listSessions: async () => { throw new Error('directory-boom'); },
      listResults: () => {
        if (m3bBehavior === 'fail') throw new Error('boom');
        return { items: [Object.assign({}, resultRow, { session_id: 'sess-reject' })],
          next_cursor: null };
      },
    });
    await m3b.api.init(m3b.state('results'));
    await flush();
    assert.match(m3b.root.textContent, /结果加载失败：boom/,
      'M3 评分错误态独立于目录失败');
    assert.ok(m3b.sessionInput(), 'M3 错误态保留会话搜索下拉与清除入口');
    m3bBehavior = 'ok';
    await m3b.button('重试').handlers.click();
    await flush();
    assert.match(m3b.root.textContent, /sess-reject/, 'M3 目录失败后评分结果仍按原 ID 渲染');
    assert.equal(m3b.sessionInput().value, 'sess-missing',
      'M3 目录失败时预填值显示保留');
    assert.ok(m3b.sessionOption(''), 'M3 清除入口（全部会话）保留');
    await m3b.sessionOption('').handlers.mousedown();
    await flush();
    assert.ok(!('session_id' in m3b.calls.listResults.at(-1)), 'M3 目录失败时清除入口可用');
  }
  {
    // M3c 目录空数组：菜单仅全部会话，评分渲染与清除入口不受影响
    const m3c = makeFilterVm({
      search: '?session_id=sess-any',
      listSessions: async () => [],
      listSessionScores: () => ({ items: [sessionRow('m3c.session')],
        next_cursor: null, total_pages: 1 }),
    });
    await m3c.api.init(m3c.state('session-scores'));
    await flush();
    await flush();
    assert.match(m3c.root.textContent, /m3c\.session/, 'M3 空目录不影响会话评分渲染');
    assert.deepEqual(m3c.sessionMenu().children.map(node => node.attributes['data-value']),
      [''], 'M3 空目录菜单仅空值项');
    assert.equal(m3c.sessionInput().value, 'sess-any', 'M3 空目录预填值显示保留');
    await m3c.sessionOption('').handlers.mousedown();
    await flush();
    assert.ok(!('session_id' in m3c.calls.listSessionScores.at(-1)),
      'M3 空目录清除入口可用');
  }
  {
    // M3d 目录缺项：预填会话不在目录时输入框保持原 ID 显示，值不丢失
    const m3d = makeFilterVm({
      search: '?session_id=sess-zzz',
      listSessions: async () => [{ id: 'sess-1', title: '会话一', source: 'dashboard' }],
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m3d.api.init(m3d.state('results'));
    await flush();
    await flush();
    assert.equal(m3d.calls.listResults[0].session_id, 'sess-zzz',
      'M3 前置：URL 预填缺项会话');
    assert.equal(m3d.sessionInput().value, 'sess-zzz', 'M3 缺项时保留当前值显示');
    assert.ok(m3d.sessionOption('sess-1')
      && m3d.sessionOption('sess-1').textContent === '会话一', 'M3 目录正常项仍在');
    assert.ok(!m3d.sessionOption('sess-zzz'), 'M3 缺项不伪造目录选项');
  }

  // M4) 挂起与重入：挂起 A 同 URL 重入只请求一次；变 B 立即发新请求，
  // B 先完成后 A 成功/失败均不覆盖；手选 Y 同 URL refresh 保留；deactivate
  // 后同视图重入恢复 URL
  {
    const m4Resolvers = [];
    const m4 = makeFilterVm({
      search: '?session_id=sess-A',
      listResults: () => new Promise((resolve, reject) => m4Resolvers.push({ resolve, reject })),
    });
    const m4First = m4.api.init(m4.state('results'));
    await flush();
    assert.equal(m4Resolvers.length, 1, 'M4 首请求 A 已挂起');
    const m4Reentry = m4.api.init(m4.state('results'));
    await flush();
    assert.equal(m4Resolvers.length, 1, 'M4 同 URL 重入只请求一次');
    m4.location.search = '?session_id=sess-B';
    const m4Second = m4.api.init(m4.state('results'));
    await flush();
    assert.equal(m4Resolvers.length, 2, 'M4 变 B 立即发新请求');
    assert.equal(m4.calls.listResults[1].session_id, 'sess-B', 'M4 B 请求携带新会话');
    assert.ok(!('cursor' in m4.calls.listResults[1]), 'M4 变 B 分页复位');
    // B 先完成并渲染（列表不展示 result_id，用指标名区分来源请求）
    m4Resolvers[1].resolve({ items: [Object.assign({}, resultRow,
      { metric_name: 'm4.b.metric', session_id: 'sess-B' })], next_cursor: null });
    await flush();
    assert.match(m4.root.textContent, /m4\.b\.metric/, 'M4 B 先完成先渲染');
    // A 迟到成功：不得覆盖
    m4Resolvers[0].resolve({ items: [Object.assign({}, resultRow,
      { metric_name: 'm4.a.metric' })], next_cursor: null });
    await flush();
    await m4First;
    await m4Second;
    await m4Reentry;
    assert.match(m4.root.textContent, /m4\.b\.metric/, 'M4 A 迟到成功不覆盖 B');
    assert.doesNotMatch(m4.root.textContent, /m4\.a\.metric/, 'M4 A 迟到成功不落 DOM');
    // A 迟到失败：不产生错误态
    m4.location.search = '?session_id=sess-A2';
    const m4Third = m4.api.init(m4.state('results'));
    await flush();
    assert.equal(m4Resolvers.length, 3, 'M4 A2 请求已挂起');
    m4.location.search = '?session_id=sess-C';
    const m4Fourth = m4.api.init(m4.state('results'));
    await flush();
    assert.equal(m4Resolvers.length, 4, 'M4 C 请求已挂起');
    m4Resolvers[3].resolve({ items: [Object.assign({}, resultRow,
      { metric_name: 'm4.c.metric' })], next_cursor: null });
    await flush();
    assert.match(m4.root.textContent, /m4\.c\.metric/, 'M4 C 渲染');
    m4Resolvers[2].reject(new Error('late-m4-boom'));
    await flush();
    await m4Third;
    await m4Fourth;
    assert.doesNotMatch(m4.root.textContent, /结果加载失败：late-m4-boom/,
      'M4 A 迟到失败不产生错误态');
    assert.match(m4.root.textContent, /m4\.c\.metric/, 'M4 迟到失败不覆盖 C 渲染');
  }
  {
    // M4b 手选与重入：同 URL refresh 保留手选；deactivate 后同视图重入
    // 恢复 URL 预填
    const m4b = makeFilterVm({
      search: '?session_id=sess-URL',
      listSessions: async () => [{ id: 'sess-Y', title: '手选会话', source: 'dashboard' }],
      listResults: () => ({ items: [resultRow], next_cursor: null }),
    });
    await m4b.api.init(m4b.state('results'));
    await flush();
    await flush();
    assert.equal(m4b.calls.listResults[0].session_id, 'sess-URL', 'M4b URL 预填生效');
    await m4b.sessionOption('sess-Y').handlers.mousedown();
    await flush();
    await flush();
    assert.equal(m4b.calls.listResults.at(-1).session_id, 'sess-Y', 'M4b 手选进入查询');
    await m4b.api.refresh(m4b.state('results'));
    await flush();
    assert.equal(m4b.calls.listResults.at(-1).session_id, 'sess-Y',
      'M4b 同 URL 刷新保留手选');
    assert.equal(m4b.calls.listResults.length, 3, 'M4b 刷新恰好一次新查询');
    m4b.api.deactivate();
    await m4b.api.init(m4b.state('results'));
    await flush();
    assert.equal(m4b.calls.listResults.at(-1).session_id, 'sess-URL',
      'M4b deactivate 后同视图重入恢复 URL');
  }
  {
    // M4c 会话搜索筛选（20261220）：单控件搜索下拉输入标题/ID 子串过滤
    // 菜单选项（大小写不敏感），输入不触发列表请求、不提交值；无匹配显示
    // 占位提示（无提交入口）；清空恢复全量目录；选择提交进入查询并显示标题
    const m4c = makeFilterVm({
      listSessions: async () => [
        { id: 'sess-alpha', title: 'Alpha 会话', source: 'dashboard' },
        { id: 'sess-beta', title: 'Beta 任务', source: 'dashboard' },
        { id: 'sess-gamma', title: '', source: 'dashboard' },
      ],
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m4c.api.init(m4c.state('results'));
    await flush();
    await flush();
    const m4cInput = () => m4c.sessionInput();
    assert.ok(m4cInput(), 'M4c 搜索下拉输入框已渲染');
    assert.equal(m4cInput().getAttribute('aria-label'), '会话筛选',
      'M4c 输入框 aria-label 为会话筛选');
    assert.equal(m4cInput().placeholder, '全部会话',
      'M4c 输入框 placeholder 为全部会话');
    const m4cCallsBefore = m4c.calls.listResults.length;
    // 标题子串过滤：全部会话常驻首位，仅匹配项进入菜单
    m4cInput().value = 'alpha';
    await m4cInput().handlers.input();
    assert.deepEqual(m4c.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 'sess-alpha'], 'M4c 标题子串过滤菜单选项');
    assert.equal(m4c.calls.listResults.length, m4cCallsBefore,
      'M4c 输入不触发列表请求');
    // ID 子串 + 大小写不敏感（空标题回退原 ID 参与匹配）
    m4cInput().value = 'GAMMA';
    await m4cInput().handlers.input();
    assert.deepEqual(m4c.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 'sess-gamma'], 'M4c ID 子串大小写不敏感过滤');
    // 无匹配：仅剩全部会话可提交，占位提示无 data-value
    m4cInput().value = '不存在的标题';
    await m4cInput().handlers.input();
    const m4cMenu = m4c.sessionMenu();
    assert.deepEqual(m4cMenu.children
      .map(node => node.attributes['data-value'])
      .filter(value => value !== undefined),
    [''], 'M4c 无匹配时仅剩全部会话可提交');
    assert.ok(m4cMenu.children.some(node => node.textContent === '无匹配会话'),
      'M4c 无匹配显示占位提示');
    assert.equal(m4c.calls.listResults.length, m4cCallsBefore,
      'M4c 无匹配不触发列表请求');
    // 清空输入恢复全量目录
    m4cInput().value = '';
    await m4cInput().handlers.input();
    assert.deepEqual(m4c.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 'sess-alpha', 'sess-beta', 'sess-gamma'], 'M4c 清空恢复全量目录');
    // 选择提交进入查询并显示标题
    await m4c.sessionOption('sess-alpha').handlers.mousedown();
    await flush();
    await flush();
    assert.equal(m4c.calls.listResults.at(-1).session_id, 'sess-alpha',
      'M4c 选择提交进入查询');
    assert.equal(m4c.sessionInput().value, 'Alpha 会话',
      'M4c 选择后输入框显示会话标题');
  }
  {
    // M4d 综合分飘黄（20261220）：会话评分/运行评分综合分有值且不满 1
    //（不满分）时以 badge--warning 飘黄底色徽标展示（对齐“跳过”等警示
    // 徽标）；满分 1 保持纯文本
    const m4d = makeFilterVm({
      listRunScores: () => ({ items: [
        { session_id: 's-low', run_id: 'run-low',
          composite: { status: 'value', value: 0.65 },
          last_created_at: '2026-12-20T00:00:00Z' },
        { session_id: 's-mid', run_id: 'run-mid',
          composite: { status: 'value', value: 0.8 },
          last_created_at: '2026-12-20T00:00:00Z' },
        { session_id: 's-high', run_id: 'run-high',
          composite: { status: 'value', value: 0.95 },
          last_created_at: '2026-12-20T00:00:00Z' },
        { session_id: 's-full', run_id: 'run-full',
          composite: { status: 'value', value: 1 },
          last_created_at: '2026-12-20T00:00:00Z' },
      ], next_cursor: null }),
      listSessionScores: () => ({ items: [
        { session_id: 's-session-low', target_service: 'n-agent',
          composite: { status: 'value', value: 0.5, scored_runs: 1, total_runs: 2 },
          human_feedback: [], last_created_at: '2026-12-20T00:00:00Z' },
      ], next_cursor: null }),
    });
    await m4d.api.init(m4d.state('run-scores'));
    await flush();
    await flush();
    const m4dWarningBadges = () => findAll(m4d.root, node => node.tag === 'span'
      && hasClass(node, 'badge--warning')).map(node => node.textContent);
    assert.deepEqual(m4dWarningBadges(), ['0.65', '0.80', '0.95'],
      'M4d 运行综合分不满 1 渲染飘黄警示徽标');
    assert.match(m4d.root.textContent, /1\.00/, 'M4d 满分保持纯文本');
    await m4d.api.init(m4d.state('session-scores'));
    await flush();
    await flush();
    assert.equal(findAll(m4d.root, node => node.tag === 'span'
      && hasClass(node, 'badge--warning')
      && node.textContent === '0.50').length, 1,
      'M4d 会话综合分不满 1 同样渲染警示徽标');
  }
  {
    // M4e 评分筛选（20261220）：会话评分/运行评分提供 全部分数/满分/非满分
    // 下拉；选择进入查询参数、变更重置分页，全部分数不带键；评分明细视图
    // 无该筛选
    const m4e = makeFilterVm({
      listRunScores: () => ({ items: [], next_cursor: null }),
      listSessionScores: () => ({ items: [], next_cursor: null }),
    });
    await m4e.api.init(m4e.state('run-scores'));
    await flush();
    const m4eScoreFilter = () => find(m4e.root,
      node => node.name === 'results_score_filter' && node.handlers.change);
    assert.ok(m4eScoreFilter(), 'M4e 运行评分提供评分筛选下拉');
    assert.equal(m4eScoreFilter().placeholder, '全部分数',
      'M4e 未提交值时 placeholder 显示默认项（空值项）文案');
    const m4eMenu = m4eScoreFilter().parentElement.children
      .find(node => node.attributes && node.attributes.role === 'listbox');
    assert.deepEqual(m4eMenu.children
      .filter(node => node.attributes && node.attributes['data-value'] !== undefined)
      .map(node => node.textContent),
      ['全部分数', '满分', '非满分'], 'M4e 评分筛选三项选项');
    m4eScoreFilter().value = 'not_full';
    await m4eScoreFilter().handlers.change();
    await flush();
    assert.equal(m4e.calls.listRunScores.at(-1).score_filter, 'not_full',
      'M4e 非满分进入查询');
    m4eScoreFilter().value = 'full';
    await m4eScoreFilter().handlers.change();
    await flush();
    assert.equal(m4e.calls.listRunScores.at(-1).score_filter, 'full',
      'M4e 满分进入查询');
    assert.ok(!('cursor' in m4e.calls.listRunScores.at(-1)),
      'M4e 筛选变更重置分页');
    m4eScoreFilter().value = '';
    await m4eScoreFilter().handlers.change();
    await flush();
    assert.ok(!('score_filter' in m4e.calls.listRunScores.at(-1)),
      'M4e 全部分数不带筛选键');
    // 会话评分视图同样具备
    await m4e.api.init(m4e.state('session-scores'));
    await flush();
    const m4eSessionFilter = () => find(m4e.root,
      node => node.name === 'results_score_filter' && node.handlers.change);
    assert.ok(m4eSessionFilter(), 'M4e 会话评分提供评分筛选下拉');
    m4eSessionFilter().value = 'full';
    await m4eSessionFilter().handlers.change();
    await flush();
    assert.equal(m4e.calls.listSessionScores.at(-1).score_filter, 'full',
      'M4e 会话评分满分筛选进入查询');
    // 评分明细视图无评分筛选
    await m4e.api.init(m4e.state('results'));
    await flush();
    assert.equal(find(m4e.root,
      node => node.name === 'results_score_filter' && node.handlers.change),
    undefined, 'M4e 评分明细无评分筛选下拉');
  }

  // -------------------------------------------------------------------------
  {
    const view = makeFilterVm({
      listSessionScores: () => ({ items: [
        { session_id: 'cli-123', target_service: 'n-agent', is_e2e: true },
        { session_id: 'cli-456', target_service: 'n-agent', is_e2e: false },
      ], next_cursor: 'next' }),
    });
    await view.api.init(view.state('session-scores'));
    await flush();
    assert.equal(findAll(view.root, node => hasClassName(node, 'badge')
      && node.textContent === 'E2E').length, 1);
    await view.button('下一页').handlers.click();
    await flush();
    assert.equal(view.calls.listSessionScores.at(-1).cursor, 'next');
    for (const traffic of ['e2e', 'production', '']) {
      const select = find(view.root, node => node.name === 'results_traffic'
        && node.handlers.change);
      select.value = traffic;
      await select.handlers.change();
      await flush();
      assert.deepEqual(view.calls.listSessionScores.at(-1),
        traffic ? { limit: 20, traffic } : { limit: 20 });
    }
    await view.api.init(view.state('run-scores'));
    await flush();
    assert.equal(find(view.root, node => node.name === 'results_traffic'), undefined);
  }

  // M5（会话类型准入）：下拉目录仅收录 evaluation_session_source_allowlist
  // 内来源的会话（线上评估准入同源配置），避免列出无法产生线上评估数据的
  // 会话类型。白名单读取走 getConfig（C 类配置），缺字段/形状非法/请求失败
  // 回落领域默认 dashboard；[]（关闭会话评估）合法，目录仅剩空值项；当前
  // 手选值不在目录时仍兜底保留。标题展示映射保持全量不受影响。
  // -------------------------------------------------------------------------
  const m5Sessions = [
    { id: 's-dash', title: 'D 会话', source: 'dashboard' },
    { id: 's-api', title: 'A 会话', source: 'api' },
  ];
  {
    // M5a 窄白名单：仅 dashboard 来源进入目录
    const m5a = makeFilterVm({
      listSessions: async () => m5Sessions,
      getConfig: async () => ({ config: { evaluation_session_source_allowlist: ['dashboard'] },
        version: 2, updated_at: '', updated_by: '' }),
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m5a.api.init(m5a.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m5a.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 's-dash'], 'M5a 窄白名单下目录仅 dashboard 来源');
    assert.ok(m5a.calls.getConfig.length === 1, 'M5a 白名单读取一次并缓存');
    await m5a.api.refresh(m5a.state('results'));
    await flush();
    assert.equal(m5a.calls.getConfig.length, 1, 'M5a 缓存生效：重绘不重复读取白名单');
  }
  {
    // M5b 宽白名单：dashboard 与 api 均进入目录
    const m5b = makeFilterVm({
      listSessions: async () => m5Sessions,
      getConfig: async () => ({ config: { evaluation_session_source_allowlist: ['dashboard', 'api'] },
        version: 2, updated_at: '', updated_by: '' }),
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m5b.api.init(m5b.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m5b.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 's-dash', 's-api'], 'M5b 宽白名单下目录含全部准入来源');
  }
  {
    // M5c 空白名单（关闭会话评估）：目录仅空值项，当前手选值仍兜底保留
    const m5c = makeFilterVm({
      search: '?session_id=s-dash',
      listSessions: async () => m5Sessions,
      getConfig: async () => ({ config: { evaluation_session_source_allowlist: [] },
        version: 2, updated_at: '', updated_by: '' }),
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m5c.api.init(m5c.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m5c.sessionMenu().children.map(node => node.attributes['data-value']),
      [''], 'M5c 空白名单目录仅空值项');
    assert.equal(m5c.sessionInput().value, 's-dash', 'M5c 预填值不被空白名单丢弃');
  }
  {
    // M5d 配置读取失败/无 getConfig/字段缺失：均回落领域默认 dashboard
    const m5dFail = makeFilterVm({
      listSessions: async () => m5Sessions,
      getConfig: async () => { throw new Error('config-boom'); },
      listResults: () => ({ items: [], next_cursor: null }),
    });
    await m5dFail.api.init(m5dFail.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m5dFail.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 's-dash'], 'M5d 配置请求失败回落 dashboard 默认');
    const m5dNoApi = makeFilterVm({
      listSessions: async () => m5Sessions,
      listResults: () => ({ items: [], next_cursor: null }),
    });
    delete m5dNoApi.api.getConfig;
    await m5dNoApi.api.init(m5dNoApi.state('results'));
    await flush();
    await flush();
    assert.deepEqual(m5dNoApi.sessionMenu().children.map(node => node.attributes['data-value']),
      ['', 's-dash'], 'M5d 无 getConfig 最小 api 面回落 dashboard 默认');
  }

  // -------------------------------------------------------------------------
  // Part K（plan-261124 T4）：会话评分视图「评估配置」弹窗 + 概览页
  // 会话类型白名单复选框。两入口共用 SESSION_EVAL_SOURCE_OPTIONS；
  // K1 按钮视图门控；K2 弹窗渲染（12 复选框/resolved 默认/两列/共享
  // modal 类/底部右对齐/显式字号）；K3 保存载荷 + onSaved 重绘；
  // K4 取消/ESC 不发 PATCH；K5 version=0；K6 GET 失败不渲染；
  // K7 非法形状禁止保存；K8 保存中重复 submit 互斥；K9 失败保留草稿；
  // K10 409 禁止旧版本重提 + 重新打开核对新版本；K11 概览页两入口
  // 共用选项 + 未修改字段不进 patch + 清空显式 []；K12 切页过期防护；
  // K13 概览页非法形状警示 + 禁保存（不静默回落 []）。
  // -------------------------------------------------------------------------
  const EXPECTED_SOURCE_ORDER = ['dashboard', 'api', 'cli', 'feishu', 'dingtalk',
    'wecom', 'acp', 'schedule', 'curator', 'task', 'delegation', 'experiment'];
  const configSaveCalls = [];
  let configSaveBehavior = 'ok';
  let configSaveResolve = null;
  const realKPatchConfig = api.patchConfig;
  const realKGetConfig = api.getConfig;
  api.patchConfig = async payload => {
    calls.push(['patchConfig']);
    configSaveCalls.push(payload);
    if (configSaveBehavior === 'conflict') throw new Error('conflict');
    if (configSaveBehavior === 'error') throw new Error('request_failed');
    if (configSaveBehavior === 'pending') {
      return new Promise(resolve => { configSaveResolve = resolve; });
    }
    return { config: payload.patch, version: 99, overridden_fields: [], updated_at: '', updated_by: 'n-agent' };
  };
  const kModalForm = () => find(body, node => node.tag === 'form');
  const kCheckboxValues = formEl => findAll(formEl,
    node => node.tag === 'input' && node.type === 'checkbox').map(node => node.value);
  const kCheckboxes = formEl => findAll(formEl,
    node => node.tag === 'input' && node.type === 'checkbox');
  const kCheck = (formEl, value, checked) => {
    const input = kCheckboxes(formEl).find(node => node.value === value);
    assert.ok(input, 'K 前置：存在值 ' + value + ' 的复选框');
    input.checked = checked;
  };
  const kSubmit = async formEl => { await formEl.handlers.submit({ preventDefault() {} }); };
  const kCloseModal = () => {
    const closeBtn = find(body, node => node.textContent === '×' && node.handlers.click);
    if (closeBtn) closeBtn.handlers.click();
  };
  // 显式字号合同：空名单警示（error-state）与说明文字（evaluations-note）
  // 的字号必须在共享类显式声明 token（P094 同类约束）
  const kCss = fs.readFileSync('app/interfaces/http/static/styles.css', 'utf8');
  assert.match(kCss, /\.empty-state,\s*\.loading-state,\s*\.error-state\s*\{[^}]*font-size:\s*var\(--font-size-sm/,
    'error-state 共享类必须显式声明辅助字号 token');
  assert.match(kCss, /\.evaluations-note\s*\{[^}]*font-size:\s*var\(--font-size-sm/,
    'evaluations-note 共享类必须显式声明辅助字号 token');

  // K1) 按钮只在 session-scores 视图出现（renderResults 多视图共享）
  sessionScoresPage = { items: [sessionRow('k1.session.metric')], next_cursor: null };
  await moduleApi.refresh(state('session-scores'));
  await flush();
  const kConfigButton = findButton('评估配置');
  assert.ok(kConfigButton, 'session-scores 头部操作区挂「评估配置」按钮');
  await moduleApi.refresh(state('results'));
  await flush();
  assert.equal(findButton('评估配置'), undefined, '评分明细视图不渲染评估配置按钮');
  await moduleApi.refresh(state('run-scores'));
  await flush();
  assert.equal(findButton('评估配置'), undefined, '运行评分视图不渲染评估配置按钮');

  // K2) 打开弹窗：先 GET 最新配置；12 个复选框（枚举序）、dashboard
  // 勾选（resolved 默认，config 缺失该字段时回落）、两列排布、共享
  // modal 类、底部右对齐 actions
  await moduleApi.refresh(state('session-scores'));
  await flush();
  calls.length = 0;
  await findButton('评估配置').handlers.click();
  await flush();
  assert.ok(calls.some(c => c[0] === 'getConfig'), '打开弹窗先 GET 最新配置');
  let kForm = kModalForm();
  assert.ok(kForm, '评估配置弹窗已打开');
  const kBackdrop = find(body, node => hasClassName(node, 'modal-backdrop'));
  assert.ok(find(kBackdrop, node => hasClassName(node, 'modal-dialog')), '共享 modal-dialog 帧');
  assert.ok(find(kBackdrop, node => hasClassName(node, 'providers-form')), '共享 providers-form 表单');
  assert.match(kBackdrop.textContent, /评估配置/, '弹窗标题为评估配置');
  assert.deepEqual(kCheckboxValues(kForm), EXPECTED_SOURCE_ORDER,
    '12 个复选框按 SessionSource 枚举序渲染');
  assert.equal(kCheckboxValues(kForm).length, 12);
  const kChecked = kCheckboxes(kForm).filter(node => node.checked).map(node => node.value);
  assert.deepEqual(kChecked, ['dashboard'], 'resolved 默认仅 dashboard 勾选');
  const kGroup = find(kForm, node => node.getAttribute('aria-label') === '会话类型白名单');
  assert.ok(kGroup, '复选框组带 aria-label');
  assert.match(String(kGroup.getAttribute('style')), /grid-template-columns/,
    '两列排布经内联 grid style');
  assert.match(String(kGroup.getAttribute('style')), /repeat\(2/,
    '两列排布为 repeat(2, ...)');
  assert.ok(find(kForm, node => hasClassName(node, 'providers-form__actions')),
    '底部操作区复用共享右对齐类');
  assert.match(kForm.textContent, /勾选允许进入线上评估的会话类型/, '弹窗含说明文案');
  // 复选框组内 label 文本复用带显式字号的共享类
  assert.ok(find(kGroup, node => hasClassName(node, 'evaluations-filter__label')),
    '复选框标签复用显式字号共享类');
  // 对齐合同：全局 label 为 flex-direction:column，复选框项必须显式覆盖为
  // 行内水平对齐，防止 checkbox 与选项文本上下堆叠错位
  const kItemLabels = findAll(kGroup, node => node.tag === 'label');
  assert.equal(kItemLabels.length, 12, '复选框组渲染 12 个 label 项');
  assert.ok(kItemLabels.every(node => hasClassName(node, 'evaluations-checkbox-label')),
    '每个复选框 label 挂 evaluations-checkbox-label 对齐类');
  assert.match(kCss, /\.providers-form\s+\.evaluations-checkbox-label\s*\{[^}]*flex-direction:\s*row[^}]*align-items:\s*center/,
    'evaluations-checkbox-label 必须声明 row 方向 + align-items:center，且特异性覆盖 .providers-form label');
  // 顺序合同：名称 span 在左、checkbox input 在右；点击 label 文本仍可切换
  assert.ok(kItemLabels.every((node) => {
    const kids = node.children;
    return kids.length === 2
      && kids[0].tag === 'span' && hasClassName(kids[0], 'evaluations-filter__label')
      && kids[1].tag === 'input' && kids[1].type === 'checkbox';
  }), '每个复选框项必须按「名称 span -> checkbox input」顺序渲染');
  // 垂直对齐合同：名称撑满、checkbox 固定不伸缩且覆盖全局 input width:100%，
  // grid 等宽两列下名称左缘与 checkbox 右缘各自成垂直线
  assert.match(kCss, /\.evaluations-checkbox-label\s*>\s*\.evaluations-filter__label\s*\{[^}]*flex:\s*1\s+1\s+auto/,
    '复选框名称 span 必须 flex:1 1 auto 撑满剩余宽度');
  assert.match(kCss, /\.evaluations-checkbox-label\s*>\s*input\[type="checkbox"\]\s*\{[^}]*flex:\s*0\s+0\s+auto[^}]*width:\s*auto/,
    'checkbox 必须固定不伸缩且 width:auto 覆盖全局 input width:100%');

  // K3) 保存：发出 patchConfig({patch:{...allowlist}, expected_version})，
  // 成功后关弹窗 + alertMessage + onSaved 重绘当前视图；白名单缓存随保存
  // 失效，重绘回填重新 GET 配置
  kCheck(kForm, 'cli', true);
  const kGetConfigBeforeSave = calls.filter(c => c[0] === 'getConfig').length;
  await kSubmit(kForm);
  assert.deepEqual(JSON.parse(JSON.stringify(configSaveCalls.at(-1))),
    { patch: { evaluation_session_source_allowlist: ['dashboard', 'cli'] }, expected_version: 3 },
    '保存载荷为勾选数组 + expected_version');
  assert.equal(kModalForm(), undefined, '保存成功后弹窗关闭');
  assert.match(alerts.join('\n'), /评估配置已保存/);
  await flush();
  assert.match(root.textContent, /k1\.session\.metric/, 'onSaved 重绘会话评分视图');
  assert.ok(findButton('评估配置'), '重绘后入口按钮仍在');
  assert.ok(calls.filter(c => c[0] === 'getConfig').length > kGetConfigBeforeSave,
    'K3 保存成功后白名单缓存失效：重绘回填重新 GET 配置');

  // K4) 取消与 ESC（全局 ESC 走 .modal-close 同一关闭路径）不发 PATCH
  configSaveCalls.length = 0;
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  findButton('取消', kForm).handlers.click();
  assert.equal(kModalForm(), undefined, '取消关闭弹窗');
  assert.equal(configSaveCalls.length, 0, '取消不发 PATCH');
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  find(kForm, node => node.textContent === '×' && node.handlers.click).handlers.click();
  assert.equal(kModalForm(), undefined, 'ESC 等价关闭路径（modal-close）关闭弹窗');
  assert.equal(configSaveCalls.length, 0, 'ESC 关闭不发 PATCH');

  // K5) version=0（无 DB 行）合法：expected_version 提交 0
  api.getConfig = async () => ({
    config: { evaluation_session_source_allowlist: ['dashboard'] }, version: 0,
  });
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  await kSubmit(kForm);
  assert.equal(configSaveCalls.at(-1).expected_version, 0, 'version=0 合法提交');
  assert.equal(kModalForm(), undefined, 'version=0 保存成功关弹窗');

  // K6) GET 失败：alertMessage 提示且不渲染弹窗
  configSaveCalls.length = 0;
  alerts.length = 0;
  api.getConfig = async () => { throw new Error('request_failed'); };
  await findButton('评估配置').handlers.click();
  await flush();
  assert.match(alerts.join('\n'), /评估配置加载失败/, 'GET 失败给出提示');
  assert.equal(kModalForm(), undefined, 'GET 失败不渲染弹窗');
  assert.equal(configSaveCalls.length, 0, 'GET 失败不触发保存');

  // K7) 非法形状（非字符串数组）禁止保存：弹窗警示、无保存按钮
  api.getConfig = async () => ({
    config: { evaluation_session_source_allowlist: 'dashboard' }, version: 3,
  });
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  assert.ok(kForm, '非法形状仍渲染弹窗供用户感知');
  assert.match(kForm.textContent, /配置数据形状非法，禁止保存/, '非法形状警示文案');
  assert.equal(find(kForm, node => node.type === 'submit'), undefined,
    '非法形状不渲染保存按钮');
  assert.equal(configSaveCalls.length, 0);
  kCloseModal();

  // K8) 保存中重复 submit 互斥：按钮禁用 + saving 锁只发一次 PATCH
  api.getConfig = realKGetConfig;
  configSaveBehavior = 'pending';
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  kCheck(kForm, 'api', true);
  const kSaveBtn = find(kForm, node => node.type === 'submit');
  // pending 行为下 submit handler 停挂在 patchConfig：不 await（等待完成
  // 会挂起整个 harness），同步阶段已推进 saving 锁与禁用态
  kForm.handlers.submit({ preventDefault() {} });
  assert.equal(configSaveCalls.length, 1, '首次 submit 发出 PATCH');
  assert.equal(kSaveBtn.disabled, true, '保存期间保存按钮禁用');
  await kForm.handlers.submit({ preventDefault() {} });
  assert.equal(configSaveCalls.length, 1, '保存中重复 submit 不重复发 PATCH');
  configSaveResolve({ config: {}, version: 4, overridden_fields: [] });
  await flush();
  assert.equal(kModalForm(), undefined, '挂起保存完成后关弹窗');
  configSaveBehavior = 'ok';

  // K9) 保存失败：弹窗保留、草稿保留，恢复后可再次提交
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  kCheck(kForm, 'dashboard', false);
  kCheck(kForm, 'cli', true);
  configSaveBehavior = 'error';
  await kSubmit(kForm);
  assert.ok(kModalForm(), '保存失败弹窗保留');
  assert.match(kModalForm().textContent, /保存失败：request_failed/, '失败提示文案');
  const kDraft = kCheckboxes(kModalForm()).filter(node => node.checked).map(node => node.value);
  assert.deepEqual(kDraft, ['cli'], '失败后复选框草稿保留');
  configSaveBehavior = 'ok';
  await kSubmit(kModalForm());
  assert.deepEqual(JSON.parse(JSON.stringify(configSaveCalls.at(-1))),
    { patch: { evaluation_session_source_allowlist: ['cli'] }, expected_version: 3 },
    '恢复后按草稿再次提交');
  assert.equal(kModalForm(), undefined, '重提成功关弹窗');

  // K10) 409 冲突：提示重新打开核对、保存按钮禁用、旧快照禁止重提；
  // 重新打开读取（同版本）后才允许提交
  configSaveCalls.length = 0;
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  kCheck(kForm, 'cli', true);
  configSaveBehavior = 'conflict';
  await kSubmit(kForm);
  assert.match(kModalForm().textContent, /配置已被他人修改，请关闭后重新打开核对/,
    '409 冲突文案');
  assert.equal(find(kModalForm(), node => node.type === 'submit').disabled, true,
    '409 后保存按钮禁用（旧快照锁死）');
  await kSubmit(kModalForm());
  assert.equal(configSaveCalls.length, 1, '409 后旧版本重提不再发 PATCH');
  configSaveBehavior = 'ok';
  findButton('取消', kModalForm()).handlers.click();
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  assert.equal(find(kForm, node => node.type === 'submit').disabled, false,
    '重新打开（读取新快照）后保存恢复可用');
  kCheck(kForm, 'cli', true);
  await kSubmit(kForm);
  assert.equal(configSaveCalls.length, 2, '重新打开后可提交');
  assert.equal(kModalForm(), undefined, '重新提交成功关弹窗');

  // K11) 概览页「修订配置」追加会话类型白名单：同一选项数组、未修改
  // 字段不进 patch、清空显式提交 []
  api.getConfig = async () => ({
    config: {
      evaluation_enabled: true,
      evaluation_session_source_allowlist: ['dashboard'],
    },
    version: 5, updated_at: '', updated_by: 'n-agent',
  });
  await moduleApi.refresh(state('overview'));
  await flush();
  await findButton('修订配置').handlers.click();
  await flush();
  kForm = kModalForm();
  assert.deepEqual(kCheckboxValues(kForm), EXPECTED_SOURCE_ORDER,
    '概览页复用同一选项数组（12 个复选框，枚举序）');
  // 未修改：勾选集与打开时一致 -> patch 不含 allowlist
  kCheck(kForm, 'dashboard', true);
  find(kForm, node => node.name === 'evaluation_enabled').value = 'false';
  await kSubmit(kForm);
  assert.equal(configSaveCalls.at(-1).patch.evaluation_enabled, false);
  assert.equal(configSaveCalls.at(-1).patch.evaluation_session_source_allowlist, undefined,
    '白名单未修改不进入 patch');
  assert.equal(configSaveCalls.at(-1).expected_version, 5);
  // 清空：显式提交 []（非省略）
  await moduleApi.refresh(state('overview'));
  await flush();
  await findButton('修订配置').handlers.click();
  await flush();
  kForm = kModalForm();
  kCheck(kForm, 'dashboard', false);
  await kSubmit(kForm);
  assert.deepEqual(JSON.parse(JSON.stringify(configSaveCalls.at(-1))),
    { patch: { evaluation_session_source_allowlist: [] }, expected_version: 5 },
    '清空白名单显式提交 []');
  // 勾选后又还原：不产生 patch（弹窗直接关闭，零 PATCH）
  await moduleApi.refresh(state('overview'));
  await flush();
  await findButton('修订配置').handlers.click();
  await flush();
  kForm = kModalForm();
  kCheck(kForm, 'dashboard', false);
  kCheck(kForm, 'dashboard', true);
  const kCallsBeforeRestore = configSaveCalls.length;
  await kSubmit(kForm);
  assert.equal(configSaveCalls.length, kCallsBeforeRestore,
    '勾选集还原后零 PATCH');
  assert.equal(kModalForm(), undefined, '无变更提交直接关弹窗');
  kCloseModal();
  api.getConfig = realKGetConfig;

  // K12) 切页过期防护：GET 迟到时已切页 -> 不弹过期 Modal；
  // 保存回调迟到时已切页 -> 不 alert、不重绘旧视图
  const kStaleGetResolvers = [];
  api.getConfig = () => new Promise(resolve => kStaleGetResolvers.push(resolve));
  sessionScoresPage = { items: [sessionRow('k12.session.metric')], next_cursor: null };
  await moduleApi.refresh(state('session-scores'));
  await flush();
  // 目录回填可能因前序保存失效缓存而挂起一次 GET；记录基线后仅断言
  // 弹窗打开新增一次挂起
  const kPendingAfterFill = kStaleGetResolvers.length;
  // click() 返回弹窗打开 Promise（内部 await GET）：GET 桩挂起时不得
  // await（等待会挂起整个 harness），打开流程由后续 flush 推进
  findButton('评估配置').handlers.click();
  await flush();
  assert.equal(kStaleGetResolvers.length, kPendingAfterFill + 1, 'GET 已挂起');
  await moduleApi.refresh(state('datasets'));
  await flush();
  kStaleGetResolvers[0]({
    config: { evaluation_session_source_allowlist: ['dashboard'] }, version: 3,
  });
  await flush();
  assert.equal(kModalForm(), undefined, '切页后迟到的 GET 不弹过期 Modal');
  api.getConfig = realKGetConfig;
  alerts.length = 0;
  await moduleApi.refresh(state('session-scores'));
  await flush();
  await findButton('评估配置').handlers.click();
  await flush();
  kForm = kModalForm();
  configSaveBehavior = 'pending';
  // pending 保存不 await（handler 停挂在 patchConfig，等待会挂起 harness）
  kForm.handlers.submit({ preventDefault() {} });
  await moduleApi.refresh(state('datasets'));
  await flush();
  configSaveResolve({ config: {}, version: 4, overridden_fields: [] });
  await flush();
  assert.doesNotMatch(alerts.join('\n'), /评估配置已保存/,
    '切页后保存成功不再弹提示');
  assert.doesNotMatch(root.textContent, /k12\.session\.metric/,
    '切页后保存回调不重绘旧视图');
  configSaveBehavior = 'ok';
  await flush();
  api.patchConfig = realKPatchConfig;
  api.getConfig = realKGetConfig;

  // K13) 概览页「修订配置」非法形状（非字符串数组）：警示文案 + 不渲染
  // 保存按钮，复选框组不静默回落 []（对齐 session 弹窗 K7 行为）
  configSaveCalls.length = 0;
  api.getConfig = async () => ({
    config: {
      evaluation_enabled: true,
      evaluation_session_source_allowlist: 'dashboard',
    },
    version: 6, updated_at: '', updated_by: 'n-agent',
  });
  await moduleApi.refresh(state('overview'));
  await flush();
  await findButton('修订配置').handlers.click();
  await flush();
  kForm = kModalForm();
  assert.ok(kForm, '非法形状仍渲染弹窗供用户感知');
  assert.match(kForm.textContent, /配置数据形状非法，禁止保存/, '概览页非法形状警示文案');
  assert.equal(find(kForm, node => node.type === 'submit'), undefined,
    '非法形状不渲染保存按钮');
  assert.equal(kCheckboxValues(kForm).length, 0, '非法形状不静默回落复选框组');
  assert.equal(configSaveCalls.length, 0, '非法形状不触发保存');
  kCloseModal();
  api.getConfig = realKGetConfig;

  // -------------------------------------------------------------------------
  // Part L（plan-261213 T4）：evaluation.js execution-detail 视图分流。
  // L0 主上下文深链冒烟：/evaluations/executions/{id} 渲染详情页而非列表。
  // L1 status 门禁（失败重试取原 ID/禁用提示/无控制器提示/无 ID 回列表）。
  // L2 路径解析合同（无效段零请求+返回列表；创建/行按钮同一编码路径；
  //    search/hash 下工作台收到解码原值；management-api 请求路径合同）。
  // L3 并发与轮询竞态（同 ID 重入去重/A 迟到成功或失败不污染 B/弹窗离场
  //    取消旧定时器/实验弹窗关闭后详情继续更新）。
  // L4 导航 + app.js 三链路（首次 init/请求未决 activate/完成后 refresh）。
  // L5 发起实验数据集行入口：失败重试与 request_key、成功
  //    push 一次且挂起详情 GET 时创建弹窗已移除、翻页详情与历史往返。
  // L6 详情 URL 冷启动（正常/404）无补造历史 + 返回列表单次无 cursor 首页。
  // 独立场景使用新 vm（T3 断链：isConnected 根比较 body、schedule/
  // cancelTimer 句柄计时桩、点击时读 navigation），每组结束 deactivate、
  // 清空计时器并还原桩。点击/导航不返回 Promise 时用 setImmediate 轮询，
  // 限定轮次超时报错，不等待故意挂起的 GET。
  // -------------------------------------------------------------------------
  const waitForL = async (predicate, label) => {
    for (let i = 0; i < 100; i++) {
      const hit = predicate();
      if (hit) return hit;
      await flush();
    }
    throw new Error('Part L 轮询超时: ' + label);
  };

  // 执行详情独立 vm 工厂：真实 evaluation-executions.js -> evaluation.js
  // 装载顺序；api 实现统一记录调用序（对象参数 JSON 归一到宿主 realm）；
  // navigation 桩记录 navigatePath（断链：返回按钮点击时才读取）。
  const makeExecDetailVm = (scenario) => {
    const sc = scenario || {};
    const lRoot = new Element();
    const lBody = new Element();
    const lTimers = [];
    let lTimerId = 0;
    const schedule = (fn, ms) => {
      const handle = ++lTimerId;
      lTimers.push(Object.assign(fn, { handle }));
      return handle;
    };
    const cancelTimer = handle => {
      const index = lTimers.findIndex(fn => fn.handle === handle);
      if (index >= 0) lTimers.splice(index, 1);
    };
    const lCalls = [];
    const navigations = [];
    const lLocation = { pathname: sc.pathname || '/evaluations/executions', search: '', hash: '' };
    const impls = Object.assign({
      status: () => ({ enabled: true }),
      getExecution: id => ({ execution_id: id, phase: 'completed' }),
      listExecutions: () => ({ items: [], next_cursor: null }),
      listDatasets: () => ({ items: [] }),
      getDataset: (id, version) => ({ dataset_id: id, dataset_version: version, cases: [] }),
      getExecutionCapabilities: () => ({ ready: true, judge_ready: true, self_judge: true,
        judge_model: 'current-model',
        definitions: [{ definition_id: 'agent.answer_correctness', definition_version: 'v2',
          metric_name: 'agent.answer_correctness', judge_model: 'current-model', executable: true }] }),
      preflightExecution: () => ({ runnable: true, blocked: [], selected_case_ids: ['c-1'],
        item_count: 1, judge_calls: 1 }),
      createExecution: () => ({ execution_id: 'ex-created', phase: 'queued' }),
    }, sc.api || {});
    const lApi = {};
    Object.keys(impls).forEach((key) => {
      lApi[key] = (...args) => {
        lCalls.push([key, ...args.map(a => (a && typeof a === 'object')
          ? JSON.parse(JSON.stringify(a)) : a)]);
        return impls[key](...args);
      };
    });
    const lContext = {
      Node: Element,
      document: {
        getElementById: () => lRoot,
        createElement: tag => new Element(tag),
        createTextNode: text => ({ textContent: String(text), children: [] }),
        body: lBody,
      },
      location: lLocation,
      setTimeout: schedule,
      clearTimeout: cancelTimer,
      NAGENT: {
        api: { evaluations: lApi },
        navigation: sc.navigation || { navigatePath: path => { navigations.push(path); } },
      },
    };
    lContext.window = lContext;
    // noNavigation 场景删除导航桩：实验详情入口在无 navigation 时不得抛错
    //（navigateToPath/goToExperiment 延迟读取守卫；传 null 会回落到桩，故删除）
    if (sc.noNavigation) delete lContext.NAGENT.navigation;
    // 执行控制器在 evaluation.js 模块加载时即 createController，须先加载；
    // noExecutions 场景省略控制器装载，验证控制器缺失时的显式不可用文案
    if (!sc.noExecutions) {
      vm.runInNewContext(
        fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'), lContext);
    }
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), lContext);
    return {
      root: lRoot, body: lBody, calls: lCalls, navigations: navigations, timers: lTimers,
      location: lLocation, api: lApi, module: lContext.NAGENT.evaluations,
      state: view => ({ activeTab: 'evaluations-' + view, route: { scope: view } }),
    };
  };

  // 导航 + app.js 全链路 vm 工厂：management-navigation.js -> 执行控制器 ->
  // evaluation.js -> app.js；readyState complete 让 start 自动运行一次。
  // 提供可变 location/history 桩（pushState 同步 URL 与栈指针并截断前进
  // 分支；后退/前进仅移动指针、同步 location 并派发真实 popstate 监听器）。
  const makeNavEnv = (startPath, apiOverrides) => {
    const envRoot = new Element();
    const envBody = new Element();
    const envTimers = [];
    let envTimerId = 0;
    const schedule = (fn, ms) => {
      const handle = ++envTimerId;
      envTimers.push(Object.assign(fn, { handle }));
      return handle;
    };
    const cancelTimer = handle => {
      const index = envTimers.findIndex(fn => fn.handle === handle);
      if (index >= 0) envTimers.splice(index, 1);
    };
    const envCalls = [];
    const pushCount = { value: 0 };
    const entries = [startPath];
    let stackIndex = 0;
    const listeners = {};
    const addListener = (name, fn) => {
      (listeners[name] = listeners[name] || []).push(fn);
    };
    const ORIGIN = 'http://nagent.local';
    const location = {
      pathname: startPath, search: '', hash: '',
      get href() { return ORIGIN + this.pathname + this.search + this.hash; },
      get protocol() { return 'http:'; },
      get host() { return 'nagent.local'; },
    };
    const syncLocation = (url) => {
      const target = new URL(url, ORIGIN + '/');
      location.pathname = target.pathname;
      location.search = target.search;
      location.hash = target.hash;
    };
    const history = {
      get length() { return entries.length; },
      pushState(_state, _title, url) {
        entries.length = stackIndex + 1;
        entries.push(url);
        stackIndex = entries.length - 1;
        syncLocation(url);
        pushCount.value += 1;
      },
      back() {
        if (stackIndex <= 0) return;
        stackIndex -= 1;
        syncLocation(entries[stackIndex]);
        (listeners.popstate || []).slice().forEach(fn => fn());
      },
      forward() {
        if (stackIndex >= entries.length - 1) return;
        stackIndex += 1;
        syncLocation(entries[stackIndex]);
        (listeners.popstate || []).slice().forEach(fn => fn());
      },
    };
    const topnavRenders = [];
    const impls = Object.assign({
      status: () => ({ enabled: true }),
      getExecution: id => ({ execution_id: id, phase: 'completed' }),
      listExecutions: () => ({ items: [], next_cursor: null }),
      listDatasets: () => ({ items: [] }),
      getDataset: (id, version) => ({ dataset_id: id, dataset_version: version, cases: [] }),
      getExecutionCapabilities: () => ({ ready: true, judge_ready: true, self_judge: true,
        judge_model: 'current-model',
        definitions: [{ definition_id: 'agent.answer_correctness', definition_version: 'v2',
          metric_name: 'agent.answer_correctness', judge_model: 'current-model', executable: true }] }),
      preflightExecution: () => ({ runnable: true, blocked: [], selected_case_ids: ['c-1'],
        item_count: 1, judge_calls: 1 }),
      createExecution: () => ({ execution_id: 'ex-nav', phase: 'queued' }),
    }, apiOverrides || {});
    const envApi = {};
    Object.keys(impls).forEach((key) => {
      envApi[key] = (...args) => {
        envCalls.push([key, ...args.map(a => (a && typeof a === 'object')
          ? JSON.parse(JSON.stringify(a)) : a)]);
        return impls[key](...args);
      };
    });
    const envContext = {
      Node: Element,
      URL,
      URLSearchParams,
      location,
      history,
      setTimeout: schedule,
      clearTimeout: cancelTimer,
      localStorage: { getItem: () => null, setItem: () => {} },
      document: {
        readyState: 'complete',
        getElementById: id => (id === 'tab-evaluations')
          ? envRoot
          : (id === 'topnav-mount' ? new Element('div') : null),
        createElement: tag => new Element(tag),
        createTextNode: text => ({ textContent: String(text), children: [] }),
        body: envBody,
        querySelector: () => null,
        querySelectorAll: () => [],
        addEventListener: addListener,
      },
      addEventListener: addListener,
      NAGENT: {
        api: { evaluations: envApi },
        topnav: {
          render: (mount, options) => topnavRenders.push({
            activeTab: options.activeTab,
            items: JSON.parse(JSON.stringify(options.items)),
          }),
          destroy: () => {},
        },
      },
    };
    envContext.window = envContext;
    connectedBody = envBody;
    envBody.appendChild(envRoot);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/management-navigation.js', 'utf8'), envContext);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'), envContext);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/evaluation.js', 'utf8'), envContext);
    vm.runInNewContext(
      fs.readFileSync('app/interfaces/http/static/app.js', 'utf8'), envContext);
    return {
      root: envRoot, body: envBody, calls: envCalls, timers: envTimers,
      location, history, pushCount, entries, topnav: topnavRenders,
      nav: envContext.NAGENT.navigation, module: envContext.NAGENT.evaluations,
    };
  };

  // T3-N) 实验详情独立 vm 边界与并发（spec-270102）。
  // N1 无 navigation/无执行控制器；N2 列表非法 ID 行渲染与编码路径；
  // N3 status 门禁与空消息错误；N4 同 ID 重入去重与 A/B 竞态；
  // N5 返回列表后迟到响应不改写；N6 断开连接守卫。
  {
    const savedT3 = { connected: connectedBody };
    try {
      // N1) noNavigation + noExecutions：行点击/返回点击不抛错不发请求
      {
        const v1 = makeExecDetailVm({
          pathname: '/evaluations/experiments',
          noNavigation: true, noExecutions: true,
          api: {
            listExperiments: () => ({ items: [experimentDetailFor('exp-1', 'ds', 'v1').experiment], next_cursor: null }),
            getExperiment: id => experimentDetailFor(id, 'ds', 'v1'),
          },
        });
        connectedBody = v1.body;
        v1.body.appendChild(v1.root);
        try {
          await v1.module.activate(v1.state('experiments'));
          const rowBtn = find(v1.root, n => n.tag === 'button' && n.textContent === '实验详情' && n.handlers.click);
          assert.ok(rowBtn, 'N1 列表行提供详情按钮');
          rowBtn.handlers.click();
          await flush();
          assert.ok(!v1.calls.some(c => c[0] === 'getExperiment'), 'N1 行点击不发详情请求');
          v1.location.pathname = '/evaluations/experiments/exp-1';
          await v1.module.activate(v1.state('experiments'));
          assert.ok(v1.root.textContent.includes('实验详情'), 'N1 详情正文渲染');
          const backBtn = find(v1.root, n => n.tag === 'button' && n.textContent === '返回列表' && n.handlers.click);
          assert.ok(backBtn, 'N1 详情页返回按钮');
          backBtn.handlers.click();
          await flush();
          v1.location.pathname = '/evaluations/experiments/%2E';
          await v1.module.activate(v1.state('experiments'));
          assert.match(v1.root.textContent, /实验详情路径无效/, 'N1 无效段路径错误');
          find(v1.root, n => n.tag === 'button' && n.textContent === '返回列表' && n.handlers.click).handlers.click();
          await flush();
          assert.ok(!v1.calls.some(c => c[0] === 'getExecution'), 'N1 不触碰执行接口');
          assert.equal(v1.timers.length, 0, 'N1 无计时器');
        } finally {
          v1.module.deactivate();
        }
      }

      // N2) 列表混入非法 ID：仅合法 ID 行提供入口；capabilities 与带空格 ID
      // 按普通 ID 编码导航并还原解码原值
      {
        const rowOf = id => ({ experiment_id: id, dataset_id: 'ds', dataset_version: 'v1', mode: 'replay', status: 'completed', created_at: '' });
        const v2 = makeExecDetailVm({
          pathname: '/evaluations/experiments',
          api: {
            listExperiments: () => ({ items: [
              rowOf(null), rowOf(42), rowOf('   '), rowOf('a/b'), rowOf('.'),
              rowOf('..'), rowOf('\uD800'), rowOf('exp-ok'), rowOf(' pad '),
            ], next_cursor: null }),
            getExperiment: id => experimentDetailFor(id, 'ds', 'v1'),
          },
        });
        connectedBody = v2.body;
        v2.body.appendChild(v2.root);
        try {
          await v2.module.activate(v2.state('experiments'));
          const detailButtons = findAll(v2.root, n => n.tag === 'button' && n.textContent === '实验详情' && n.handlers.click);
          assert.equal(detailButtons.length, 2, 'N2 仅合法 ID 行提供详情按钮');
          const resultLinks = findAll(v2.root, n => n.tag === 'a'
            && typeof n.href === 'string'
            && n.href.indexOf('/evaluations/experiment-results?experiment_id=') === 0);
          assert.equal(resultLinks.length, 2, 'N2 仅合法 ID 行提供评分明细链接');
          assert.ok(v2.root.textContent.includes('pad'), 'N2 非法 ID 行文本仍渲染');
          assert.ok(!v2.root.textContent.includes('undefined'), 'N2 无 undefined 文本');
          assert.equal(v2.calls.filter(c => c[0] === 'getExperiment').length, 0, 'N2 列表零详情请求');
          // 带首尾空格 ID：编码导航 -> 解码原值入参
          const padBtn = findAll(v2.root, n => n.tag === 'button' && n.textContent === '实验详情' && n.handlers.click)
            .at(-1);
          padBtn.handlers.click();
          assert.deepEqual(v2.navigations, ['/evaluations/experiments/%20pad%20'], 'N2 空格 ID 编码导航');
          v2.location.pathname = '/evaluations/experiments/%20pad%20';
          await v2.module.activate(v2.state('experiments'));
          await flush();
          assert.ok(v2.calls.some(c => c[0] === 'getExperiment' && c[1] === ' pad '), 'N2 解码入参原值');
          // capabilities 同名段无保留拒绝：按普通 ID 导航与查询
          v2.navigations.length = 0;
          v2.location.pathname = '/evaluations/experiments';
          await v2.module.refresh(v2.state('experiments'));
          const capsRow = findAll(v2.root, n => n.tag === 'button' && n.textContent === '实验详情' && n.handlers.click);
          assert.equal(capsRow.length, 2, 'N2 capabilities 不在列表场景先复位');
        } finally {
          v2.module.deactivate();
        }
        // capabilities 深链：直接以该段激活详情
        {
          v2.location.pathname = '/evaluations/experiments/capabilities';
          connectedBody = v2.body;
          await v2.module.activate(v2.state('experiments'));
          await flush();
          assert.ok(v2.calls.some(c => c[0] === 'getExperiment' && c[1] === 'capabilities'),
            'N2 capabilities 按普通 ID 查询');
          assert.ok(v2.root.textContent.includes('capabilities'), 'N2 capabilities 正文渲染');
          v2.module.deactivate();
        }
      }

      // N3) status 失败/禁用门禁与空消息错误
      {
        let statusMode = 'error';
        const v3 = makeExecDetailVm({
          pathname: '/evaluations/experiments/exp-1',
          api: {
            status: () => {
              if (statusMode === 'error') throw new Error('status down');
              return { enabled: statusMode !== 'disabled' };
            },
            listExperiments: () => ({ items: [], next_cursor: null }),
            getExperiment: () => { throw new Error(''); },
          },
        });
        connectedBody = v3.body;
        v3.body.appendChild(v3.root);
        try {
          await v3.module.activate(v3.state('experiments'));
          assert.match(v3.root.textContent, /评估状态加载失败/, 'N3 status 失败提示');
          const retryBtn = find(v3.root, n => n.tag === 'button' && n.textContent === '重试' && n.handlers.click);
          assert.ok(retryBtn, 'N3 重试按钮');
          assert.ok(!v3.calls.some(c => c[0] === 'getExperiment'), 'N3 status 失败零详情请求');
          statusMode = 'disabled';
          await retryBtn.handlers.click();
          await waitForL(() => v3.root.textContent.includes('评估功能未启用'), 'N3 禁用提示');
          assert.ok(!v3.calls.some(c => c[0] === 'getExperiment'), 'N3 禁用零详情请求');
          statusMode = 'ok';
          await v3.module.activate(v3.state('experiments'));
          await waitForL(() => v3.root.textContent.includes('实验详情加载失败'), 'N3 详情失败提示');
          const errNode = find(v3.root, n => typeof n.className === 'string'
            && n.className === 'error-state');
          assert.equal(errNode.textContent, '实验详情加载失败', 'N3 空消息回落固定文案');
          assert.equal(v3.timers.length, 0, 'N3 无计时器');
        } finally {
          v3.module.deactivate();
        }
      }

      // N4) 同 ID 重入去重 + A/B 竞态（可控 Promise；成功与失败两形态）
      const raceScenario = async (lateOutcome) => {
        const pending = [];
        const v4 = makeExecDetailVm({
          pathname: '/evaluations/experiments/exp-A',
          api: {
            listExperiments: () => ({ items: [], next_cursor: null }),
            getExperiment: id => new Promise((resolve, reject) => {
              pending.push({ id, resolve, reject });
            }),
          },
        });
        connectedBody = v4.body;
        v4.body.appendChild(v4.root);
        try {
          const first = v4.module.activate(v4.state('experiments'));
          await waitForL(() => pending.length === 1 && pending[0].id === 'exp-A', 'N4 A 入队');
          assert.ok(v4.root.textContent.includes('实验详情加载中'), 'N4 挂起时加载提示');
          assert.ok(find(v4.root, n => n.tag === 'button' && n.textContent === '返回列表' && n.handlers.click),
            'N4 挂起时返回按钮');
          const second = v4.module.activate(v4.state('experiments'));
          await flush();
          assert.equal(pending.length, 1, 'N4 同 ID 重入只查一次');
          v4.location.pathname = '/evaluations/experiments/exp-B';
          const third = v4.module.activate(v4.state('experiments'));
          await waitForL(() => pending.length === 2 && pending[1].id === 'exp-B', 'N4 B 入队');
          pending[1].resolve(experimentDetailFor('exp-B', 'ds-B', 'v9'));
          await third;
          assert.ok(v4.root.textContent.includes('ds-B/v9'), 'N4 B 渲染');
          if (lateOutcome === 'resolve') pending[0].resolve(experimentDetailFor('exp-A', 'ds-A', 'v1'));
          else pending[0].reject(new Error('late fail'));
          try { await first; } catch (_) {}
          await flush();
          assert.ok(v4.root.textContent.includes('ds-B/v9'), 'N4 A 迟到' + lateOutcome + '不改写 B');
          assert.ok(!v4.root.textContent.includes('实验详情加载失败'), 'N4 A 迟到失败不误报');
          assert.deepEqual(v4.calls.filter(c => c[0] === 'getExperiment').map(c => c[1]),
            ['exp-A', 'exp-B'], 'N4 请求序列 A,B 不变');
          assert.equal(v4.timers.length, 0, 'N4 无计时器');
          assert.equal(find(v4.body, n => typeof n.className === 'string'
            && String(n.className).includes('modal-backdrop')), undefined, 'N4 无弹窗');
        } finally {
          v4.module.deactivate();
        }
      };
      await raceScenario('resolve');
      await raceScenario('reject');

      // N5) 返回列表（无 state refresh 回落）后迟到响应不改写列表与弹窗区
      {
        const pending5 = [];
        const v5 = makeExecDetailVm({
          pathname: '/evaluations/experiments/exp-A',
          api: {
            listExperiments: () => ({ items: [experimentDetailFor('exp-9', 'ds', 'v1').experiment], next_cursor: null }),
            getExperiment: id => new Promise((resolve, reject) => {
              pending5.push({ id, resolve, reject });
            }),
          },
        });
        connectedBody = v5.body;
        v5.body.appendChild(v5.root);
        try {
          const first5 = v5.module.activate(v5.state('experiments'));
          await waitForL(() => pending5.length === 1, 'N5 A 入队');
          assert.ok(find(v5.root, n => typeof n.className === 'string'
            && n.className === 'loading-state'), 'N5 挂起时加载提示');
          v5.location.pathname = '/evaluations/experiments';
          const listPromise = v5.module.refresh();
          pending5[0].resolve(experimentDetailFor('exp-A', 'ds-A', 'v1'));
          try { await first5; } catch (_) {}
          await listPromise;
          await flush();
          assert.match(v5.root.textContent, /exp-9/, 'N5 回列表渲染');
          assert.ok(!v5.root.textContent.includes('ds-A/v1'), 'N5 迟到成功不改写列表');
          assert.equal(find(v5.body, n => typeof n.className === 'string'
            && String(n.className).includes('modal-backdrop')), undefined, 'N5 无弹窗残留');
        } finally {
          v5.module.deactivate();
        }
      }

      // N6) 同 token 下断开 connectedBody：连接守卫拦截迟到成功
      {
        const pending6 = [];
        const v6 = makeExecDetailVm({
          pathname: '/evaluations/experiments/exp-A',
          api: {
            getExperiment: id => new Promise((resolve) => {
              pending6.push({ id, resolve });
            }),
          },
        });
        connectedBody = v6.body;
        v6.body.appendChild(v6.root);
        try {
          const p6 = v6.module.activate(v6.state('experiments'));
          await waitForL(() => pending6.length === 1, 'N6 入队');
          connectedBody = null;
          pending6[0].resolve(experimentDetailFor('exp-A', 'ds-A', 'v1'));
          await p6;
          await flush();
          assert.ok(!v6.root.textContent.includes('ds-A'), 'N6 断连后迟到响应不改写');
        } finally {
          v6.module.deactivate();
        }
      }
    } finally {
      connectedBody = savedT3.connected;
    }
  }

  // L0) 主上下文深链冒烟：scope=executions + 详情路径渲染详情页而非列表
  // 共享桩快照：Part L 覆写的 api.status/getExecution/listExecutions 在
  // Part L 结束时还原，避免后续 Part 静默继承深链专用桩
  const realLStatus = api.status;
  const realLListExecutions = api.listExecutions;
  const hadLGetExecution = Object.prototype.hasOwnProperty.call(api, 'getExecution');
  const realLGetExecution = api.getExecution;
  {
    moduleApi.deactivate();
    context.location = { pathname: '/evaluations/executions/ex-123', search: '', hash: '' };
    api.status = async () => ({ enabled: true });
    api.getExecution = async id => {
      calls.push(['getExecution', id]);
      return { execution_id: id, phase: 'completed' };
    };
    api.listExecutions = async params => {
      calls.push(['listExecutions', params]);
      return { items: [] };
    };
    connectedBody = body;
    body.appendChild(root);
    calls.length = 0;
    await moduleApi.init({ route: { scope: 'executions' } });
    assert.deepEqual(calls.filter(c => ['getExecution', 'listExecutions'].includes(c[0])),
      [['getExecution', 'ex-123']]);
    assert.ok(root.textContent.includes('任务执行详情'));
    assert.ok(!find(root, n => n.tag === 'button' && n.textContent === '发起实验'));
  }

  // L1) status 门禁：失败不发详情请求，恢复后重试仅取原 ID
  {
    let statusFail1 = true;
    const vm1 = makeExecDetailVm({
      pathname: '/evaluations/executions/ex-st',
      api: {
        status: () => {
          if (statusFail1) { statusFail1 = false; throw new Error('status boom'); }
          return { enabled: true };
        },
      },
    });
    connectedBody = vm1.body;
    vm1.body.appendChild(vm1.root);
    await vm1.module.init(vm1.state('executions'));
    assert.ok(!vm1.calls.some(c => c[0] === 'getExecution'), 'status 失败不发详情请求');
    assert.match(vm1.root.textContent, /评估状态加载失败/);
    const retry1 = find(vm1.root, n => n.tag === 'button' && n.textContent === '重试'
      && n.handlers.click);
    assert.ok(retry1, 'status 错误态提供重试按钮');
    await retry1.handlers.click();
    assert.deepEqual(vm1.calls.filter(c => c[0] === 'getExecution'),
      [['getExecution', 'ex-st']], '无参 refresh 重试仅取原 ID');
    assert.ok(vm1.root.textContent.includes('任务执行详情'), '重试后恢复详情页');
    vm1.module.deactivate();
    vm1.timers.length = 0;
  }
  {
    // 禁用：仅显示禁用提示，零详情请求
    const vm1b = makeExecDetailVm({
      pathname: '/evaluations/executions/ex-off',
      api: { status: () => ({ enabled: false }) },
    });
    connectedBody = vm1b.body;
    vm1b.body.appendChild(vm1b.root);
    await vm1b.module.init(vm1b.state('executions'));
    assert.match(vm1b.root.textContent, /评估功能未启用/);
    assert.ok(!vm1b.calls.some(c => c[0] === 'getExecution'), '禁用不发详情请求');
    assert.ok(!vm1b.root.textContent.includes('执行ID'), '禁用仅显示禁用提示');
    vm1b.module.deactivate();
    vm1b.timers.length = 0;
  }
  {
    // 独立 vm 省略控制器：与列表视图相同的模块不可用文案
    const vm1c = makeExecDetailVm({
      pathname: '/evaluations/executions/ex-nomod',
      noExecutions: true,
    });
    connectedBody = vm1c.body;
    vm1c.body.appendChild(vm1c.root);
    await vm1c.module.init(vm1c.state('executions'));
    assert.match(vm1c.root.textContent, /执行任务暂不可用：执行模块未加载，请刷新页面重试。/,
      '详情页与列表视图共用同一不可用文案');
    assert.ok(!vm1c.calls.some(c => c[0] === 'getExecution'), '无控制器不发详情请求');
    vm1c.module.deactivate();
    vm1c.timers.length = 0;
  }
  {
    // 无 ID 段：回落执行列表视图
    const vm1d = makeExecDetailVm({ pathname: '/evaluations/executions' });
    connectedBody = vm1d.body;
    vm1d.body.appendChild(vm1d.root);
    await vm1d.module.init(vm1d.state('executions'));
    assert.ok(vm1d.calls.some(c => c[0] === 'listExecutions'), '无 ID 回列表并发列表请求');
    assert.ok(!find(vm1d.root, n => n.tag === 'button' && n.textContent === '发起实验'),
      '无 ID 渲染列表视图（发起实验入口仅保留数据集页）');
    assert.doesNotMatch(vm1d.root.textContent, /路径无效/);
    vm1d.module.deactivate();
    vm1d.timers.length = 0;
  }

  // L2) 路径解析合同：解析器拒绝与控制器 goToExecution 相同的非法集合
  {
    const vm2 = makeExecDetailVm({ pathname: '/evaluations/executions' });
    connectedBody = vm2.body;
    vm2.body.appendChild(vm2.root);
    for (const seg of ['%ZZ', '%20', 'a%2Fb', 'capabilities', '%63apabilities', '.', '..']) {
      vm2.location.pathname = '/evaluations/executions/' + seg;
      await vm2.module.init(vm2.state('executions'));
      assert.match(vm2.root.textContent, /任务执行详情路径无效/, seg + ' 展示路径错误');
      assert.ok(!vm2.calls.some(c => c[0] === 'getExecution'), seg + ' 零详情请求');
      assert.ok(!vm2.calls.some(c => c[0] === 'listExecutions'), seg + ' 零列表请求');
      const backBtn = find(vm2.root, n => n.tag === 'button' && n.textContent === '返回列表'
        && n.handlers.click);
      assert.ok(backBtn, seg + ' 提供返回列表按钮');
      vm2.navigations.length = 0;
      backBtn.handlers.click();
      assert.deepEqual(vm2.navigations, ['/evaluations/executions'],
        seg + ' 点击返回才导航列表');
    }
    vm2.module.deactivate();
    vm2.timers.length = 0;
  }
  {
    // 原始 ID “中 文%2F?#”：创建成功与列表行按钮产生同一 encodeURIComponent 路径。
    // 发起实验入口仅保留数据集页：先在数据集视图经行入口创建，再刷回执行列表比对行按钮
    const submissions2 = [];
    let createFails2 = 2;
    const vm2b = makeExecDetailVm({
      pathname: '/evaluations/datasets',
      api: {
        listExecutions: () => ({ items: [{ execution_id: '中 文%2F?#', name: '编码行',
          dataset_id: 'ds', dataset_version: '1', phase: 'completed', created_at: '' }],
          next_cursor: null }),
        listDatasets: () => ({ items: [{ dataset_id: 'ds', dataset_version: '1',
          dataset_hash: 'h'.repeat(64), target_kind: 'agent_run', case_count: 1,
          status: 'valid' }] }),
        createExecution: body => {
          submissions2.push(JSON.parse(JSON.stringify(body)));
          if (createFails2 > 0) { createFails2 -= 1; throw new Error('network'); }
          return { execution_id: '中 文%2F?#', phase: 'queued' };
        },
      },
    });
    connectedBody = vm2b.body;
    vm2b.body.appendChild(vm2b.root);
    await vm2b.module.init(vm2b.state('datasets'));
    const createBtn2 = await waitForL(() => find(vm2b.root, n => n.tag === 'button'
      && n.textContent === '发起实验' && n.handlers.click), '数据集行发起实验入口');
    await createBtn2.handlers.click();
    const form2 = await waitForL(() => find(vm2b.body, n => n.tag === 'form'), '创建弹窗');
    const name2 = find(form2, n => n.name === 'name');
    await form2.handlers.submit({ preventDefault() {} });
    assert.match(form2.textContent, /提交失败/, '首次 POST 失败展示错误');
    await form2.handlers.submit({ preventDefault() {} });
    assert.equal(submissions2[0].request_key, submissions2[1].request_key,
      '同体重试保持 request_key');
    name2.value = '编码改名实验';
    await form2.handlers.submit({ preventDefault() {} });
    assert.notEqual(submissions2[2].request_key, submissions2[0].request_key,
      '修改名称后成功须换 request_key');
    const encodedPath = '/evaluations/executions/' + encodeURIComponent('中 文%2F?#');
    assert.deepEqual(vm2b.navigations, [encodedPath], '创建成功产生一次编码详情路径');
    // 刷回执行列表视图，比对行按钮与创建产生同一编码路径
    await vm2b.module.refresh(vm2b.state('executions'));
    await flush();
    const rowBtn2 = find(vm2b.root, n => n.tag === 'button' && n.textContent === '执行详情'
      && n.handlers.click);
    assert.ok(rowBtn2, '列表行提供执行详情按钮');
    rowBtn2.handlers.click();
    assert.deepEqual(vm2b.navigations, [encodedPath, encodedPath],
      '行按钮与创建产生同一 encodeURIComponent 路径');
    vm2b.module.deactivate();
    vm2b.timers.length = 0;
  }
  {
    // search/hash 场景：工作台收到解码原值
    const vm2c = makeExecDetailVm({
      pathname: '/evaluations/executions/' + encodeURIComponent('中 文%2F?#'),
    });
    connectedBody = vm2c.body;
    vm2c.body.appendChild(vm2c.root);
    vm2c.location.search = '?flag=1';
    vm2c.location.hash = '#frag';
    await vm2c.module.init(vm2c.state('executions'));
    assert.deepEqual(vm2c.calls.filter(c => c[0] === 'getExecution'),
      [['getExecution', '中 文%2F?#']], '工作台收到解码原值');
    assert.match(vm2c.root.textContent, /任务执行详情/);
    vm2c.module.deactivate();
    vm2c.timers.length = 0;
  }
  {
    // Part A 真实 management-api.js：getExecution 请求路径 = 前缀 + 一次编码 ID
    await evaluationsApi.getExecution('中 文%2F?#');
    assert.equal(fetchCalls.at(-1).url,
      '/chat/evaluations/executions/' + encodeURIComponent('中 文%2F?#'),
      'getExecution 请求路径为 /chat/evaluations/executions/ 加一次编码后的 ID');
  }

  // L3) 并发与轮询竞态：同 ID 重入去重、A 迟到成功不污染 B、唯一计时器
  {
    const pendingGets = [];
    const vm3 = makeExecDetailVm({
      pathname: '/evaluations/executions/ex-A',
      api: {
        getExecution: id => new Promise((resolve, reject) => {
          pendingGets.push({ id: id, resolve: resolve, reject: reject });
        }),
        getExperiment: () => ({ experiment: { status: 'completed', dataset_id: 'ds',
          dataset_version: '1', mode: 'evaluate', created_at: '' },
          coverage: { results_total: 2, value_results: 2, error_or_skipped_results: 0 },
          distribution: {}, delivery_status: {} }),
      },
    });
    connectedBody = vm3.body;
    vm3.body.appendChild(vm3.root);
    const firstInit3 = vm3.module.init(vm3.state('executions'));
    await flush();
    assert.equal(pendingGets.length, 1, 'A 首查挂起');
    assert.equal(pendingGets[0].id, 'ex-A');
    // 同 ID 再 activate 复用 inflight（返回同一挂起 Promise，不 await，
    // 等待会挂起整个 harness；由后续 firstInit3 推进）
    vm3.module.activate(vm3.state('executions'));
    assert.equal(pendingGets.length, 1, '同 ID 再 activate 只发一次请求');
    vm3.location.pathname = '/evaluations/executions/ex-B';
    // 切 B 的 init 挂起在 B 的首查上，不 await（等待会挂起整个 harness），
    // 由后续 flush 与 resolve 推进
    const secondInit3 = vm3.module.activate(vm3.state('executions'));
    await waitForL(() => pendingGets.length === 2 && pendingGets[1].id === 'ex-B', '切 B 后发新首查');
    pendingGets[1].resolve({ execution_id: 'ex-B', phase: 'running', experiment_id: 'exp-B' });
    await secondInit3;
    await flush();
    assert.ok(vm3.root.textContent.includes('执行中'), 'B running 渲染');
    assert.equal(vm3.timers.length, 1, 'B 挂唯一轮询定时器');
    const savedTimer3 = vm3.timers[0];
    const savedHandle3 = savedTimer3.handle;
    pendingGets[0].resolve({ execution_id: 'ex-A', phase: 'completed' });
    await firstInit3;
    await flush();
    assert.ok(vm3.root.textContent.includes('执行中'), 'A 迟到成功不改写 B 文本');
    assert.ok(!vm3.root.textContent.includes('ex-A'), 'A 迟到成功不写入 A 数据');
    assert.equal(vm3.timers.length, 1, 'A 迟到成功不增减计时器');
    assert.equal(vm3.timers[0].handle, savedHandle3, 'B 唯一计时器句柄不变');
    vm3.location.pathname = '/evaluations/executions/ex-C';
    // 切 C 的 init 挂起在 C 的首查上，不 await（等待会挂起整个 harness）
    const thirdInit3 = vm3.module.activate(vm3.state('executions'));
    await waitForL(() => pendingGets.length === 3 && pendingGets[2].id === 'ex-C', 'C 首查挂起');
    assert.equal(vm3.timers.length, 0, '切 C 后 B 定时器已取消');
    const callsBeforeStale3 = vm3.calls.filter(c => c[0] === 'getExecution').length;
    await savedTimer3();
    await flush();
    assert.equal(vm3.calls.filter(c => c[0] === 'getExecution').length, callsBeforeStale3,
      '强制调用保存的 B 回调仍无请求');
    pendingGets[2].resolve({ execution_id: 'ex-C', phase: 'running', experiment_id: 'exp-C' });
    await thirdInit3;
    await flush();
    assert.equal(vm3.timers.length, 1, 'C 仍能继续轮询');
    const cTimer3 = vm3.timers[0];
    const callsBeforeTick3 = vm3.calls.filter(c => c[0] === 'getExecution').length;
    cTimer3();
    await waitForL(() => vm3.calls.filter(c => c[0] === 'getExecution').length
      === callsBeforeTick3 + 1, '轮询按期触发');
    // 回调已消费，从计时桩队列移除（对齐 executions harness 的 shift 口径）
    const firedIdx3 = vm3.timers.indexOf(cTimer3);
    if (firedIdx3 >= 0) vm3.timers.splice(firedIdx3, 1);
    pendingGets[3].resolve({ execution_id: 'ex-C', phase: 'completed' });
    await flush();
    assert.ok(vm3.root.textContent.includes('执行完成'), '关闭弹窗后当前详情继续更新');
    assert.equal(vm3.timers.length, 0, '终态停止轮询');
    vm3.module.deactivate();
    vm3.timers.length = 0;
  }
  {
    // A 迟到失败同样不污染 B
    const pendingGets4 = [];
    const vm3b = makeExecDetailVm({
      pathname: '/evaluations/executions/ex-A2',
      api: {
        getExecution: id => new Promise((resolve, reject) => {
          pendingGets4.push({ id: id, resolve: resolve, reject: reject });
        }),
      },
    });
    connectedBody = vm3b.body;
    vm3b.body.appendChild(vm3b.root);
    const firstInit3b = vm3b.module.init(vm3b.state('executions'));
    await flush();
    vm3b.location.pathname = '/evaluations/executions/ex-B2';
    // 切 B2 的 init 挂起在 B2 的首查上，不 await（等待会挂起整个 harness）
    const secondInit3b = vm3b.module.activate(vm3b.state('executions'));
    await waitForL(() => pendingGets4.length === 2 && pendingGets4[1].id === 'ex-B2',
      'B2 首查挂起');
    pendingGets4[1].resolve({ execution_id: 'ex-B2', phase: 'running' });
    await secondInit3b;
    await flush();
    assert.equal(vm3b.timers.length, 1, 'B2 running 挂唯一定时器');
    const savedTimer3b = vm3b.timers[0];
    const savedHandle3b = savedTimer3b.handle;
    pendingGets4[0].reject(new Error('late boom'));
    await firstInit3b;
    await flush();
    assert.ok(vm3b.root.textContent.includes('执行中'), 'A2 迟到失败不改写 B2 文本');
    assert.ok(!vm3b.root.textContent.includes('late boom'), 'A2 迟到失败不写错误态');
    assert.equal(vm3b.timers.length, 1, 'B2 计时器不变');
    assert.equal(vm3b.timers[0].handle, savedHandle3b, 'B2 唯一计时器句柄不变');
    vm3b.module.deactivate();
    vm3b.timers.length = 0;
  }

  // L4) 导航 + app.js 三链路：首次 init / 初次请求未决时 activate / 完成后 refresh
  {
    const pendingL4 = [];
    const env4 = makeNavEnv('/evaluations/executions/ex-4a', {
      getExecution: id => new Promise((resolve, reject) => {
        pendingL4.push({ id: id, resolve: resolve, reject: reject });
      }),
    });
    await waitForL(() => pendingL4.length === 1 && pendingL4[0].id === 'ex-4a', '冷启动首次 init');
    assert.equal(env4.pushCount.value, 0, '冷启动初始导航不 push');
    assert.equal(env4.entries.length, 1, '详情 URL 为唯一历史项');
    assert.equal(env4.topnav.at(-1).activeTab, 'evaluations-executions', '顶导 activeTab');
    assert.equal(env4.topnav.at(-1).items[0].label, '执行任务', '顶导对应项为执行任务');
    // 初次请求未决时 activate（app.js inflight 分支走 module.activate）
    env4.nav.navigatePath('/evaluations/executions/ex-4b');
    assert.equal(env4.pushCount.value, 1, '导航 push 一次');
    assert.equal(env4.entries.length, 2);
    await waitForL(() => pendingL4.length === 2 && pendingL4[1].id === 'ex-4b', 'activate 后 B 首查');
    pendingL4[1].resolve({ execution_id: 'ex-4b', phase: 'running' });
    await flush();
    await flush();
    assert.equal(env4.timers.length, 1, 'B 挂唯一轮询定时器');
    const timer4 = env4.timers[0];
    pendingL4[0].resolve({ execution_id: 'ex-4a', phase: 'completed' });
    await flush();
    await flush();
    assert.ok(env4.root.textContent.includes('执行中'), 'A 迟到响应不改写 B 视图');
    assert.ok(!env4.root.textContent.includes('ex-4a'), 'A 数据不写入');
    assert.equal(env4.timers.length, 1, 'B 计时器不变');
    assert.equal(env4.timers[0], timer4, 'B 唯一计时器句柄不变');
    // 完成后 refresh
    env4.nav.navigatePath('/evaluations/executions/ex-4a');
    assert.equal(env4.pushCount.value, 2, '完成后 refresh 链路 push 一次');
    await waitForL(() => pendingL4.length === 3 && pendingL4[2].id === 'ex-4a', 'refresh 重取 A');
    pendingL4[2].resolve({ execution_id: 'ex-4a', phase: 'completed' });
    await flush();
    await flush();
    assert.ok(env4.root.textContent.includes('ex-4a'), 'refresh 后渲染 A 详情');
    env4.module.deactivate();
    env4.timers.length = 0;
  }

  // L5) 发起实验数据集行入口：POST 失败保留输入与 request_key、成功 push 一次且
  //     挂起详情 GET 时创建弹窗已移除、翻页行详情与历史往返不增历史
  {
    const submissions5 = [];
    let createFails5 = 2;
    let holdDetail5 = false;
    let releaseDetail5 = null;
    const env5 = makeNavEnv('/evaluations/datasets', {
      listDatasets: () => ({ items: [{ dataset_id: 'ds-l5', dataset_version: '1',
        dataset_hash: 'h'.repeat(64), target_kind: 'agent_run', case_count: 1,
        status: 'valid' }] }),
      getDataset: (id, version) => ({ dataset_id: id, dataset_version: version, cases: [] }),
      createExecution: body => {
        submissions5.push(JSON.parse(JSON.stringify(body)));
        if (createFails5 > 0) { createFails5 -= 1; throw new Error('network'); }
        return { execution_id: 'ex-create', phase: 'queued' };
      },
      listExecutions: params => {
        if (params && params.cursor === 'tok-5') {
          return { items: [{ execution_id: 'ex-row-5b', name: 'L5 二页执行',
            dataset_id: 'ds-l5', dataset_version: '1', phase: 'running', created_at: '' }],
            next_cursor: null };
        }
        return { items: [{ execution_id: 'ex-row-5a', name: 'L5 首页执行',
          dataset_id: 'ds-l5', dataset_version: '1', phase: 'completed', created_at: '' }],
          next_cursor: 'tok-5' };
      },
      getExecution: id => {
        if (holdDetail5) {
          return new Promise(resolve => { releaseDetail5 = resolve; });
        }
        return { execution_id: id, phase: 'completed' };
      },
    });
    await waitForL(() => env5.calls.some(c => c[0] === 'listDatasets'), '数据集视图加载');
    assert.ok(env5.root.textContent.includes('ds-l5'), '数据集行已渲染');
    assert.equal(env5.pushCount.value, 0);
    // 数据集行入口：发起实验
    const createBtn5 = await waitForL(() => find(env5.root, n => n.tag === 'button'
      && n.textContent === '发起实验' && n.handlers.click), '数据集行发起实验入口');
    await createBtn5.handlers.click();
    const form5 = await waitForL(() => find(env5.body, n => n.tag === 'form'), '创建弹窗');
    const preflightBtn5 = find(form5, n => n.tag === 'button' && n.textContent === '预检');
    assert.ok(preflightBtn5, '创建弹窗提供预检入口');
    await preflightBtn5.handlers.click();
    assert.match(form5.textContent, /预检通过/, '预检成功展示');
    const name5 = find(form5, n => n.name === 'name');
    assert.ok(name5.value.trim(), '实验名称有默认值');
    const name5Before = name5.value;
    // POST 失败：弹窗保留、输入保留、错误提示、按钮恢复、URL 不变
    await form5.handlers.submit({ preventDefault() {} });
    assert.equal(find(env5.body, n => n.tag === 'form'), form5, '失败后弹窗保留');
    assert.match(form5.textContent, /提交失败/, '失败错误提示');
    assert.equal(name5.value, name5Before, '输入保留');
    assert.equal(find(form5, n => n.type === 'submit').disabled, false, '按钮恢复');
    assert.equal(env5.location.pathname, '/evaluations/datasets', '失败不改 URL');
    assert.equal(env5.pushCount.value, 0, '失败不 push');
    // 同体重试再失败：保持 request_key
    await form5.handlers.submit({ preventDefault() {} });
    assert.equal(submissions5[0].request_key, submissions5[1].request_key,
      '同体重试保持 request_key');
    // 修改名称后成功：换 request_key；挂起详情 GET 时创建弹窗已移除
    name5.value = 'L5 改名实验';
    holdDetail5 = true;
    const submitPending5 = form5.handlers.submit({ preventDefault() {} });
    await waitForL(() => env5.calls.some(c => c[0] === 'getExecution' && c[1] === 'ex-create'),
      '成功后详情 GET 挂起');
    assert.equal(find(env5.body, n => hasClassName(n, 'modal-backdrop')), undefined,
      '挂起详情 GET 时创建弹窗已移除');
    assert.equal(env5.pushCount.value, 1, '成功只 push 一次');
    assert.equal(env5.entries.length, 2);
    assert.equal(env5.location.pathname, '/evaluations/executions/ex-create');
    assert.ok(!env5.calls.some(c => c[0] === 'listExecutions'), '无额外列表请求');
    assert.equal(submissions5[2].request_key === submissions5[0].request_key, false,
      '修改名称后成功须换 request_key');
    assert.equal(submissions5[2].name, 'L5 改名实验');
    releaseDetail5({ execution_id: 'ex-create', phase: 'completed' });
    holdDetail5 = false;
    await submitPending5;
    await flush();
    assert.ok(env5.root.textContent.includes('任务执行详情'), '详情页渲染');
    assert.ok(env5.root.textContent.includes('ex-create'));
    // 数据集路径历史往返：后退恢复数据集视图，前进回到原详情 ID
    const datasetsCalls5 = env5.calls.filter(c => c[0] === 'listDatasets').length;
    env5.history.back();
    await waitForL(() => env5.calls.filter(c => c[0] === 'listDatasets').length === datasetsCalls5 + 1,
      '后退恢复数据集视图');
    assert.ok(env5.root.textContent.includes('ds-l5'), '后退恢复数据集列表');
    assert.equal(env5.pushCount.value, 1, '后退不 push');
    assert.equal(env5.entries.length, 2, '历史长度不变');
    env5.history.forward();
    await waitForL(() => env5.calls.filter(c => c[0] === 'getExecution'
      && c[1] === 'ex-create').length >= 2, '前进回到详情');
    assert.equal(env5.pushCount.value, 1, '前进不 push');
    // 返回列表 → 按 next_cursor 翻至第二页 → 行内详情
    const backList5 = await waitForL(() => find(env5.root, n => n.tag === 'button'
      && n.textContent === '返回列表' && n.handlers.click), '返回列表按钮');
    backList5.handlers.click();
    await waitForL(() => env5.calls.some(c => c[0] === 'listExecutions'), '列表首页加载');
    assert.ok(env5.root.textContent.includes('L5 首页执行'), '首页渲染');
    const nextBtn5 = await waitForL(() => find(env5.root, n => n.tag === 'button'
      && n.textContent === '下一页' && !n.disabled && n.handlers.click), '下一页按钮');
    await nextBtn5.handlers.click();
    assert.equal(env5.calls.filter(c => c[0] === 'listExecutions').at(-1)[1].cursor, 'tok-5',
      '翻页携带 next_cursor');
    assert.ok(env5.root.textContent.includes('L5 二页执行'), '第二页渲染');
    const rowBtn5 = find(env5.root, n => n.tag === 'button' && n.textContent === '执行详情'
      && n.handlers.click);
    assert.ok(rowBtn5, '第二页行内执行详情按钮');
    rowBtn5.handlers.click();
    await waitForL(() => env5.calls.some(c => c[0] === 'getExecution' && c[1] === 'ex-row-5b'),
      '行详情目标 ID');
    assert.equal(env5.location.pathname, '/evaluations/executions/ex-row-5b', '详情 URL');
    assert.equal(find(env5.body, n => hasClassName(n, 'modal-backdrop')), undefined,
      '行详情无详情弹窗');
    assert.equal(env5.pushCount.value, 3, '行详情 push 一次（此前创建跳转与返回列表各 push 一次）');
    assert.equal(env5.entries.length, 4);
    // 第二页路径历史往返：后退恢复无 cursor 的列表首页，前进回原详情 ID
    env5.history.back();
    await waitForL(() => env5.root.textContent.includes('L5 首页执行'), '后退恢复列表首页');
    const lastListCall5 = env5.calls.filter(c => c[0] === 'listExecutions').at(-1);
    assert.equal(lastListCall5[1].cursor, undefined, '后退恢复无 cursor 首页');
    assert.equal(env5.pushCount.value, 3, '后退不 push');
    env5.history.forward();
    await waitForL(() => env5.calls.filter(c => c[0] === 'getExecution'
      && c[1] === 'ex-row-5b').length >= 2, '前进回原详情 ID');
    assert.equal(env5.pushCount.value, 3, '前进不 push');
    assert.deepEqual(env5.entries, ['/evaluations/datasets', '/evaluations/executions/ex-create',
      '/evaluations/executions', '/evaluations/executions/ex-row-5b'], '历史栈形状');
    env5.module.deactivate();
    env5.timers.length = 0;
  }

  // L6) 详情 URL 冷启动（正常/404）：无补造历史 + 返回列表单次无 cursor 首页
  {
    const env6a = makeNavEnv('/evaluations/executions/ex-6a', {});
    await waitForL(() => env6a.calls.some(c => c[0] === 'getExecution' && c[1] === 'ex-6a'),
      '正常冷启动首查');
    assert.equal(env6a.pushCount.value, 0, '冷启动无补造历史');
    assert.equal(env6a.entries.length, 1, '唯一历史项');
    assert.equal(env6a.topnav.at(-1).activeTab, 'evaluations-executions', '顶导 activeTab');
    assert.equal(env6a.topnav.at(-1).items[0].label, '执行任务', '顶导对应项为执行任务');
    await flush();
    await flush();
    assert.ok(env6a.root.textContent.includes('任务执行详情'), '正常响应渲染详情');
    const back6a = await waitForL(() => find(env6a.root, n => n.tag === 'button'
      && n.textContent === '返回列表' && n.handlers.click), '返回列表按钮');
    back6a.handlers.click();
    await waitForL(() => env6a.calls.some(c => c[0] === 'listExecutions'), '返回列表请求');
    const listCalls6a = env6a.calls.filter(c => c[0] === 'listExecutions');
    assert.equal(listCalls6a.length, 1, '点击返回列表只请求一次');
    assert.deepEqual(listCalls6a[0][1], { limit: 20 }, '无 cursor 首页');
    assert.equal(env6a.pushCount.value, 1);
    env6a.module.deactivate();
    env6a.timers.length = 0;
  }
  {
    let notFound6 = true;
    const env6b = makeNavEnv('/evaluations/executions/ex-6b', {
      getExecution: id => {
        if (notFound6) throw new Error('not_found');
        return { execution_id: id, phase: 'completed' };
      },
    });
    await waitForL(() => find(env6b.root, n => n.className === 'error-state'), '404 错误态');
    assert.ok(env6b.root.textContent.includes('not_found'), '404 错误信息展示');
    assert.equal(env6b.location.pathname, '/evaluations/executions/ex-6b', '404 停留原 URL');
    assert.equal(env6b.pushCount.value, 0, '404 不补造历史');
    assert.equal(env6b.timers.length, 0, '404 无轮询定时器');
    notFound6 = false;
    const reload6 = await waitForL(() => find(env6b.root, n => n.tag === 'button'
      && n.textContent === '重新加载' && n.handlers.click), '重新加载按钮');
    await reload6.handlers.click();
    await flush();
    await flush();
    assert.ok(env6b.root.textContent.includes('任务执行详情')
      && env6b.root.textContent.includes('ex-6b'), '404 可重新加载');
    const back6b = await waitForL(() => find(env6b.root, n => n.tag === 'button'
      && n.textContent === '返回列表' && n.handlers.click), '返回列表按钮');
    back6b.handlers.click();
    await waitForL(() => env6b.calls.some(c => c[0] === 'listExecutions'), '返回列表请求');
    const listCalls6b = env6b.calls.filter(c => c[0] === 'listExecutions');
    assert.equal(listCalls6b.length, 1, '点击返回列表只请求一次');
    assert.deepEqual(listCalls6b[0][1], { limit: 20 }, '无 cursor 首页');
    env6b.module.deactivate();
    env6b.timers.length = 0;
  }

  // T3-R) 实验详情真实导航（management-navigation.js + app.js 全链路）：
  // 列表行点击 push 一次进详情、返回列表、popstate 前进恢复、详情 URL 冷启动
  {
    const expNavApi = {
      listExperiments: () => ({ items: [experimentDetailFor('exp-9', 'ds', 'v1').experiment], next_cursor: null }),
      getExperiment: id => experimentDetailFor(id, 'ds', 'v1'),
    };
    const env7 = makeNavEnv('/evaluations/experiments', expNavApi);
    try {
      await waitForL(() => env7.root.textContent.includes('exp-9'), 'R 列表渲染');
      assert.equal(env7.pushCount.value, 0, 'R 列表零 push');
      const rowBtn7 = await waitForL(() => find(env7.root, n => n.tag === 'button'
        && n.textContent === '实验详情' && n.handlers.click), 'R 行详情按钮');
      rowBtn7.handlers.click();
      await waitForL(() => env7.location.pathname === '/evaluations/experiments/exp-9', 'R 详情路径');
      await waitForL(() => env7.calls.some(c => c[0] === 'getExperiment' && c[1] === 'exp-9'), 'R 详情请求');
      assert.equal(env7.pushCount.value, 1, 'R 详情 push 一次');
      await waitForL(() => env7.root.textContent.includes('实验详情')
        && env7.root.textContent.includes('返回列表'), 'R 详情渲染');
      const back7 = await waitForL(() => find(env7.root, n => n.tag === 'button'
        && n.textContent === '返回列表' && n.handlers.click), 'R 返回按钮');
      back7.handlers.click();
      await waitForL(() => env7.location.pathname === '/evaluations/experiments', 'R 返回路径');
      await waitForL(() => env7.root.textContent.includes('exp-9'), 'R 列表恢复');
      assert.equal(env7.pushCount.value, 2, 'R 返回 push 一次');
      const detailCalls7 = () => env7.calls.filter(c => c[0] === 'getExperiment').length;
      const callsBeforeBack7 = detailCalls7();
      env7.history.back();
      await waitForL(() => env7.location.pathname === '/evaluations/experiments/exp-9', 'R popstate 路径');
      await waitForL(() => detailCalls7() === callsBeforeBack7 + 1, 'R popstate 详情重查');
      assert.equal(env7.pushCount.value, 2, 'R popstate 不 push');
      await waitForL(() => env7.root.textContent.includes('实验详情'), 'R popstate 详情恢复');
    } finally {
      env7.module.deactivate();
      env7.timers.length = 0;
      connectedBody = null;
    }
    // 详情 URL 冷启动：零 push、一次详情请求、无列表请求
    {
      const env8 = makeNavEnv('/evaluations/experiments/exp-9', expNavApi);
      try {
        await waitForL(() => env8.calls.some(c => c[0] === 'getExperiment' && c[1] === 'exp-9'), 'R 冷启动详情请求');
        assert.equal(env8.pushCount.value, 0, 'R 冷启动零 push');
        assert.ok(!env8.calls.some(c => c[0] === 'listExperiments'), 'R 冷启动无列表请求');
        await waitForL(() => env8.root.textContent.includes('实验详情')
          && env8.root.textContent.includes('exp-9'), 'R 冷启动正文');
      } finally {
        env8.module.deactivate();
        env8.timers.length = 0;
        connectedBody = null;
      }
    }
  }
  connectedBody = null;
  // 还原 L0 覆写的共享桩（快照见 L0 注释）
  api.status = realLStatus;
  api.listExecutions = realLListExecutions;
  if (hadLGetExecution) api.getExecution = realLGetExecution;
  else delete api.getExecution;

  console.log('evaluation workbench harness passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
