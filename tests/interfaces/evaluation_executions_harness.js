const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
assert.ok(fs.existsSync('app/interfaces/http/static/evaluation-executions.js'), 'execution UI module missing');

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.handlers = {}; this.attributes = {}; this._value = ''; this.classList = { contains: () => true }; }
  // 连接判定沿 parentElement 链走到根，根为 document.body 视为已连接；
  // 详情页无 frame/backdrop，靠它模拟页面容器的离场
  get isConnected() { let n = this; while (n.parentElement) n = n.parentElement; return n === document.body; }
  set textContent(value) { this.children.forEach(n => { n.parentElement = undefined; }); this.text = String(value); this.children = []; }
  get textContent() { return (this.text || '') + this.children.map(n => n.textContent).join(''); }
  set value(value) { this._value = String(value); }
  get value() { return this._value || (this.tag === 'select' && this.children.length ? this.children[0].value : ''); }
  appendChild(node) { this.children.push(node); node.parentElement = this; return node; }
  append(...nodes) { nodes.forEach(node => this.appendChild(node)); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  remove() { if (this.parentElement) { this.parentElement.children = this.parentElement.children.filter(n => n !== this); this.parentElement = undefined; } }
  querySelector(selector) { return find(this, n => selector.includes('submit') && n.type === 'submit'); }
  querySelectorAll() { return []; }
}
function find(node, predicate) { if (predicate(node)) return node; for (const child of node.children) { const found = find(child, predicate); if (found) return found; } }
function findAll(node, predicate, out) { out = out || []; if (predicate(node)) out.push(node); for (const child of node.children) findAll(child, predicate, out); return out; }
const document = { body: new Element('body'), createElement: tag => new Element(tag) };
const el = (tag, cls, text) => { const n = new Element(tag); n.className = cls; if (text !== undefined) n.textContent = text; return n; };
const actionButton = (text, fn) => { const b = el('button', 'btn', text); b.type = 'button'; b.disabled = false; b.addEventListener('click', fn); return b; };
const disabledButton = (text) => { const b = el('button', 'btn', text); b.type = 'button'; b.disabled = true; return b; };
// 详情页返回列表挂 Sector Header：header 槽位是 body 的兄弟节点（panel-header 内），
// 不作为 body 子节点挂载（renderDetailPage 的 body.textContent='' 不应清掉它）
const detailBodyWithHeader = () => { const b = new Element('div'); b.evaluationsHeaderActions = el('span', 'panel-actions'); return b; };
const LIST_PAGE_SIZE = 20;
// 与 evaluation.js 共享 pagerBar 同构：evaluations-pager + info + 始终占位按钮
const pagerBar = (options) => {
  const row = el('div', 'evaluations-pager');
  const info = el('span', 'evaluations-pager__info');
  const pageNo = options.pageIndex + 1;
  info.textContent = '第 ' + pageNo
    + (options.totalPages !== undefined ? '/' + options.totalPages : '') + ' 页';
  row.appendChild(info);
  if (options.hasPrev) row.appendChild(actionButton('上一页', options.onPrev));
  else row.appendChild(disabledButton('上一页'));
  if (options.hasNext) row.appendChild(actionButton('下一页', options.onNext));
  else row.appendChild(disabledButton('下一页'));
  return row;
};
let active = true, failSubmission = true, phase = 'scoring', capabilitiesReady = true, detailCalls = 0;
let preflightRunnable = true;
let listCursor = null, failList = false;
const submissions = [], timers = [], listCalls = [], preflightCalls = [], navigations = [];
// 计时桩统一走 schedule/cancelTimer：句柄可取消、回调自带 handle，
// 供详情页轮询的"取出回调后离场，旧回调不得再发请求"用例使用
let nextTimerId = 0;
function schedule(fn, ms) {
  assert.equal(ms, 2000, '详情轮询间隔契约固定为 2000ms；调整间隔时同步更新本桩');
  const handle = ++nextTimerId;
  timers.push(Object.assign(fn, { handle }));
  return handle;
}
function cancelTimer(handle) {
  const index = timers.findIndex(fn => fn.handle === handle);
  if (index >= 0) timers.splice(index, 1);
}
const dataset = { dataset_id: 'agent-e2e-v1', dataset_version: '1', dataset_hash: 'a'.repeat(64), target_kind: 'agent_run', case_count: 1, status: 'valid' };
const api = {
  getExecutionCapabilities: async () => ({ ready: capabilitiesReady, judge_ready: capabilitiesReady, self_judge: true, judge_model: 'current-model',
    definitions: [{ definition_id: 'agent.answer_correctness', definition_version: 'experiment-v1', metric_name: 'agent.answer_correctness', judge_model: 'old-model', executable: capabilitiesReady },
      { definition_id: 'agent.answer_correctness', definition_version: 'experiment-v2', metric_name: 'agent.answer_correctness', judge_model: 'current-model', executable: capabilitiesReady }] }),
  listDatasets: async () => ({ items: [dataset] }),
  createExecution: async body => { submissions.push(JSON.parse(JSON.stringify(body))); if (failSubmission) throw new Error('network'); return { execution_id: 'execution-one', phase: 'queued' }; },
  listExecutions: async params => {
    listCalls.push(Object.assign({}, params));
    if (failList) throw new Error('network');
    return { items: [{ execution_id: 'execution-one', name: 'vision test', dataset_id: 'agent-e2e-v1', dataset_version: '1', phase, experiment_id: 'experiment-one' }], next_cursor: listCursor, total_pages: 7 };
  },
  preflightExecution: async body => { preflightCalls.push(JSON.parse(JSON.stringify(body)));
    return preflightRunnable
      ? { runnable: true, blocked: [], cases: [], selected_case_ids: ['case-00'], item_count: 12, judge_calls: 12, max_replicates: 8, total_budget_seconds: 10200 }
      : { runnable: false, blocked: ['场景通道未接入执行适配: cli'], cases: [], selected_case_ids: [], item_count: 0, judge_calls: 0, max_replicates: 0, total_budget_seconds: 1800 }; },
  getExecution: async () => { detailCalls++; return { execution_id: 'execution-one', phase, experiment_id: 'experiment-one', quality_counts: { value: 0, skipped: 1, error: 0, pending: 0 }, report: { cleanup_failures: 0, release: { state: 'retention_registered', retained: 2, cleanup_failed: 0 }, items: [{ case_id: 'one', outcome: 'succeeded', answer: '<script>unsafe</script>' }] } }; },
};
const context = { document, NAGENT: {}, setTimeout: schedule, clearTimeout: cancelTimer, crypto: { randomUUID: () => 'request-'+submissions.length }, Node: Element };
context.window = context;
vm.runInNewContext(fs.readFileSync('app/interfaces/http/static/evaluation-executions.js', 'utf8'), context);
const controller = context.NAGENT.evaluationExecutions.createController({ api, el, actionButton, disabledButton,
  pagerBar, LIST_PAGE_SIZE, navigatePath: path => navigations.push(path),
  buildFrame: title => { const backdrop = el('div','modal-backdrop'); const form = el('form','providers-form'); const closeBtn = actionButton('×', () => backdrop.remove()); backdrop.append(form,closeBtn); return {backdrop, form, closeBtn}; },
  formActions: (form, cancel, submit) => { const actions = el('div','providers-form__actions'); if (cancel) actions.append(actionButton(cancel, () => form.parentElement.remove())); if (submit) { const b=actionButton(submit,()=>{}); b.type='submit'; b.className='btn btn--primary'; actions.append(b); } form.append(actions); return actions; },
  mountDetailModal: frame => document.body.append(frame.backdrop), closeBackdrop: node => node.remove(),
  filterItem: (name, control) => { const label=el('label','evaluations-filter__item',name); label.append(control); return label; },
  blockTitle: title => el('div','evaluations-block-title', title),
  kvRow: (name,value) => el('div','policy-item', name+':'+value),
  table: (headers,rows) => { const node=el('table','document-table'); rows.forEach(row => row.forEach(cell => node.append(cell instanceof Element ? cell : el('span','',cell)))); return node; },
  scrollTable: node => node, formatTime: value => value || '-', isCurrent: () => active,
  // 与 evaluation.js compareDatasetVersions 同构的自然序比较器（harness 本地
  // 复制品，主实现单源在 evaluation.js）
  compareDatasetVersions: (a, b) => {
    const tokenize = s => { const out = []; const re = /\d+|\D+/g; let m; while ((m = re.exec(s)) !== null) { const digits = /\d/.test(m[0]); out.push({ numeric: digits, text: digits ? (m[0].replace(/^0+/, '') || '0') : m[0] }); } return out; };
    const ca = tokenize(String(a)), cb = tokenize(String(b));
    const count = Math.min(ca.length, cb.length);
    for (let i = 0; i < count; i++) {
      const x = ca[i], y = cb[i];
      if (x.numeric !== y.numeric) return x.numeric ? -1 : 1;
      if (x.numeric) {
        if (x.text.length !== y.text.length) return x.text.length < y.text.length ? -1 : 1;
        if (x.text !== y.text) return x.text < y.text ? -1 : 1;
      } else if (x.text !== y.text) return x.text < y.text ? -1 : 1;
    }
    if (ca.length !== cb.length) return ca.length < cb.length ? -1 : 1;
    return a < b ? -1 : 1;
  },
});

(async () => {
  // Element 连接状态契约：挂载/移除祖先/重新挂载/清空父容器 true/false/true/false
  {
    const wrap = new Element('div');
    const inner = new Element('div');
    wrap.appendChild(inner);
    document.body.appendChild(wrap);
    assert.equal(inner.isConnected, true, '挂载后 isConnected');
    wrap.remove();
    assert.equal(inner.isConnected, false, '移除祖先 isConnected');
    document.body.appendChild(wrap);
    assert.equal(inner.isConnected, true, '重新挂载 isConnected');
    wrap.textContent = '';
    assert.equal(inner.isConnected, false, '清空父容器 isConnected');
    wrap.remove();
  }
  await controller.openCreate(dataset, 1);
  let form = find(document.body, n => n.tag === 'form');
  const name = find(form,n=>n.name==='name'); name.value='vision test';
  assert.equal(find(form,n=>n.name==='dataset_hash').value, dataset.dataset_hash);
  const submit = find(form,n=>n.type==='submit');
  // plan T5：只读预检（valid != runnable）——不提交、不运行，只展示
  const preflightBtn = find(form, n => n.tag === 'button' && n.textContent === '预检');
  assert.ok(preflightBtn, '发起实验弹窗提供预检入口');
  await preflightBtn.handlers.click();
  assert.equal(preflightCalls.length, 1, '预检只读调用');
  assert.ok(form.textContent.includes('预检通过'), '预检通过展示分母与 Judge 调用数');
  assert.ok(form.textContent.includes('12 项'), '展示目标项数');
  preflightRunnable = false;
  await preflightBtn.handlers.click();
  assert.ok(form.textContent.includes('预检未通过'), 'blocked 展示阻塞原因');
  assert.ok(form.textContent.includes('cli'), '阻塞原因含通道名');
  preflightRunnable = true;
  await form.handlers.submit({preventDefault(){}});
  assert.equal(submissions.length,1);
  assert.equal(submissions[0].dataset_id,'agent-e2e-v1');
  assert.equal(submissions[0].replicates,1);
  assert.equal(submissions[0].evaluator_set.length,1,'多个正确性版本最多默认选择一个');
  assert.equal(submissions[0].evaluator_set[0].definition_version,'experiment-v2','优先选择当前 Judge 对应版本');
  assert.match(form.textContent,/network/);
  assert.equal(name.value,'vision test');
  const key = submissions[0].request_key;
  failSubmission=false;
  await form.handlers.submit({preventDefault(){}});
  assert.equal(submissions[1].request_key,key,'网络重试必须复用 key');
  assert.deepEqual(navigations, ['/evaluations/executions/execution-one'], '启动成功跳转详情页');
  assert.equal(detailCalls, 0);
  controller.deactivate(); // 记录器不会切换视图，手动模拟离开
  assert.equal(form.isConnected, false);
  // 发起实验只允许最新版本契约：flat items 按 dataset_id 聚合取自然序最大
  // 版本，invalid 与非 agent_run 目标排除；数据集页预选传的即最新版本，
  // 仍按 id/version 精确匹配
  const realListDatasets = api.listDatasets.bind(api);
  api.listDatasets = async () => ({ items: [
    dataset,
    { dataset_id: 'agent-e2e-v1', dataset_version: '2', dataset_hash: 'b'.repeat(64), target_kind: 'agent_run', case_count: 2, status: 'valid' },
    { dataset_id: 'agent-e2e-v1', dataset_version: '10', dataset_hash: 'z'.repeat(64), target_kind: 'agent_run', case_count: 3, status: 'valid' },
    { dataset_id: 'agent-e2e-v1', dataset_version: '3', dataset_hash: 'x', target_kind: 'agent_run', case_count: 1, status: 'invalid' },
    { dataset_id: 'other-retrieval', dataset_version: '1', dataset_hash: 'y'.repeat(64), target_kind: 'retrieval', case_count: 1, status: 'valid' },
  ] });
  await controller.openCreate(null, 1);
  const mvForm = find(document.body, n => n.tag === 'form');
  const datasetSelect = find(mvForm, n => n.name === 'dataset');
  assert.equal(datasetSelect.className, 'select-control', '数据集下拉须接入共享 .select-control 外观');
  const options = datasetSelect.children.filter(n => n.tag === 'option');
  assert.equal(options.length, 1, '同 ID 仅最新版本可选：agent-e2e-v1 只保留版本 10');
  assert.ok(options.some(o => o.textContent.includes('agent-e2e-v1 / 10')),
    '自然序比较下 10 > 9/2/1，取版本 10 而非字符串序最大');
  assert.ok(!options.some(o => /\/ 1 |\/ 2|\/ 3|other-retrieval/.test(o.textContent)),
    '历史版本、invalid 与 retrieval 不出现');
  datasetSelect.handlers.change();
  assert.equal(find(mvForm, n => n.name === 'dataset_hash').value, 'z'.repeat(64),
    '默认选中即最新版本，hash 随选项更新');
  // 数据集页入口：预选传最新版本 id/version，精确匹配后仍选中该版本
  await controller.openCreate({ dataset_id: 'agent-e2e-v1', dataset_version: '10' }, 1);
  const preForm = find(document.body, n => n.tag === 'form');
  assert.equal(find(preForm, n => n.name === 'dataset_hash').value, 'z'.repeat(64),
    '最新版本预选命中');
  find(preForm, n => n.tag === 'button' && n.textContent === '取消'
    && n.parentElement.className === 'providers-form__actions').handlers.click();
  await controller.openCreate(null, 1);
  const closeForm = find(document.body, n => n.tag === 'form');
  find(closeForm, n => n.tag === 'button' && n.textContent === '取消'
    && n.parentElement.className === 'providers-form__actions').handlers.click();
  api.listDatasets = realListDatasets;

  // plan-261125 T7：multi_target 正本推荐兜底链——当前 Judge 模型匹配优先，
  // 其次正本 v1（替换已删除的 experiment-v1 镜像回退死代码），再按指标兜底；
  // 提交真实版本
  const realExecCaps = api.getExecutionCapabilities;
  api.getExecutionCapabilities = async () => ({ ready: capabilitiesReady, judge_ready: capabilitiesReady,
    self_judge: true, judge_model: 'current-model',
    definitions: [
      { definition_id: 'agent.answer_correctness', definition_version: 'v3', metric_name: 'agent.answer_correctness', judge_model: 'other-model', executable: true },
      { definition_id: 'agent.answer_correctness', definition_version: 'v2', metric_name: 'agent.answer_correctness', judge_model: 'legacy-model', executable: true },
      { definition_id: 'agent.answer_correctness', definition_version: 'v1', metric_name: 'agent.answer_correctness', judge_model: 'legacy-model', executable: true },
    ] });
  await controller.openCreate(null, 1);
  const fallbackForm = find(document.body, n => n.tag === 'form');
  const fallbackChecks = findAll(fallbackForm, n => n.tag === 'input' && n.type === 'checkbox');
  const checkedFallback = fallbackChecks.filter(c => c.checked);
  assert.equal(checkedFallback.length, 1, '无当前 Judge 匹配时仍默认推荐一个评分器');
  assert.match(checkedFallback[0].parentElement.textContent, /v1/,
    '无当前 Judge 匹配时正本 v1 兜底优先于其他旧版本');
  await fallbackForm.handlers.submit({preventDefault(){}});
  assert.equal(submissions.length,3);
  assert.equal(submissions[2].evaluator_set[0].definition_version,'v1','提交真实正本版本');
  find(fallbackForm, n => n.tag === 'button' && n.textContent === '取消'
    && n.parentElement.className === 'providers-form__actions').handlers.click();
  // 按指标兜底：目录内无 v1 时取首个同指标候选
  api.getExecutionCapabilities = async () => ({ ready: capabilitiesReady, judge_ready: capabilitiesReady,
    self_judge: true, judge_model: 'current-model',
    definitions: [
      { definition_id: 'agent.answer_correctness', definition_version: 'v5', metric_name: 'agent.answer_correctness', judge_model: 'other-model', executable: true },
      { definition_id: 'agent.answer_correctness', definition_version: 'v4', metric_name: 'agent.answer_correctness', judge_model: 'legacy-model', executable: true },
    ] });
  await controller.openCreate(null, 1);
  const metricForm = find(document.body, n => n.tag === 'form');
  const metricPicked = findAll(metricForm, n => n.tag === 'input' && n.type === 'checkbox')
    .filter(c => c.checked);
  assert.equal(metricPicked.length, 1, '按指标兜底仍默认推荐一个评分器');
  assert.match(metricPicked[0].parentElement.textContent, /v5/, '无 v1 时按指标取首个候选');
  find(metricForm, n => n.tag === 'button' && n.textContent === '取消'
    && n.parentElement.className === 'providers-form__actions').handlers.click();
  api.getExecutionCapabilities = realExecCaps;

  // 场景数据集必需指标默认覆盖（预检 required_metrics 契约）：默认勾选
  // 除推荐兜底链正本外，还须覆盖选中数据集全部 case 的必需指标，否则
  // 默认态预检整单不可运行（全部 case 报"必需指标未覆盖"）
  api.getExecutionCapabilities = async () => ({ ready: capabilitiesReady, judge_ready: capabilitiesReady,
    self_judge: true, judge_model: 'current-model',
    definitions: [
      { definition_id: 'agent.answer_correctness', definition_version: 'v2', metric_name: 'agent.answer_correctness', method: 'llm_judge', judge_model: 'current-model', executable: true },
      { definition_id: 'agent.scenario_assertions', definition_version: 'v2', metric_name: 'agent.scenario_assertions', method: 'deterministic', judge_model: null, executable: true },
      { definition_id: 'agent.scenario_quality', definition_version: 'v3', metric_name: 'agent.scenario_quality', method: 'llm_judge', judge_model: 'legacy-model', executable: true },
      { definition_id: 'agent.scenario_quality', definition_version: 'v2', metric_name: 'agent.scenario_quality', method: 'llm_judge', judge_model: 'current-model', executable: true },
    ] });
  // 发起实验只允许最新版本后，切换重算改为跨数据集（各 ID 仅最新一版可选）
  const scenarioDatasets = [
    { dataset_id: 'agent-e2e-required', dataset_version: '2', dataset_hash: 'c'.repeat(64), target_kind: 'agent_run', case_count: 2, status: 'valid' },
    { dataset_id: 'agent-e2e-plain', dataset_version: '1', dataset_hash: 'd'.repeat(64), target_kind: 'agent_run', case_count: 1, status: 'valid' },
  ];
  api.listDatasets = async () => ({ items: scenarioDatasets });
  api.getDataset = async (id, version) => ({ dataset_id: id, dataset_version: version, cases: id === 'agent-e2e-required'
    ? [
      { case_id: 'case-a', scenario: { required_metrics: { '质量核验': 'agent.scenario_quality', '断言核验': 'agent.scenario_assertions' } } },
      { case_id: 'case-b', scenario: null },
    ]
    : [] });
  await controller.openCreate(null, 1);
  const scenarioForm = find(document.body, n => n.tag === 'form');
  const scenarioChecked = findAll(scenarioForm, n => n.tag === 'input' && n.type === 'checkbox').filter(c => c.checked);
  assert.equal(scenarioChecked.length, 3, '默认勾选覆盖必需指标：正本推荐 + 两个必需指标定义');
  assert.ok(scenarioChecked.some(c => /scenario_quality \/ v2/.test(c.parentElement.textContent)),
    '必需指标定义优先当前 Judge 匹配版本');
  assert.ok(scenarioChecked.some(c => /scenario_assertions/.test(c.parentElement.textContent)),
    '确定性必需指标同样默认勾选');
  // 切换数据集后默认勾选随该数据集必需指标重算（无必需指标的数据集保留正本推荐与全部确定性评分器）
  const scenarioSelect = find(scenarioForm, n => n.name === 'dataset');
  scenarioSelect.value = '1';
  scenarioSelect.handlers.change();
  await new Promise(resolve => setImmediate(resolve));
  const switchedChecked = findAll(scenarioForm, n => n.tag === 'input' && n.type === 'checkbox').filter(c => c.checked);
  assert.equal(switchedChecked.length, 2, '版本 2 无必需指标时保留正本推荐与全部确定性评分器');
  assert.ok(switchedChecked.some(c => /scenario_assertions/.test(c.parentElement.textContent)),
    '确定性评分器零 Judge 成本，默认勾选不依赖必需指标');
  scenarioSelect.value = '0';
  scenarioSelect.handlers.change();
  await new Promise(resolve => setImmediate(resolve));
  const restoredChecked = findAll(scenarioForm, n => n.tag === 'input' && n.type === 'checkbox').filter(c => c.checked);
  assert.equal(restoredChecked.length, 3, '切回带必需指标的数据集后默认覆盖恢复');
  await scenarioForm.handlers.submit({preventDefault(){}});
  assert.equal(submissions.length, 4);
  assert.equal(submissions[3].evaluator_set.length, 3, '提交评分器集合覆盖必需指标');
  api.listDatasets = () => ({ items: [dataset] });
  delete api.getDataset;
  api.getExecutionCapabilities = realExecCaps;

  // 详情页面化：终态渲染字段口径与原详情一致，返回列表走 navigatePath
  controller.deactivate(); // 清除此前 scenarioForm
  phase='completed';
  const detailBody = detailBodyWithHeader();
  document.body.appendChild(detailBody);
  await controller.renderDetailPage(detailBody, 'execution-one', 1);
  assert.ok(detailBody.textContent.includes('执行完成'));
  assert.ok(detailBody.textContent.includes('已登记保留'), '详情展示保留账目状态');
  assert.ok(detailBody.textContent.includes('保留登记:2'), '展示保留登记数量');
  assert.ok(!find(detailBody, n => n.className === 'error-state'), '终态无错误态');
  assert.ok(detailBody.textContent.includes('<script>unsafe</script>'), '回答按文本渲染');
  assert.ok(find(detailBody.evaluationsHeaderActions, n => n.tag === 'button' && n.textContent === '返回列表'), '详情页 Header 提供返回列表');
  const backBtn = find(detailBody.evaluationsHeaderActions, n => n.tag === 'button' && n.textContent === '返回列表');
  backBtn.handlers.click();
  assert.ok(navigations.includes('/evaluations/executions'), '返回列表跳转列表页');
  assert.ok(!find(detailBody, n => n.tag === 'button' && n.textContent === '查看实验结果'), '详情页不提供实验结果入口');
  assert.equal(timers.length, 0, '终态不再安排轮询');

  // 详情页生命周期：离场后迟到响应（成功或失败）均不得改写 DOM 或残留定时器
  const baseGetExecution = api.getExecution;
  const raceData = () => ({ execution_id: 'execution-one', phase: 'completed', experiment_id: 'experiment-one',
    quality_counts: { value: 1, skipped: 0, error: 0, pending: 0 },
    report: { release: { state: 'retention_registered', retained: 1, cleanup_failed: 0 }, items: [] } });
  let releaseRace = null, rejectRace = null, raceCalls = 0;
  api.getExecution = () => new Promise((resolve, reject) => { raceCalls++; releaseRace = resolve; rejectRace = reject; });
  const raceBody = new Element('div');
  document.body.appendChild(raceBody);
  const racePending = controller.renderDetailPage(raceBody, 'execution-one', 1);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(raceCalls, 1, '详情页挂载即发起首查');
  const raceChildren = raceBody.children.length;
  // 快照内容节点与整树文本：迟到响应写入的是旧 content 子节点，仅数子节点数不敏感
  const raceContent = raceBody.children[raceChildren - 1];
  const raceContentText = raceContent.textContent;
  const raceBodyText = raceBody.textContent;
  raceBody.remove();
  releaseRace(raceData());
  await racePending;
  assert.equal(raceBody.children.length, raceChildren, '移除容器后迟到成功响应不改写 DOM');
  assert.equal(raceContent.textContent, raceContentText, '移除容器后迟到成功响应不得改写内容节点');
  assert.equal(raceBody.textContent, raceBodyText, '移除容器后迟到成功响应不得改写整树文本');
  assert.equal(timers.length, 0, '移除容器后不安排轮询');
  const raceBody2 = new Element('div');
  document.body.appendChild(raceBody2);
  const racePending2 = controller.renderDetailPage(raceBody2, 'execution-one', 1);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(raceCalls, 2, '再次挂载发起新首查');
  const raceChildren2 = raceBody2.children.length;
  const raceContent2 = raceBody2.children[raceChildren2 - 1];
  const raceContentText2 = raceContent2.textContent;
  const raceBodyText2 = raceBody2.textContent;
  controller.deactivate();
  releaseRace(raceData());
  await racePending2;
  assert.equal(raceBody2.children.length, raceChildren2, 'deactivate 后迟到成功响应不改写 DOM');
  assert.equal(raceContent2.textContent, raceContentText2, 'deactivate 后迟到成功响应不得改写内容节点');
  assert.equal(raceBody2.textContent, raceBodyText2, 'deactivate 后迟到成功响应不得改写整树文本');
  assert.equal(timers.length, 0, 'deactivate 后不残留定时器');
  const raceBody3 = new Element('div');
  document.body.appendChild(raceBody3);
  const racePending3 = controller.renderDetailPage(raceBody3, 'execution-one', 1);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(raceCalls, 3);
  const raceChildren3 = raceBody3.children.length;
  raceBody3.remove();
  rejectRace(new Error('late boom'));
  await racePending3;
  assert.equal(raceBody3.children.length, raceChildren3, '移除容器后迟到失败不改写 DOM');
  assert.ok(!find(raceBody3, n => n.className === 'error-state'), '离场后迟到失败不写错误态');
  assert.equal(timers.length, 0, '离场后迟到失败不残留定时器');
  // 未连接容器与非当前 token：零请求零渲染
  const idleCalls = raceCalls;
  const detached = new Element('div');
  await controller.renderDetailPage(detached, 'execution-one', 1);
  assert.equal(raceCalls, idleCalls, '未连接容器零请求');
  assert.equal(detached.children.length, 0, '未连接容器不渲染');
  active = false;
  const staleBody = new Element('div');
  document.body.appendChild(staleBody);
  await controller.renderDetailPage(staleBody, 'execution-one', 1);
  assert.equal(raceCalls, idleCalls, '非当前 token 零请求');
  assert.equal(staleBody.children.length, 0, '非当前 token 不渲染');
  active = true;
  api.getExecution = baseGetExecution;

  // 非终态轮询：queued/running/scoring 首查各只挂一个定时器；挂起回调的
  // GET 期间旧结果仍在、无新增定时器；返回非终态后旧字段被替换且只有一份内容
  for (const pollPhase of ['queued', 'running', 'scoring']) {
    phase = pollPhase;
    // 迭代开始恢复基线桩：上一轮遗留的挂起桩会吞掉本轮首查，导致
    // renderDetailPage 永不返回、harness 静默退出
    api.getExecution = baseGetExecution;
    const loopBody = new Element('div');
    document.body.appendChild(loopBody);
    await controller.renderDetailPage(loopBody, 'execution-one', 1);
    assert.equal(timers.length, 1, pollPhase + ' 首查只挂一个轮询定时器');
    const tick = timers.shift();
    let releasePoll = null, pollCalls = 0;
    api.getExecution = () => new Promise(resolve => { pollCalls++; releasePoll = resolve; });
    const tickPending = tick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(pollCalls, 1, pollPhase + ' 回调触发一次轮询请求');
    assert.equal(timers.length, 0, '轮询请求挂起期间无可执行定时器');
    assert.ok(loopBody.textContent.includes('执行ID:execution-one'), '轮询挂起期间旧结果仍在');
    releasePoll({ execution_id: 'execution-one', phase: pollPhase, quality_counts: { value: 3, error: 1, skipped: 0, pending: 1 }, report: {} });
    await tickPending;
    assert.ok(loopBody.textContent.includes('有效评分:3'), pollPhase + ' 轮询后旧字段被新结果替换');
    const idRows = findAll(loopBody, n => n.className === 'policy-item' && n.textContent.indexOf('执行ID:') === 0).length;
    assert.equal(idRows, 1, pollPhase + ' 轮询只保留一份内容');
    assert.equal(timers.length, 1, pollPhase + ' 返回非终态后仍只有一个定时器');
    loopBody.remove();
  }
  api.getExecution = baseGetExecution;
  // 终态收尾：completed/failed/interrupted 均不再安排轮询
  for (const endPhase of ['completed', 'failed', 'interrupted']) {
    phase = endPhase;
    const endBody = new Element('div');
    document.body.appendChild(endBody);
    await controller.renderDetailPage(endBody, 'execution-one', 1);
    assert.equal(timers.length, 0, endPhase + ' 终态不安排轮询');
    endBody.remove();
  }
  // release_pending 属释放账目状态，不改变终态判定
  api.getExecution = async () => ({ execution_id: 'execution-one', phase: 'completed',
    quality_counts: {}, report: { release: { state: 'release_pending' } } });
  const rpBody = new Element('div');
  document.body.appendChild(rpBody);
  await controller.renderDetailPage(rpBody, 'execution-one', 1);
  assert.ok(rpBody.textContent.includes('待释放'), 'release_pending 状态展示');
  assert.equal(timers.length, 0, 'release_pending 不改变终态判定');
  api.getExecution = baseGetExecution;
  // 未知 phase 视为终态，原样展示且不轮询
  phase = 'mystery';
  const mysteryBody = new Element('div');
  document.body.appendChild(mysteryBody);
  await controller.renderDetailPage(mysteryBody, 'execution-one', 1);
  assert.ok(mysteryBody.textContent.includes('mystery'), '未知 phase 原样展示');
  assert.equal(timers.length, 0, '未知 phase 视为终态不轮询');
  phase = 'completed';
  // 富字段渲染：分组/绑定/派生用例/原因/截断/证据不可用/错误码/质量计数
  api.getExecution = async () => ({ execution_id: 'rich-one', phase: 'failed', error_code: 'execution_invalid',
    quality_counts: { value: 2, error: 1, skipped: 3, pending: 4 },
    report: { cleanup_failures: 1, release: { state: 'release_failed', retained: 5, cleanup_failed: 2 },
      items: [
        { item_id: 'it-1', outcome: 'failed', failure_reason: '断言失败', answer: 'partial answer', answer_truncated: true },
        { case_id: 'it-2', outcome: 'skipped', skip_reason: '依赖缺失', evidence_unavailable: true },
      ] },
    comparison_groups: { groups: [
      { scope: 'session', profile: 'p1', fixture: 'f1', bindings: ['kb: kb-v1'], case_ids: ['c1', 'c2'], derived_case_ids: ['c1-d'], note: '口径不同' },
      { scope: 'global', case_ids: [], derived_case_ids: [] },
    ], reasons: ['版本不一致', '样本数不足'] } });
  const richBody = new Element('div');
  document.body.appendChild(richBody);
  await controller.renderDetailPage(richBody, 'execution-one', 1);
  assert.equal(timers.length, 0, '失败终态不轮询');
  assert.ok(richBody.textContent.includes('有效评分:2'), '有效评分计数');
  assert.ok(richBody.textContent.includes('评分异常:1'), '评分异常计数');
  assert.ok(richBody.textContent.includes('跳过评分:3'), '跳过评分计数');
  assert.ok(richBody.textContent.includes('待评分:4'), '待评分计数');
  assert.ok(richBody.textContent.includes('清理失败:1'), '清理失败计数');
  assert.ok(richBody.textContent.includes('释放失败（可恢复）'), '释放失败状态展示');
  assert.ok(richBody.textContent.includes('保留登记:5'), '保留登记数量');
  assert.ok(richBody.textContent.includes('释放失败项:2'), '释放失败项数量');
  assert.ok(richBody.textContent.includes('execution_invalid'), '错误码展示');
  assert.ok(richBody.textContent.includes('断言失败'), '失败原因展示');
  assert.ok(richBody.textContent.includes('依赖缺失'), '跳过原因展示');
  assert.ok(richBody.textContent.includes('回答展示已截断，请查看实验结果。'), '截断提示展示');
  assert.ok(richBody.textContent.includes('回答证据已不可用。'), '证据不可用提示展示');
  assert.ok(richBody.textContent.includes('比较分组'), '分组标题展示');
  assert.ok(richBody.textContent.includes('绑定: kb: kb-v1'), '分组绑定展示');
  assert.ok(richBody.textContent.includes('c1-d'), '派生用例展示');
  assert.ok(richBody.textContent.includes('口径不同'), '分组备注展示');
  assert.ok(richBody.textContent.includes('版本不一致；样本数不足。'), '不可比原因展示');
  assert.equal(findAll(richBody, n => n.tag === 'script').length, 0, '不得出现 script 元素');
  // 分区结构：标题序列/首节点/字段归属（spec-270102 AC1/AC2）
  const contentNode = richBody.children[0];
  const isTitle = n => n.className === 'evaluations-block-title';
  const titleTexts = node => node.children.filter(isTitle).map(n => n.textContent);
  const sequence = node => node.children.map(n => [n.tag, n.className, n.textContent]);
  const row = text => ['div', 'policy-item', text];
  const note = text => ['div', 'evaluations-note', text];
  const heading = text => ['div', 'evaluations-block-title', text];
  const answerNode = text => ['pre', 'evaluations-dataset-content', text];
  const meaning = note('执行完成表示流程已结束，不代表回答质量通过。');
  const truncated = note('回答展示已截断，请查看实验结果。');
  const unavailable = note('回答证据已不可用。');
  const zeroSummary = id => [heading('汇总信息'), row('执行ID:' + id), row('状态:执行完成'), meaning,
    row('有效评分:0'), row('评分异常:0'), row('跳过评分:0'), row('待评分:0')];
  assert.deepEqual(titleTexts(contentNode),
    ['汇总信息', '逐用例结果', '用例 it-1', '用例 it-2', '比较分组'], '分区标题序列');
  assert.equal(contentNode.className, 'policy-list');
  assert.deepEqual(sequence(contentNode), [
    heading('汇总信息'), row('执行ID:rich-one'), row('状态:执行失败'), meaning,
    ['div', 'error-state', 'execution_invalid'],
    row('有效评分:2'), row('评分异常:1'), row('跳过评分:3'), row('待评分:4'),
    row('清理失败:1'), row('资源释放:释放失败（可恢复）'), row('保留登记:5'), row('释放失败项:2'),
    heading('逐用例结果'), heading('用例 it-1'), row('执行结果:failed'), row('原因:断言失败'),
    answerNode('partial answer'), truncated,
    heading('用例 it-2'), row('执行结果:skipped'), row('原因:依赖缺失'), unavailable,
    heading('比较分组'), row('分组:session / p1 / f1 / 绑定: kb: kb-v1'), row('用例:c1, c2'),
    row('派生用例（单列）:c1-d'), note('口径不同'), row('分组:global'), row('用例:'),
    note('版本不一致；样本数不足。'),
  ], 'AC1/2/5 正文直接子节点逐项匹配，含全部标题和节间字段');
  api.getExecution = baseGetExecution;
  // 用例标识优先级/缺失/重复小节标题（spec-270102 AC3）
  api.getExecution = async () => ({ execution_id: 'edge-one', phase: 'completed',
    quality_counts: {}, report: { items: [
      { item_id: 'dup', case_id: 'dup-case', outcome: 'succeeded', answer: '比较分组' },
      { item_id: 'dup', case_id: 'dup-case', outcome: 'failed', failure_reason: 'x', skip_reason: 'ignored' },
      { outcome: 'skipped', failure_reason: '', skip_reason: 'y', answer: '', answer_truncated: true, evidence_unavailable: true },
    ] }, comparison_groups: { groups: [ { scope: 'session', case_ids: ['c1'] } ], reasons: [] } });
  const edgeBody = new Element('div');
  document.body.appendChild(edgeBody);
  await controller.renderDetailPage(edgeBody, 'execution-one', 1);
  assert.deepEqual(sequence(edgeBody.children[0]), [
    ...zeroSummary('edge-one'), heading('逐用例结果'),
    heading('用例 dup'), row('执行结果:succeeded'), answerNode('比较分组'),
    heading('用例 dup'), row('执行结果:failed'), row('原因:x'),
    heading('用例'), row('执行结果:skipped'), row('原因:y'), truncated, unavailable,
    heading('比较分组'), row('分组:session'), row('用例:c1'),
  ], '重复标题按位置绑定结果，回答同名不分节，原因取首个真值，两提示独立');
  api.getExecution = baseGetExecution;
  // items 缺失三态：只去掉逐用例区；比较分组独立性（spec-270102 AC4/AC5）
  const missingVariants = [
    { execution_id: 'm1', phase: 'completed', report: { items: [], cleanup_failures: 0,
      release: { state: 'release_pending', retained: 0, cleanup_failed: 0 } },
      comparison_groups: { groups: [ { scope: 'global', case_ids: [] } ], reasons: [] } },
    { execution_id: 'm2', phase: 'completed', report: {},
      comparison_groups: { groups: [ { scope: 'global', case_ids: [] } ] } },
    { execution_id: 'm4', phase: 'completed' },
    { execution_id: 'm3', phase: 'completed', report: null, comparison_groups: { groups: [], reasons: ['版本不一致'] } },
  ];
  for (const payload of missingVariants) {
    api.getExecution = async () => payload;
    const mBody = new Element('div');
    document.body.appendChild(mBody);
    await controller.renderDetailPage(mBody, 'execution-one', 1);
    const expected = zeroSummary(payload.execution_id);
    if (payload.execution_id === 'm1') expected.push(row('资源释放:待释放'));
    if (['m1', 'm2'].includes(payload.execution_id)) {
      expected.push(heading('比较分组'), row('分组:global'), row('用例:'));
    }
    assert.deepEqual(sequence(mBody.children[0]), expected, '空数据正文及比较分组边界 ' + payload.execution_id);
  }
  api.getExecution = baseGetExecution;
  // 无比较分组时逐用例区仍完整（spec-270102 AC3 末句）
  api.getExecution = async () => ({ execution_id: 'edge-nocmp', phase: 'completed',
    quality_counts: {}, report: { items: [ { item_id: 'solo', outcome: 'succeeded', answer: '第一行\n第二行' } ] } });
  const noCmpBody = new Element('div');
  document.body.appendChild(noCmpBody);
  await controller.renderDetailPage(noCmpBody, 'execution-one', 1);
  assert.deepEqual(sequence(noCmpBody.children[0]), [...zeroSummary('edge-nocmp'),
    heading('逐用例结果'), heading('用例 solo'), row('执行结果:succeeded'), answerNode('第一行\n第二行')],
    '无比较分组，末节到正文末尾且保留换行');
  api.getExecution = baseGetExecution;
  // 轮询从有用例切换至无用例：旧小节消失、汇总标题仅一个（spec-270102 AC6）
  phase = 'running';
  let pollItems = [{ case_id: 'p1', outcome: 'succeeded' }];
  api.getExecution = async () => { detailCalls++; return { execution_id: 'execution-one', phase,
    quality_counts: {}, report: { items: pollItems } }; };
  const pollBody = detailBodyWithHeader();
  document.body.appendChild(pollBody);
  await controller.renderDetailPage(pollBody, 'execution-one', 1);
  assert.equal(timers.length, 1, '非终态挂轮询定时器');
  assert.deepEqual(titleTexts(pollBody.children[0]), ['汇总信息', '逐用例结果', '用例 p1']);
  pollItems = [];
  const pollTimer = timers.shift();
  phase = 'completed';
  await pollTimer();
  assert.deepEqual(sequence(pollBody.children[0]), zeroSummary('execution-one'), '终态清除全部旧字段');
  assert.equal(timers.length, 0, '下一次挂载前检查终态停轮询');
  api.getExecution = baseGetExecution;
  const checkFailure = (body, message) => {
    const kids = body.children[0].children;
    assert.equal(kids.length, 2);
    assert.equal(kids[0].className, 'error-state');
    assert.equal(kids[0].textContent, '执行详情加载失败：' + message);
    assert.equal(kids[1].tag, 'button');
    assert.equal(kids[1].textContent, '重新加载');
  };
  const checkRecovery = body => {
    const current = body.children[0];
    assert.deepEqual(titleTexts(current), ['汇总信息', '逐用例结果', '用例 one']);
    assert.ok(!find(current, n => n.className === 'error-state' || n.tag === 'button'));
  };
  // 详情页不渲染底部动作按钮：非终态仅保留轮询，无实验结果入口
  phase = 'running';
  const expBody = detailBodyWithHeader();
  document.body.appendChild(expBody);
  await controller.renderDetailPage(expBody, 'execution-one', 1);
  assert.equal(timers.length, 1, '非终态挂轮询定时器');
  assert.ok(!find(expBody, n => n.tag === 'button' && n.textContent === '查看实验结果'), '非终态无实验结果入口');
  assert.deepEqual(findAll(expBody.evaluationsHeaderActions, n => n.tag === 'button').map(n => n.textContent), ['返回列表'], '详情页仅保留 Header 右上角返回列表按钮');
  assert.equal(findAll(expBody, n => n.tag === 'button').length, 0, '详情正文不渲染动作按钮');
  const expTimer = timers.shift();
  phase = 'completed';
  const callsBeforeExp = detailCalls;
  await expTimer();
  assert.equal(detailCalls, callsBeforeExp + 1, '轮询按期触发更新');
  assert.ok(expBody.textContent.includes('执行完成'), '轮询后详情仍更新');
  assert.equal(timers.length, 0, '终态停止轮询');
  expBody.remove();

  // 首查失败恢复：错误态提供重新加载与返回列表，恢复到终态后无轮询
  const recoverGetExecution = api.getExecution;
  let failDetail = true;
  api.getExecution = async () => { if (failDetail) throw new Error('boom'); return recoverGetExecution(); };
  phase = 'scoring';
  const errBody = detailBodyWithHeader();
  document.body.appendChild(errBody);
  await controller.renderDetailPage(errBody, 'execution-one', 1);
  assert.equal(timers.length, 0, '失败停止自动轮询');
  assert.ok(find(errBody, n => n.className === 'error-state'), '失败渲染错误态');
  const reloadBtn = find(errBody, n => n.tag === 'button' && n.textContent === '重新加载');
  assert.ok(reloadBtn, '错误态提供重新加载');
  assert.ok(find(errBody.evaluationsHeaderActions, n => n.textContent === '返回列表' && n.tag === 'button'));
  checkFailure(errBody, 'boom');
  failDetail = false;
  phase = 'completed';
  await reloadBtn.handlers.click();
  assert.ok(errBody.textContent.includes('执行完成'), '重试后恢复详情');
  checkRecovery(errBody);
  assert.ok(find(errBody.evaluationsHeaderActions, n => n.tag === 'button' && n.textContent === '返回列表'), '错误态保留返回列表');
  assert.equal(timers.length, 0, '恢复到终态后无轮询定时器');
  api.getExecution = recoverGetExecution;
  // 首查 404：不导航、无计时器，重试仅增加一次原 ID 请求
  const nfGetExecution = api.getExecution;
  const nfQueriedIds = [];
  let notFound = true;
  const navBefore404 = navigations.length;
  api.getExecution = async executionId => {
    nfQueriedIds.push(executionId);
    if (notFound) throw new Error('not_found');
    return nfGetExecution();
  };
  phase = 'completed';
  const nfBody = new Element('div');
  document.body.appendChild(nfBody);
  await controller.renderDetailPage(nfBody, 'execution-one', 1);
  assert.equal(timers.length, 0, '404 首查无计时器');
  assert.equal(navigations.length, navBefore404, '404 首查不导航');
  assert.ok(find(nfBody, n => n.className === 'error-state'), '404 渲染错误态');
  checkFailure(nfBody, 'not_found');
  assert.ok(nfBody.textContent.includes('not_found'), '404 错误信息展示');
  const nfBtn = find(nfBody, n => n.tag === 'button' && n.textContent === '重新加载');
  assert.ok(nfBtn, '404 提供重新加载');
  notFound = false;
  await nfBtn.handlers.click();
  assert.deepEqual(nfQueriedIds, ['execution-one', 'execution-one'], '重试仅增加一次原 ID 请求');
  assert.ok(nfBody.textContent.includes('执行完成'), '404 重试恢复详情');
  checkRecovery(nfBody);
  api.getExecution = nfGetExecution;
  // 轮询回调失败：无计时器、不导航；重试返回 running 恢复定时器；
  // deactivate 后队列为空，旧回调手工调用不增加请求
  const sfGetExecution = api.getExecution;
  let failNext = false;
  api.getExecution = async () => { if (failNext) throw new Error('poll boom'); return sfGetExecution(); };
  phase = 'scoring';
  const sfBody = new Element('div');
  document.body.appendChild(sfBody);
  await controller.renderDetailPage(sfBody, 'execution-one', 1);
  assert.equal(timers.length, 1, 'scoring 首查挂定时器');
  const sfTimer = timers.shift();
  failNext = true;
  const navBeforeSf = navigations.length;
  await sfTimer();
  assert.equal(timers.length, 0, '轮询失败停止计时器');
  assert.equal(navigations.length, navBeforeSf, '轮询失败不导航');
  assert.ok(find(sfBody, n => n.className === 'error-state'), '轮询失败渲染错误态');
  checkFailure(sfBody, 'poll boom');
  const sfBtn = find(sfBody, n => n.tag === 'button' && n.textContent === '重新加载');
  assert.ok(sfBtn, '轮询失败提供重新加载');
  failNext = false;
  phase = 'running';
  await sfBtn.handlers.click();
  checkRecovery(sfBody);
  assert.equal(timers.length, 1, '重试返回 running 恢复一个定时器');
  const savedTimer = timers.shift();
  controller.deactivate();
  assert.equal(timers.length, 0, 'deactivate 后定时器队列为空');
  const sfCalls = detailCalls;
  await savedTimer();
  assert.equal(detailCalls, sfCalls, '离场后旧回调手工调用不增加请求');
  api.getExecution = sfGetExecution;
  phase = 'completed';

  // 执行记录列表：无手动刷新按钮，不渲染区块标题行（入口名即执行任务，标题冗余）；
  // 共享 pagerBar 始终占位——首页无 next_cursor 时下一页禁用而非隐藏。
  const listBody = new Element('div');
  await controller.renderList(listBody, 1);
  assert.ok(!listBody.textContent.includes('实验执行'), '列表页不再渲染实验执行区块标题');
  assert.equal(find(listBody, n => n.className === 'evaluations-block-title'), undefined,
    '列表页不挂载 blockTitle 行组件');
  assert.ok(!listBody.textContent.includes('刷新执行记录'), '手动刷新按钮应删除，Tab 重入即重新加载');
  assert.equal(listCalls.at(-1).limit, 20, '统一每页 20 条');
  assert.equal(listCalls.at(-1).cursor, undefined, '首页请求无游标');
  const homePager = find(listBody, n => n.className === 'evaluations-pager');
  assert.ok(homePager, '首页仍渲染共享 evaluations-pager');
  assert.match(homePager.textContent, /第 1\/7 页/, '执行任务使用后端总页数');
  const homeNext = find(homePager, n => n.tag === 'button' && n.textContent === '下一页');
  const homePrev = find(homePager, n => n.tag === 'button' && n.textContent === '上一页');
  assert.equal(homeNext.disabled, true, '无 next_cursor 时下一页禁用占位');
  assert.equal(homePrev.disabled, true, '首页上一页禁用占位');
  // next_cursor 存在时下一页可用，点击携带游标入栈
  listCursor = 'tok2';
  await controller.renderList(listBody, 1);
  const pager = find(listBody, n => n.className === 'evaluations-pager');
  assert.ok(pager, '分页按钮统一收纳进 evaluations-pager');
  const nextBtn = find(listBody, n => n.tag === 'button' && n.textContent === '下一页');
  assert.ok(nextBtn, '分页文案与评估结果列表一致');
  assert.equal(nextBtn.disabled, false);
  await nextBtn.handlers.click();
  assert.equal(listCalls.at(-1).cursor, 'tok2', '下一页携带 next_cursor');
  assert.equal(listCalls.at(-1).limit, 20);
  // 第 2 页出现可用上一页，点击从游标栈回退到无游标首页
  const prevBtn = find(listBody, n => n.tag === 'button' && n.textContent === '上一页');
  assert.ok(prevBtn);
  assert.equal(prevBtn.disabled, false);
  await prevBtn.handlers.click();
  assert.equal(listCalls.at(-1).cursor, undefined, '上一页从栈回退到首页');
  // 视图入口 renderList 重置回首页（生命周期合同）
  listCursor = 'tok3';
  await nextBtn.handlers.click();
  assert.equal(listCalls.at(-1).cursor, 'tok2');
  await controller.renderList(listBody, 1);
  assert.equal(listCalls.at(-1).cursor, undefined, '重入视图回第 1 页');
  // 加载失败：清空旧内容并提供重试入口，重试后恢复
  failList = true;
  await controller.renderList(listBody, 1);
  assert.ok(find(listBody, n => n.className === 'error-state'), '失败渲染错误态');
  const retryBtn = find(listBody, n => n.tag === 'button' && n.textContent === '重试');
  assert.ok(retryBtn, '错误态可重试');
  failList = false;
  await retryBtn.handlers.click();
  assert.ok(listBody.textContent.includes('vision test'), '重试后恢复列表');
  // 列表行入口页面化：执行详情按钮跳详情页 URL，旧"查看执行"弹窗入口不复存在
  const rowDetailBtn = findAll(listBody, n => n.tag === 'button' && n.textContent === '执行详情').pop();
  assert.ok(rowDetailBtn, '列表行提供执行详情按钮');
  assert.ok(!listBody.textContent.includes('查看执行'), '查看执行入口已弃用');
  navigations.length = 0;
  rowDetailBtn.handlers.click();
  assert.deepEqual(navigations, ['/evaluations/executions/execution-one'], '详情按钮跳转详情页');
  // 列表行实验详情入口：关联实验存在时追加实验详情按钮，跳实验详情深链页
  const rowExperimentBtn = findAll(listBody, n => n.tag === 'button' && n.textContent === '实验详情').pop();
  assert.ok(rowExperimentBtn, '列表行提供实验详情按钮');
  navigations.length = 0;
  rowExperimentBtn.handlers.click();
  assert.deepEqual(navigations, ['/evaluations/experiments/experiment-one'], '实验详情按钮跳实验详情页');
  // 无关联实验行：不构造实验详情按钮，仅保留执行详情
  api.listExecutions = async () => ({ items: [{ execution_id: 'execution-two', name: 'cli direct', dataset_id: 'agent-e2e-v1', dataset_version: '1', phase }], next_cursor: '', total_pages: 1 });
  await controller.renderList(listBody, 1);
  assert.ok(!listBody.textContent.includes('实验详情'), '无关联实验行不提供实验详情按钮');
  assert.ok(find(listBody, n => n.tag === 'button' && n.textContent === '执行详情'), '无关联实验行保留执行详情按钮');

  // 提交竞态：成功响应到达前取消或离开，均不导航、不报错
  const raceCreateExecution = api.createExecution;
  let releaseCreate = null, rejectCreate = null;
  api.createExecution = body => {
    submissions.push(JSON.parse(JSON.stringify(body)));
    return new Promise((resolve, reject) => { releaseCreate = resolve; rejectCreate = reject; });
  };
  const navBeforeCreateRace = navigations.length;
  await controller.openCreate(dataset, 1);
  const cancelRaceForm = find(document.body, n => n.tag === 'form');
  find(cancelRaceForm, n => n.name === 'name').value = 'race cancel';
  const cancelRacePending = cancelRaceForm.handlers.submit({ preventDefault(){} });
  await new Promise(resolve => setImmediate(resolve));
  find(cancelRaceForm, n => n.tag === 'button' && n.textContent === '取消'
    && n.parentElement.className === 'providers-form__actions').handlers.click();
  assert.equal(cancelRaceForm.isConnected, false, '取消后表单已断开');
  releaseCreate({ execution_id: 'execution-one', phase: 'queued' });
  await cancelRacePending;
  assert.equal(navigations.length, navBeforeCreateRace, '提交中取消不导航');
  assert.ok(!cancelRaceForm.textContent.includes('提交失败'), '提交中取消不写错误');
  await controller.openCreate(dataset, 1);
  const leaveRaceForm = find(document.body, n => n.tag === 'form');
  find(leaveRaceForm, n => n.name === 'name').value = 'race leave';
  const leaveRacePending = leaveRaceForm.handlers.submit({ preventDefault(){} });
  await new Promise(resolve => setImmediate(resolve));
  controller.deactivate();
  rejectCreate(new Error('network down'));
  await leaveRacePending;
  assert.equal(navigations.length, navBeforeCreateRace, '提交中离开不导航');
  assert.ok(!leaveRaceForm.textContent.includes('提交失败'), '提交中离开不写错误');
  assert.equal(leaveRaceForm.isConnected, false, '离开后表单已断开');
  // 成功响应无法定位详情（无 ID/空白/含斜杠/保留段）：提示兜底、零导航、仅一次 POST
  for (const badId of [undefined, '', '   ', 'a/b', 'capabilities', '.', '..']) {
    await controller.openCreate(dataset, 1);
    const badForm = find(document.body, n => n.tag === 'form');
    find(badForm, n => n.name === 'name').value = 'bad id case';
    const posts = submissions.length;
    const navs = navigations.length;
    const badPending = badForm.handlers.submit({ preventDefault(){} });
    await new Promise(resolve => setImmediate(resolve));
    releaseCreate({ execution_id: badId });
    await badPending;
    assert.equal(submissions.length, posts + 1, '异常执行 ID 恰好一次 POST');
    assert.equal(navigations.length, navs, '异常执行 ID 不导航');
    assert.ok(badForm.textContent.includes('未能定位执行详情'), '异常执行 ID 提示无法定位');
    find(badForm, n => n.tag === 'button' && n.textContent === '取消'
      && n.parentElement.className === 'providers-form__actions').handlers.click();
  }
  api.createExecution = raceCreateExecution;

  active = true; capabilitiesReady=false;
  await controller.openCreate(dataset,2);
  form=find(document.body,n=>n.tag==='form');
  assert.equal(find(form,n=>n.type==='submit').disabled,true);
  controller.deactivate();
  console.log('evaluation executions harness passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
