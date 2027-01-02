(function (global) {
  'use strict';
  const namespace = global.NAGENT || {};
  const labels = { queued: '排队中', running: '执行中', scoring: '评分中', completed: '执行完成', failed: '执行失败', interrupted: '执行中断' };
  const releaseLabels = {
    not_applicable: '无场景资源', released: '活跃资源已释放', retention_registered: '已登记保留',
    release_failed: '释放失败（可恢复）', release_pending: '待释放', releasing: '释放中',
  };

  function createController(deps) {
    const { api, el, actionButton, disabledButton, buildFrame, formActions, mountDetailModal, closeBackdrop,
      filterItem, kvRow, table, scrollTable, formatTime, isCurrent, blockTitle,
      pagerBar, LIST_PAGE_SIZE, compareDatasetVersions, navigatePath } = deps;
    let frame = null;
    let timer = null;
    let generation = 0;
    let listGeneration = 0;
    // 执行列表游标栈：栈首空串代表无游标首页，前进压入响应 next_cursor，
    // 回退从栈取历史游标；页码仅用于 pager 展示。
    let execCursorStack = [''];
    let execPageIndex = 0;

    function deactivate() {
      generation++;
      listGeneration++;
      if (timer !== null) global.clearTimeout(timer);
      timer = null;
      if (frame) closeBackdrop(frame.backdrop);
      frame = null;
    }

    function alive(token, seq, ownFrame) {
      return isCurrent(token) && generation === seq && frame === ownFrame
        && (!('isConnected' in ownFrame.backdrop) || ownFrame.backdrop.isConnected);
    }

    function mount(ownFrame) {
      frame = ownFrame;
      ownFrame.closeBtn.addEventListener('click', deactivate);
      mountDetailModal(ownFrame);
    }

    function actionsFor(ownFrame, cancelLabel, submitLabel) {
      const actions = formActions(ownFrame.form, cancelLabel, submitLabel);
      if (actions.children[0]) actions.children[0].addEventListener('click', deactivate);
      return actions;
    }

    function key() {
      return global.crypto && global.crypto.randomUUID ? global.crypto.randomUUID()
        : 'execution-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
    }

    // 执行 ID 来自服务端响应，拼入 URL 前做路径段校验：空值、含斜杠或与
    // 详情路由保留段冲突时返回 false，由调用方给出兜底提示而非跳错页。
    // 拒绝集合须与 evaluation.js executionIdFromPath 保持一致（消费侧守卫）
    function goToExecution(id) {
      if (typeof id !== 'string' || !id.trim() || id.includes('/') ||
          id === 'capabilities' || id === '.' || id === '..') return false;
      navigatePath('/evaluations/executions/' + encodeURIComponent(id));
      return true;
    }

    // 实验 ID 来自服务端响应，拼入 /evaluations/experiments/{id} 深链前做
    // 路径段校验：空值、含斜杠或点段时不构造按钮，避免编码先于点击抛错。
    // 拒绝集合须与 evaluation.js experimentIdFromPath 保持一致（消费侧守卫）
    function canNavigateExperiment(id) {
      if (typeof id !== 'string' || !id.trim() || id.includes('/')
          || id === '.' || id === '..') return false;
      try { encodeURIComponent(id); } catch (_) { return false; }
      return true;
    }

    function goToExperiment(id) {
      if (!canNavigateExperiment(id)) return false;
      navigatePath('/evaluations/experiments/' + encodeURIComponent(id));
      return true;
    }

    // 详情页存活判定：页面无 frame/backdrop，用 body 连接状态替代
    function detailAlive(token, seq, body) {
      return isCurrent(token) && generation === seq
        && body.isConnected;
    }

    async function openCreate(preselected, token) {
      deactivate();
      const seq = generation;
      let caps, data;
      try {
        [caps, data] = await Promise.all([api.getExecutionCapabilities(), api.listDatasets()]);
      } catch (error) {
        if (!isCurrent(token) || seq !== generation) return;
        const own = buildFrame('发起实验');
        own.form.appendChild(el('div', 'error-state', '加载实验配置失败：' + error.message));
        actionsFor(own, '关闭');
        mount(own);
        return;
      }
      if (!isCurrent(token) || seq !== generation) return;
      const validItems = (data.items || []).filter(item => item.status === 'valid' && item.target_kind === 'agent_run');
      // 发起实验只允许数据集最新版本：flat items 按 dataset_id 聚合（Map 规避
      // 原型键冲突），组内用共享自然序比较器取最大版本（防大整数精度丢失）；
      // 执行任务页与数据集页两个入口共用本表单，口径一致
      const latestByDataset = new Map();
      validItems.forEach(item => {
        const current = latestByDataset.get(item.dataset_id);
        if (!current || compareDatasetVersions(item.dataset_version, current.dataset_version) > 0) {
          latestByDataset.set(item.dataset_id, item);
        }
      });
      const datasets = Array.from(latestByDataset.values());
      const definitions = (caps.definitions || []).filter(item => item.executable);
      const own = buildFrame('发起实验');
      const name = document.createElement('input');
      name.name = 'name'; name.required = true; name.maxLength = 200;
      name.value = '评估实验 ' + formatTime(new Date().toISOString());
      const dataset = document.createElement('select');
      // 共享下拉外观：自定义 chevron 与右侧边距（见 styles.css .select-control）
      dataset.className = 'select-control';
      dataset.name = 'dataset';
      datasets.forEach((item, index) => {
        const option = el('option', '', item.dataset_id + ' / ' + item.dataset_version);
        option.value = String(index); dataset.appendChild(option);
      });
      if (preselected) {
        const index = datasets.findIndex(item => item.dataset_id === preselected.dataset_id && item.dataset_version === preselected.dataset_version);
        if (index >= 0) dataset.value = String(index);
      }
      const hash = document.createElement('input'); hash.type = 'hidden'; hash.name = 'dataset_hash';
      const requestKey = document.createElement('input'); requestKey.type = 'hidden'; requestKey.name = 'request_key';
      const replicates = document.createElement('input');
      replicates.type = 'number'; replicates.name = 'replicates'; replicates.min = '1'; replicates.max = '10'; replicates.step = '1'; replicates.value = '1';
      own.form.append(filterItem('实验名称', name), filterItem('数据集 / 版本', dataset), hash, requestKey);
      const checks = [];
      const choices = el('div', 'policy-list');
      // 推荐兜底链（multi_target 正本契约）：当前 Judge 模型匹配优先，
      // 其次正本 v1，再按指标取目录首个候选；提交真实版本
      let recommended = definitions.findIndex(item => item.metric_name === 'agent.answer_correctness' && item.judge_model === caps.judge_model);
      if (recommended < 0) recommended = definitions.findIndex(item => item.metric_name === 'agent.answer_correctness' && item.definition_version === 'v1');
      if (recommended < 0) recommended = definitions.findIndex(item => item.metric_name === 'agent.answer_correctness');
      definitions.forEach((item, index) => {
        const check = document.createElement('input'); check.type = 'checkbox';
        // 默认勾选基线：推荐兜底链正本 + 全部确定性评分器（零 Judge 调用
        // 成本）；其余 llm_judge 指标默认不选，由用户按需勾选（每个
        // llm_judge 评分器线性放大 Judge 调用成本）。
        check.checked = index === recommended || item.method === 'deterministic';
        // 名称在左、checkbox 在右并垂直居中：挂 evaluations-checkbox-label
        // 覆盖 .providers-form label 的 flex-direction:column（否则 checkbox
        // 被 column 布局拉伸到整行宽、堆叠在名称上方）；文本 span 复用
        // evaluations-filter__label，flex:1 撑满剩余宽度使 checkbox 右缘成线
        // （与目标类型多选组同范式，样式全部复用共享类）。
        const label = el('label', 'evaluations-checkbox-label');
        label.append(el('span', 'evaluations-filter__label', item.metric_name + ' / ' + item.definition_version), check);
        choices.appendChild(label); checks.push({ check, item });
      });
      own.form.append(blockTitle('评分器'), choices, filterItem('重复次数', replicates));
      // 场景数据集必需指标默认覆盖（预检 required_metrics 契约）：默认勾选
      // 除推荐兜底链正本与全部确定性评分器外，还须覆盖选中数据集全部
      // case 的必需指标定义（同指标多版本时 Judge 匹配优先，其次无 Judge
      // 的确定性定义），否则默认态预检整单不可运行（全部 case 报
      // "必需指标未覆盖"）。
      const pickForMetric = metricName => {
        const candidates = definitions.filter(item => item.executable && item.metric_name === metricName);
        return candidates.find(item => item.judge_model === caps.judge_model)
          || candidates.find(item => !item.judge_model)
          || candidates[0];
      };
      const baselineChecked = () => {
        const checked = new Set();
        if (recommended >= 0) checked.add(recommended);
        definitions.forEach((item, index) => {
          if (item.executable && item.method === 'deterministic') checked.add(index);
        });
        return checked;
      };
      const applyRequiredDefaults = async () => {
        const selected = datasets[Number(dataset.value)];
        if (!selected || typeof api.getDataset !== 'function') return;
        const wantId = selected.dataset_id, wantVersion = selected.dataset_version;
        try {
          const detail = await api.getDataset(wantId, wantVersion);
          if (!isCurrent(token) || seq !== generation) return;
          const current = datasets[Number(dataset.value)];
          if (!current || current.dataset_id !== wantId || current.dataset_version !== wantVersion) return;
          const names = new Set();
          (detail.cases || []).forEach(item => {
            const scenario = item && typeof item === 'object' && !Array.isArray(item) ? item.scenario : null;
            const requiredMap = scenario && typeof scenario === 'object' && !Array.isArray(scenario)
              ? scenario.required_metrics : null;
            if (requiredMap && typeof requiredMap === 'object' && !Array.isArray(requiredMap)) {
              Object.values(requiredMap).forEach(value => { if (typeof value === 'string') names.add(value); });
            }
          });
          const checked = baselineChecked();
          names.forEach(name => {
            const pick = pickForMetric(name);
            if (pick) checked.add(definitions.indexOf(pick));
          });
          checks.forEach((entry, index) => { entry.check.checked = checked.has(index); });
        } catch (failure) {
          // 数据集详情不可得时保持推荐兜底链默认勾选，预检会给出明确阻塞原因
        }
      };
      const estimate = el('div', 'evaluations-note');
      const updateEstimate = () => {
        const selected = datasets[Number(dataset.value)];
        hash.value = selected ? selected.dataset_hash : '';
        estimate.textContent = selected ? '预计执行 ' + selected.case_count + ' × ' + replicates.value + ' 项；另有评分模型调用。' : '暂无可执行的有效数据集。';
      };
      dataset.addEventListener('change', () => { updateEstimate(); void applyRequiredDefaults(); });
      replicates.addEventListener('input', updateEstimate);
      updateEstimate();
      own.form.appendChild(estimate);
      await applyRequiredDefaults();
      // plan T5：只读预检（valid != runnable；无副作用，不登记、不运行）
      const preflightNote = el('div', 'evaluations-note', '尚未预检。');
      const preflightError = el('div', 'error-state');
      preflightError.hidden = true;
      const preflightBtn = actionButton('预检', async () => {
        const selected = datasets[Number(dataset.value)];
        if (!selected) return;
        preflightBtn.disabled = true;
        preflightError.hidden = true;
        preflightNote.textContent = '预检中...';
        try {
          const report = await api.preflightExecution({
            dataset_id: selected.dataset_id, dataset_version: selected.dataset_version,
            dataset_hash: selected.dataset_hash,
            evaluator_set: checks.filter(choice => choice.check.checked).map(choice => ({
              definition_id: choice.item.definition_id, definition_version: choice.item.definition_version,
            })),
            replicates: Number(replicates.value) || 1,
          });
          if (!alive(token, seq, own)) return;
          if (report.runnable) {
            preflightNote.textContent = '预检通过：执行 ' + report.item_count + ' 项（'
              + report.selected_case_ids.length + ' 题 × ' + replicates.value + '），'
              + 'Judge 调用约 ' + report.judge_calls + ' 次。';
          } else {
            preflightNote.textContent = '';
            preflightError.hidden = false;
            preflightError.textContent = '预检未通过：' + (report.blocked || []).join('；');
          }
        } catch (failure) {
          if (!alive(token, seq, own)) return;
          preflightNote.textContent = '';
          preflightError.hidden = false;
          preflightError.textContent = '预检失败：' + failure.message;
        } finally {
          preflightBtn.disabled = false;
        }
      });
      own.form.appendChild(preflightBtn);
      own.form.appendChild(preflightNote);
      own.form.appendChild(preflightError);
      own.form.appendChild(el('div', 'evaluations-note', '单题冒烟结果不代表总体质量。'
        + (caps.self_judge ? '当前使用同一模型生成与评分（self_judge），适合调试回归。' : '')));
      const error = el('div', 'error-state');
      error.hidden = true; own.form.appendChild(error);
      const actions = actionsFor(own, '取消', '启动实验');
      const submit = actions.querySelector('button[type="submit"]');
      const available = !!(caps.ready && datasets.length && definitions.length);
      submit.disabled = !available;
      if (!available) {
        error.hidden = false;
        error.textContent = !caps.ready ? '执行服务或评分 worker 尚未就绪。'
          : !datasets.length ? '暂无有效数据集。' : !caps.judge_ready ? 'Judge 未配置，暂无兼容且就绪的评分器。' : '暂无兼容且就绪的评分器。';
      }
      let inflight = false;
      let submittedBody = null;
      own.form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!available || inflight || !alive(token, seq, own)) return;
        const selected = datasets[Number(dataset.value)];
        const selectedDefinitions = checks.filter(choice => choice.check.checked).map(choice => ({
          definition_id: choice.item.definition_id, definition_version: choice.item.definition_version,
        }));
        const repeat = Number(replicates.value);
        error.hidden = false;
        if (!name.value.trim() || name.value.trim().length > 200 || !selectedDefinitions.length
          || !Number.isInteger(repeat) || repeat < 1 || repeat > 10 || selected.case_count * repeat > 100) {
          error.textContent = '请填写名称、选择评分器，并将重复次数设为 1–10，执行总项数不超过 100。';
          return;
        }
        const body = { name: name.value.trim(), dataset_id: selected.dataset_id, dataset_version: selected.dataset_version,
          dataset_hash: selected.dataset_hash, evaluator_set: selectedDefinitions, replicates: repeat };
        const signature = JSON.stringify(body);
        if (!submittedBody || submittedBody.signature !== signature) submittedBody = { signature, requestKey: key() };
        requestKey.value = submittedBody.requestKey;
        inflight = true; submit.disabled = true; error.hidden = true;
        try {
          const result = await api.createExecution(Object.assign({}, body, { request_key: submittedBody.requestKey }));
          if (!alive(token, seq, own)) return;
          // 创建成功跳转详情页 URL；无法定位时不导航，给出兜底提示
          if (!result || !goToExecution(result.execution_id)) {
            error.hidden = false;
            error.textContent = '实验已启动但未能定位执行详情，请到执行任务列表查看。';
            return;
          }
        } catch (failure) {
          if (!alive(token, seq, own)) return;
          error.hidden = false; error.textContent = '提交失败：' + failure.message + '。输入已保留，可重试。';
        } finally {
          inflight = false;
          if (alive(token, seq, own)) submit.disabled = !available;
        }
      });
      mount(own);
    }

    // 视图入口渲染：统一从首页重新取数（生命周期合同），游标栈与页码归零。
    async function renderList(body, token) {
      execCursorStack = [''];
      execPageIndex = 0;
      return renderPage(body, token);
    }

    // 视图内翻页渲染：复用游标栈，不重置页码。
    async function renderPage(body, token) {
      const seq = ++listGeneration;
      const cursor = execCursorStack[execPageIndex];
      body.textContent = '';
      body.appendChild(el('div', 'loading-state', '执行记录加载中...'));
      try {
        const params = { limit: LIST_PAGE_SIZE };
        if (cursor) params.cursor = cursor;
        const data = await api.listExecutions(params);
        if (!isCurrent(token) || seq !== listGeneration) return;
        body.textContent = '';
        // 操作列：执行详情恒有；关联实验存在时追加实验详情按钮（跳实验
        // 详情深链页），CLI 直建等无 experiment_id 行只保留执行详情。
        const rows = (data.items || []).map(item => {
          const ops = el('div', 'row-actions');
          ops.appendChild(actionButton('执行详情', () => goToExecution(item.execution_id)));
          if (canNavigateExperiment(item.experiment_id)) {
            ops.appendChild(actionButton('实验详情', () => goToExperiment(item.experiment_id)));
          }
          return [item.name, item.dataset_id + '/' + item.dataset_version,
            labels[item.phase] || item.phase, formatTime(item.created_at), ops];
        });
        if (rows.length) body.appendChild(scrollTable(table(['实验名称', '数据集', '执行状态', '创建时间', '操作'], rows)));
        else body.appendChild(el('div', 'empty-state', '暂无执行记录，可通过「发起实验」启动。'));
        // 统一 pagerBar：按钮始终占位、边界禁用、先于空态构建。
        const nextCursor = data.next_cursor ? String(data.next_cursor) : '';
        body.appendChild(pagerBar({
          pageIndex: execPageIndex,
          totalPages: data.total_pages,
          hasPrev: execPageIndex > 0,
          hasNext: !!nextCursor,
          onPrev: () => {
            execPageIndex -= 1;
            return renderPage(body, token);
          },
          onNext: () => {
            execCursorStack = execCursorStack.slice(0, execPageIndex + 1);
            execCursorStack.push(nextCursor);
            execPageIndex += 1;
            return renderPage(body, token);
          },
        }));
      } catch (error) {
        if (!isCurrent(token) || seq !== listGeneration) return;
        body.textContent = '';
        body.appendChild(el('div', 'error-state', '执行记录加载失败：' + error.message));
        // 执行接口错误码统一泛化为 execution_invalid，无法唯一判定游标失效，
        // 保留同目标页重试（cursor 与页码不变），不做清栈跳转。
        body.appendChild(actionButton('重试', () => renderPage(body, token)));
      }
    }

    // 详情页渲染：复用 URL 详情路由的挂载容器；字段口径与原详情弹窗一致，
    // 非终态按 2 秒单一定时器轮询，终态（含未知 phase）停止
    async function renderDetailPage(body, executionId, token) {
      if (!isCurrent(token) || !body.isConnected) return;
      const seq = ++generation;
      if (timer !== null) { global.clearTimeout(timer); timer = null; }
      body.textContent = '';
      // 返回列表挂 Sector Header 右上角（与发起实验入口同位），详情正文不再放动作按钮
      if (body.evaluationsHeaderActions) {
        body.evaluationsHeaderActions.textContent = '';
        body.evaluationsHeaderActions.appendChild(
          actionButton('返回列表', () => navigatePath('/evaluations/executions')));
      }
      const content = el('div', 'policy-list');
      body.appendChild(content);
      content.appendChild(el('div', 'loading-state', '执行详情加载中...'));
      async function poll() {
        if (!detailAlive(token, seq, body)) return;
        try {
          const data = await api.getExecution(executionId);
          if (!detailAlive(token, seq, body)) return;
          content.textContent = '';
          // 分区渲染：汇总信息 -> 逐用例结果（逐用例小节）-> 比较分组；
          // 字段口径/显示条件与原平铺版本逐字一致，仅以 blockTitle 划界
          content.appendChild(blockTitle('汇总信息'));
          content.append(kvRow('执行ID', data.execution_id), kvRow('状态', labels[data.phase] || data.phase));
          content.appendChild(el('div', 'evaluations-note', '执行完成表示流程已结束，不代表回答质量通过。'));
          if (data.error_code) content.appendChild(el('div', 'error-state', data.error_code));
          const counts = data.quality_counts || {};
          content.append(kvRow('有效评分', counts.value || 0), kvRow('评分异常', counts.error || 0),
            kvRow('跳过评分', counts.skipped || 0), kvRow('待评分', counts.pending || 0));
          const report = data.report || {};
          if (report.cleanup_failures) content.appendChild(kvRow('清理失败', report.cleanup_failures));
          // 释放/保留账目展示（completed 表示资源已收敛，不是质量通过）
          if (report.release) {
            content.appendChild(kvRow('资源释放', releaseLabels[report.release.state] || report.release.state));
            if (report.release.retained) content.appendChild(kvRow('保留登记', report.release.retained));
            if (report.release.cleanup_failed) content.appendChild(kvRow('释放失败项', report.release.cleanup_failed));
          }
          const items = report.items || [];
          if (items.length) {
            content.appendChild(blockTitle('逐用例结果'));
            items.forEach(item => {
              const id = item.item_id || item.case_id;
              content.appendChild(blockTitle(id == null || id === '' ? '用例' : '用例 ' + id));
              content.appendChild(kvRow('执行结果', item.outcome));
              if (item.failure_reason || item.skip_reason) content.appendChild(kvRow('原因', item.failure_reason || item.skip_reason));
              if (item.answer) content.appendChild(el('pre', 'evaluations-dataset-content', item.answer));
              if (item.answer_truncated) content.appendChild(el('div', 'evaluations-note', '回答展示已截断，请查看实验结果。'));
              if (item.evidence_unavailable) content.appendChild(el('div', 'evaluations-note', '回答证据已不可用。'));
            });
          }
          // 比较分组（scope/profile/fixture/binding 不同不混成同一可比总体；
          // 派生题单列；不可比原因随分组展示）——分组渲染与轮询不因缺 items 提前返回
          const groups = data.comparison_groups || {};
          if ((groups.groups || []).length) {
            content.appendChild(blockTitle('比较分组'));
            groups.groups.forEach(group => {
              const dims = [group.scope, group.profile, group.fixture,
                (group.bindings || []).length ? '绑定: ' + group.bindings.join(', ') : null]
                .filter(Boolean).join(' / ');
              content.appendChild(kvRow('分组', dims || '未分组'));
              content.appendChild(kvRow('用例', (group.case_ids || []).join(', ')));
              if ((group.derived_case_ids || []).length) {
                content.appendChild(kvRow('派生用例（单列）', group.derived_case_ids.join(', ')));
              }
              if (group.note) content.appendChild(el('div', 'evaluations-note', group.note));
            });
            if ((groups.reasons || []).length) {
              content.appendChild(el('div', 'evaluations-note', groups.reasons.join('；') + '。'));
            }
          }
          // 非终态单一定时器轮询：成功后仅 queued/running/scoring 安排一次，
          // timer === null 防重叠；终态停止，释放状态不改变终态判定
          if (['queued', 'running', 'scoring'].includes(data.phase) && timer === null && detailAlive(token, seq, body)) {
            const handle = global.setTimeout(async () => {
              if (timer !== handle || !detailAlive(token, seq, body)) return;
              timer = null;
              await poll();
            }, 2000);
            timer = handle;
          }
        } catch (error) {
          if (!detailAlive(token, seq, body)) return;
          if (timer !== null) { global.clearTimeout(timer); timer = null; }
          content.textContent = '';
          content.appendChild(el('div', 'error-state', '执行详情加载失败：' + error.message));
          content.appendChild(actionButton('重新加载', () => detailAlive(token, seq, body) && renderDetailPage(body, executionId, token)));
        }
      }
      await poll();
    }

    return { openCreate, renderList, renderDetailPage, deactivate };
  }
  namespace.evaluationExecutions = { createController };
  global.NAGENT = namespace;
}(window));
