(function (global) {
  const namespace = global.NAGENT || {};
  const tabConfig = [
    { tab: 'summary', path: '/summary', label: '概览' },
    { tab: 'chat', path: '/chat', label: '对话' },
    { tab: 'sessions', path: '/sessions', label: '会话' },
    { tab: 'scheduled-tasks', path: '/scheduled-tasks', label: '定时任务' },
    { tab: 'tasks', path: '/tasks', label: '任务' },
    { tab: 'memory', path: '/memory', label: '记忆' },
    { tab: 'tools', label: '工具', parent: true, children: ['tools-knowledge', 'tools-mcp', 'tools-skill', 'tools-plugin', 'tools-builtin'] },
    { tab: 'tools-knowledge', path: '/tools/knowledge', label: '知识', parentTab: 'tools' },
    { tab: 'tools-mcp', path: '/tools/mcp', label: 'MCP', parentTab: 'tools' },
    { tab: 'tools-skill', path: '/tools/skill', label: 'Skill', parentTab: 'tools' },
    { tab: 'tools-plugin', path: '/tools/plugin', label: 'Plugin', parentTab: 'tools' },
    { tab: 'tools-builtin', path: '/tools/builtin', label: 'Builtin', parentTab: 'tools' },
    { tab: 'executors', label: '执行器', parent: true, children: ['sandbox', 'executors-host', 'browser'] },
    { tab: 'sandbox', path: '/sandbox', label: '沙盒', parentTab: 'executors' },
    { tab: 'executors-host', path: '/executors/host', label: '本机', parentTab: 'executors' },
    { tab: 'browser', path: '/browser', label: '浏览器', parentTab: 'executors' },
    { tab: 'models', path: '/models', label: '模型' },
    // 其它 左导一级父项：制品/平台收纳为二级子菜单（制品默认 hidden，由 artifacts.js 探测成功后显示）。
    { tab: 'other', label: '其它', parent: true, children: ['artifacts', 'platforms'] },
    { tab: 'artifacts', path: '/artifacts', label: '制品', parentTab: 'other' },
    { tab: 'platforms', path: '/platforms', label: '平台', parentTab: 'other' },
    { tab: 'observations', label: '观测', parent: true, children: ['observations-sessions', 'observations-modules', 'observations-otel'] },
    { tab: 'observations-sessions', path: '/observations/sessions', label: '会话', parentTab: 'observations' },
    { tab: 'observations-modules', path: '/observations/modules', label: '组件', parentTab: 'observations' },
    { tab: 'observations-otel', path: '/observations/otel', label: 'OTel', parentTab: 'observations' },
    { tab: 'evaluations', label: '评估', parent: true, children: ['evaluations-overview', 'evaluations-evaluators', 'evaluations-datasets', 'evaluations-experiments', 'evaluations-results', 'evaluations-annotations'] },
    { tab: 'evaluations-overview', path: '/evaluations', label: '概览', parentTab: 'evaluations' },
    { tab: 'evaluations-datasets', path: '/evaluations/datasets', label: '数据集', parentTab: 'evaluations' },
    { tab: 'evaluations-evaluators', path: '/evaluations/evaluators', label: '评估器', parentTab: 'evaluations' },
    // 能力目录是评估器左导子域下的顶导入口：不进左导 children（与 review 兼容页同范式），
    // 独立 path/tab，与评估器页共享 sidebarTab/topnavParent。
    { tab: 'evaluations-capabilities', path: '/evaluations/capabilities', label: '能力目录', parentTab: 'evaluations' },
    // 模型页是评估器左导子域下的顶导入口（管理默认评估模型）：不进左导
    // children（与能力目录同范式），独立 path/tab，与评估器页共享
    // sidebarTab/topnavParent。
    { tab: 'evaluations-judge-model', path: '/evaluations/judge-model', label: '模型', parentTab: 'evaluations' },
    // 执行任务是实验左导子域下的顶导入口：不进左导 children（与能力目录同范式），
    // 独立 path/tab，与实验结果页共享 sidebarTab/topnavParent。
    { tab: 'evaluations-executions', path: '/evaluations/executions', label: '执行任务', parentTab: 'evaluations' },
    { tab: 'evaluations-experiments', path: '/evaluations/experiments', label: '实验评估', parentTab: 'evaluations' },
    // 会话评分/运行评分是线上评估左导子域下的顶导入口：不进左导 children
    // （与执行任务同范式），独立 path/tab，与评分明细页共享 sidebarTab/topnavParent。
    { tab: 'evaluations-session-scores', path: '/evaluations/session-scores', label: '会话评分', parentTab: 'evaluations' },
    { tab: 'evaluations-run-scores', path: '/evaluations/run-scores', label: '运行评分', parentTab: 'evaluations' },
    { tab: 'evaluations-results', path: '/evaluations/results', label: '线上评估', parentTab: 'evaluations' },
    { tab: 'evaluations-experiment-results', path: '/evaluations/experiment-results', label: '评分明细', parentTab: 'evaluations' },
    { tab: 'evaluations-annotations', path: '/evaluations/annotations', label: '人工标注', parentTab: 'evaluations' },
    { tab: 'evaluations-review', path: '/evaluations/review', label: '待复核', parentTab: 'evaluations' },
    { tab: 'security', label: '安全', parent: true, children: ['security-overview', 'security-sessions', 'security-memory', 'security-sandbox'] },
    { tab: 'security-overview', path: '/security', label: '概览', parentTab: 'security' },
    { tab: 'security-sessions', path: '/security/sessions', label: '会话', parentTab: 'security' },
    { tab: 'security-memory', path: '/security/memory', label: '记忆', parentTab: 'security' },
    { tab: 'security-sandbox', path: '/security/sandbox', label: '沙盒', parentTab: 'security' },
  ];
  const tabNames = tabConfig.map((c) => c.tab);
  const tabByPath = Object.fromEntries(tabConfig.filter((c) => c.path).map((c) => [c.path, c.tab]));
  const labelByTab = Object.fromEntries(tabConfig.map((c) => [c.tab, c.label]));
  const pathByTab = Object.fromEntries(tabConfig.filter((c) => c.path).map((c) => [c.tab, c.path]));
  const parentByChild = Object.fromEntries(
    tabConfig.filter((c) => c.parentTab).map((c) => [c.tab, c.parentTab]),
  );

  const topnavConfig = {
    tasks: [
      { tab: 'tasks', path: '/tasks', label: '管理', concern: 'management', scope: 'tasks', topnavParent: 'tasks' },
      { tab: 'tasks-observations', path: '/tasks/observations', label: '观测', concern: 'observation', scope: 'tasks', topnavParent: 'tasks' },
      { tab: 'tasks-security', path: '/tasks/security', label: '安全', concern: 'security', scope: 'tasks', topnavParent: 'tasks' },
    ],
    'scheduled-tasks': [
      { tab: 'scheduled-tasks', path: '/scheduled-tasks', label: '管理', concern: 'management', scope: 'scheduled-tasks', topnavParent: 'scheduled-tasks' },
      { tab: 'scheduled-tasks-observations', path: '/scheduled-tasks/observations', label: '观测', concern: 'observation', scope: 'scheduled-tasks', topnavParent: 'scheduled-tasks' },
      { tab: 'scheduled-tasks-security', path: '/scheduled-tasks/security', label: '安全', concern: 'security', scope: 'scheduled-tasks', topnavParent: 'scheduled-tasks' },
    ],
    sessions: [
      { tab: 'sessions', path: '/sessions', label: '管理', concern: 'management', scope: 'sessions', topnavParent: 'sessions' },
      { tab: 'observations-sessions', path: '/sessions/observations', label: '观测', concern: 'observation', scope: 'sessions', topnavParent: 'sessions' },
      { tab: 'security-sessions', path: '/sessions/security', label: '安全', concern: 'security', scope: 'sessions', topnavParent: 'sessions' },
    ],
    observations: [
      { tab: 'observations-sessions', path: '/observations/sessions', label: '会话', concern: 'observation', scope: 'observations', topnavParent: 'observations' },
    ],
    'observations-modules': [
      { tab: 'observations-modules', path: '/observations/modules', label: '组件', concern: 'observation', scope: 'observations-modules', topnavParent: 'observations-modules' },
    ],
    'observations-otel': [
      { tab: 'observations-otel', path: '/observations/otel', label: 'OTel', concern: 'observation', scope: 'observations-otel', topnavParent: 'observations-otel' },
    ],
    'evaluations-overview': [
      { tab: 'evaluations-overview', path: '/evaluations', label: '概览', concern: 'evaluation', scope: 'overview', topnavParent: 'evaluations-overview' },
    ],
    'evaluations-datasets': [
      { tab: 'evaluations-datasets', path: '/evaluations/datasets', label: '数据集', concern: 'evaluation', scope: 'datasets', topnavParent: 'evaluations-datasets' },
    ],
    'evaluations-evaluators': [
      { tab: 'evaluations-capabilities', path: '/evaluations/capabilities', label: '能力目录', concern: 'evaluation', scope: 'capabilities', topnavParent: 'evaluations-evaluators' },
      { tab: 'evaluations-evaluators', path: '/evaluations/evaluators', label: '评估器', concern: 'evaluation', scope: 'evaluators', topnavParent: 'evaluations-evaluators' },
      // 模型页是评估器左导子域顶导第三入口：管理默认评估模型（C 类配置），
      // 与能力目录同范式（独立 path/tab/scope，共享 topnavParent）。
      { tab: 'evaluations-judge-model', path: '/evaluations/judge-model', label: '模型', concern: 'evaluation', scope: 'judge-model', topnavParent: 'evaluations-evaluators' },
    ],
    'evaluations-experiments': [
      { tab: 'evaluations-executions', path: '/evaluations/executions', label: '执行任务', concern: 'evaluation', scope: 'executions', topnavParent: 'evaluations-experiments' },
      { tab: 'evaluations-experiments', path: '/evaluations/experiments', label: '实验汇总', concern: 'evaluation', scope: 'experiments', topnavParent: 'evaluations-experiments' },
      { tab: 'evaluations-experiment-results', path: '/evaluations/experiment-results', label: '评分明细', concern: 'evaluation', scope: 'experiment-results', topnavParent: 'evaluations-experiments' },
    ],
    'evaluations-results': [
      { tab: 'evaluations-session-scores', path: '/evaluations/session-scores', label: '会话评分', concern: 'evaluation', scope: 'session-scores', topnavParent: 'evaluations-results' },
      { tab: 'evaluations-run-scores', path: '/evaluations/run-scores', label: '运行评分', concern: 'evaluation', scope: 'run-scores', topnavParent: 'evaluations-results' },
      { tab: 'evaluations-results', path: '/evaluations/results', label: '评分明细', concern: 'evaluation', scope: 'results', topnavParent: 'evaluations-results' },
    ],
    'evaluations-annotations': [
      { tab: 'evaluations-annotations', path: '/evaluations/annotations', label: '人工标注', concern: 'evaluation', scope: 'annotations', topnavParent: 'evaluations-annotations' },
    ],
    'evaluations-review': [
      { tab: 'evaluations-review', path: '/evaluations/review', label: '待复核', concern: 'evaluation', scope: 'review', topnavParent: 'evaluations-review' },
    ],
    'security-overview': [
      { tab: 'security-overview', path: '/security', label: '概览', concern: 'security', scope: 'overview', topnavParent: 'security' },
    ],
    'security-sessions': [
      { tab: 'security-sessions', path: '/security/sessions', label: '会话', concern: 'security', scope: 'sessions', topnavParent: 'security' },
    ],
    'security-memory': [
      { tab: 'security-memory', path: '/security/memory', label: '记忆', concern: 'security', scope: 'memory', topnavParent: 'security' },
    ],
    'security-sandbox': [
      { tab: 'security-sandbox', path: '/security/sandbox', label: '沙盒', concern: 'security', scope: 'sandbox', topnavParent: 'security' },
    ],
  };
  const routeConfig = [
    { paths: ['/tasks/observations', '/observations/tasks'], tab: 'tasks-observations', renderTab: 'tasks-observations', sidebarTab: 'tasks', topnavParent: 'tasks', scope: 'tasks' },
    { paths: ['/tasks/security'], tab: 'tasks-security', renderTab: 'tasks-security', sidebarTab: 'tasks', topnavParent: 'tasks', scope: 'tasks' },
    // /sessions/observations 是"会话观测"页面的独立 routeConfig entry，
    // 顶导与左导均归左导一级"会话"语义（顶导 `管理 | 观测`，左导 `会话` 高亮），
    // 与 /observations/sessions 共享 observations.js renderer（renderTab='observations-sessions'）。
    { paths: ['/sessions/observations'], tab: 'observations-sessions', renderTab: 'observations-sessions', sidebarTab: 'sessions', topnavParent: 'sessions', scope: 'sessions' },
    // /observations/sessions 是左导二级"观测-会话"标准入口，左导高亮"观测-会话"，顶导进 observations 子域。
    { paths: ['/observations/sessions'], tab: 'observations-sessions', renderTab: 'observations-sessions', sidebarTab: 'observations-sessions', topnavParent: 'observations', scope: 'observations' },
    // /observations/modules 是左导二级"观测-组件"入口，使用组件私有顶导作用域。
    { paths: ['/observations/modules'], tab: 'observations-modules', renderTab: 'observations-modules', sidebarTab: 'observations-modules', topnavParent: 'observations-modules', scope: 'observations-modules' },
    // /observations/otel 是左导二级"观测-OTel"独立入口，自检页使用私有顶导作用域
    // （与组件页同款范式：独立 routeConfig entry + 独立顶导/左导菜单）。
    { paths: ['/observations/otel'], tab: 'observations-otel', renderTab: 'observations-otel', sidebarTab: 'observations-otel', topnavParent: 'observations-otel', scope: 'observations-otel' },
    { paths: ['/evaluations'], tab: 'evaluations-overview', renderTab: 'evaluations', sidebarTab: 'evaluations-overview', topnavParent: 'evaluations-overview', scope: 'overview' },
    { paths: ['/evaluations/datasets'], tab: 'evaluations-datasets', renderTab: 'evaluations', sidebarTab: 'evaluations-datasets', topnavParent: 'evaluations-datasets', scope: 'datasets' },
    // 能力目录与评估器共用同一左导子域（sidebarTab/topnavParent 相同），
    // 但各自独立 path/routeConfig entry，顶导双入口切换（同 /tasks/observations 范式）。
    { paths: ['/evaluations/capabilities'], tab: 'evaluations-capabilities', renderTab: 'evaluations', sidebarTab: 'evaluations-evaluators', topnavParent: 'evaluations-evaluators', scope: 'capabilities' },
    { paths: ['/evaluations/evaluators'], tab: 'evaluations-evaluators', renderTab: 'evaluations', sidebarTab: 'evaluations-evaluators', topnavParent: 'evaluations-evaluators', scope: 'evaluators' },
    // 模型页是评估器左导子域的独立 routeConfig entry：独立 path/tab/scope，
    // sidebarTab/topnavParent 与评估器页相同（同能力目录范式）。
    { paths: ['/evaluations/judge-model'], tab: 'evaluations-judge-model', renderTab: 'evaluations', sidebarTab: 'evaluations-evaluators', topnavParent: 'evaluations-evaluators', scope: 'judge-model' },
    { paths: ['/evaluations/executions'], tab: 'evaluations-executions', renderTab: 'evaluations', sidebarTab: 'evaluations-experiments', topnavParent: 'evaluations-experiments', scope: 'executions', subpaths: true },
    { paths: ['/evaluations/experiments'], tab: 'evaluations-experiments', renderTab: 'evaluations', sidebarTab: 'evaluations-experiments', topnavParent: 'evaluations-experiments', scope: 'experiments', subpaths: true },
    { paths: ['/evaluations/results'], tab: 'evaluations-results', renderTab: 'evaluations', sidebarTab: 'evaluations-results', topnavParent: 'evaluations-results', scope: 'results' },
    // 会话评分/运行评分是线上评估左导子域的独立 routeConfig entry：独立 path/tab/scope，
    // sidebarTab/topnavParent 与评分明细页相同（同能力目录范式）。
    { paths: ['/evaluations/session-scores'], tab: 'evaluations-session-scores', renderTab: 'evaluations', sidebarTab: 'evaluations-results', topnavParent: 'evaluations-results', scope: 'session-scores' },
    { paths: ['/evaluations/run-scores'], tab: 'evaluations-run-scores', renderTab: 'evaluations', sidebarTab: 'evaluations-results', topnavParent: 'evaluations-results', scope: 'run-scores' },
    { paths: ['/evaluations/experiment-results'], tab: 'evaluations-experiment-results', renderTab: 'evaluations', sidebarTab: 'evaluations-experiments', topnavParent: 'evaluations-experiments', scope: 'experiment-results' },
    { paths: ['/evaluations/annotations'], tab: 'evaluations-annotations', renderTab: 'evaluations', sidebarTab: 'evaluations-annotations', topnavParent: 'evaluations-annotations', scope: 'annotations' },
    // /evaluations/review 是旧"待复核"兼容页：不在左导 children，但
    // routeConfig/topnav 保留，深链仍可解析（顶部跳转链接属视图改造）。
    { paths: ['/evaluations/review'], tab: 'evaluations-review', renderTab: 'evaluations', sidebarTab: 'evaluations-review', topnavParent: 'evaluations-review', scope: 'review' },
    { paths: ['/security'], tab: 'security-overview', renderTab: 'security', sidebarTab: 'security-overview', topnavParent: 'security', scope: 'overview' },
    { paths: ['/security/sessions'], tab: 'security-sessions', renderTab: 'security', sidebarTab: 'security-sessions', topnavParent: 'security', scope: 'sessions' },
    { paths: ['/security/memory'], tab: 'security-memory', renderTab: 'security', sidebarTab: 'security-memory', topnavParent: 'security', scope: 'memory' },
    { paths: ['/security/sandbox'], tab: 'security-sandbox', renderTab: 'security', sidebarTab: 'security-sandbox', topnavParent: 'security', scope: 'sandbox' },
    // /sessions/security 是"会话-安全"页面的独立 routeConfig entry，
    // 顶导归 sessions 子域（左导一级"会话"父项高亮），与 /security/sessions 共享
    // security.js renderer（renderTab='security'），与 /tasks/security 同款范式。
    { paths: ['/sessions/security'], tab: 'security-sessions', renderTab: 'security', sidebarTab: 'sessions', topnavParent: 'sessions', scope: 'sessions' },
    // /scheduled-tasks/observations 是"定时任务观测"页面的独立 routeConfig entry，
    // 顶导与左导均归左导一级"定时任务"语义，使用独立 renderer。
    { paths: ['/scheduled-tasks/observations'], tab: 'scheduled-tasks-observations', renderTab: 'scheduled-tasks-observations', sidebarTab: 'scheduled-tasks', topnavParent: 'scheduled-tasks', scope: 'scheduled-tasks' },
    // /scheduled-tasks/security 是"定时任务-安全"页面的独立 routeConfig entry，
    // 与 /tasks/security 同款范式，共享 security.js renderer（renderTab='security'）。
    { paths: ['/scheduled-tasks/security'], tab: 'scheduled-tasks-security', renderTab: 'security', sidebarTab: 'scheduled-tasks', topnavParent: 'scheduled-tasks', scope: 'scheduled-tasks' },
  ];
  const sidebarOverride = { '/observations/tasks': 'observations-sessions' };

  function buildRouteByPath(config) {
    const required = ['tab', 'renderTab', 'sidebarTab', 'topnavParent', 'scope'];
    const map = {};
    for (const entry of config) {
      for (const f of required) {
        if (!entry[f]) throw new Error('routeConfig: missing or empty field "' + f + '"');
      }
      if (!Array.isArray(entry.paths) || !entry.paths.length) {
        throw new Error('routeConfig: paths must be a non-empty array');
      }
      for (const p of entry.paths) {
        if (typeof p !== 'string' || p[0] !== '/') {
          throw new Error('routeConfig: path must start with / (got ' + JSON.stringify(p) + ')');
        }
        if (Object.prototype.hasOwnProperty.call(map, p)) {
          throw new Error('routeConfig: duplicate path "' + p + '"');
        }
        map[p] = entry;
      }
    }
    return map;
  }
  const routeByPath = buildRouteByPath(routeConfig);

  const DEFAULT_CHILD = {
    tools: 'tools-knowledge',
    observations: 'observations-sessions',
    executors: 'sandbox',
    security: 'security-overview',
    evaluations: 'evaluations-overview',
    other: 'artifacts',
  };

  function isParent(name) {
    const cfg = tabConfig.find((c) => c.tab === name);
    return cfg && cfg.parent === true;
  }

  function selectedTabFromPath(pathname) {
    const path = pathname || window.location.pathname;
    if (tabByPath[path]) return tabByPath[path];
    if (path.startsWith('/scheduled-tasks/')) return 'scheduled-tasks';
    if (path.startsWith('/tasks/')) return 'tasks';
    if (path.startsWith('/artifacts/')) return 'artifacts';
    if (path.startsWith('/observations/sessions/')) return 'observations-sessions';
    if (path === '/tools/external-memory') return 'memory';
    if (path === '/tools/sandbox') return 'sandbox';
    if (path === '/executors') return DEFAULT_CHILD.executors;
    if (path === '/executors/host') return 'executors-host';
    if (path.startsWith('/browser/')) return 'browser';
    if (path === '/tools') return DEFAULT_CHILD.tools;
    if (path === '/observations') return DEFAULT_CHILD.observations;
    if (path === '/' || path === '') return 'summary';
    return 'summary';
  }

  function resolveRoute(pathname) {
    const route = routeByPath[pathname];
    if (route) {
      const sidebarTab = sidebarOverride[pathname] || route.sidebarTab;
      return { activeTab: route.tab, renderTab: route.renderTab, sidebarTab, currentSubdomain: route.topnavParent, route };
    }
    // subpaths 路由：精确未命中时，对声明 subpaths 的 entry 做"基路径 + 单段非空后缀"
    // 前缀匹配（最长基路径优先）；多段、空段与尾斜杠不命中，回落既有默认逻辑。
    // 详情页复用该 entry 的 scope/sidebarTab/topnavParent，不新增菜单项。
    let subMatch = null;
    for (const [base, entry] of Object.entries(routeByPath)) {
      if (entry.subpaths !== true || typeof pathname !== 'string') continue;
      if (!pathname.startsWith(base + '/')) continue;
      const rest = pathname.slice(base.length + 1);
      if (!rest || rest.indexOf('/') !== -1) continue;
      if (!subMatch || base.length > subMatch.base.length) subMatch = { entry, base };
    }
    if (subMatch) {
      const route = subMatch.entry;
      const sidebarTab = sidebarOverride[pathname] || route.sidebarTab;
      return { activeTab: route.tab, renderTab: route.renderTab, sidebarTab, currentSubdomain: route.topnavParent, route };
    }
    const tab = tabByPath[pathname] || selectedTabFromPath(pathname);
    const currentSubdomain = topnavConfig[tab] ? tab : (parentByChild[tab] || null);
    return { activeTab: tab, renderTab: tab, sidebarTab: tab, currentSubdomain, route: null };
  }

  function activeTopnavItem(items, activeTab) {
    return items.find((i) => i.tab === activeTab) || null;
  }

  function resolveTitle(activeTab, currentSubdomain) {
    if (labelByTab[activeTab]) return labelByTab[activeTab];
    if (currentSubdomain && topnavConfig[currentSubdomain]) {
      const item = topnavConfig[currentSubdomain].find((i) => i.tab === activeTab);
      if (item) return item.label;
    }
    return activeTab;
  }

  function applyRoute(state) {
    document.querySelectorAll('.tab-content').forEach((tab) => tab.classList.remove('active'));
    const target = document.getElementById('tab-' + state.renderTab);
    if (target) {
      target.classList.add('active');
    } else if (state.route) {
      if (global.NAGENT && global.NAGENT.modal && typeof global.NAGENT.modal.alert === 'function') {
        global.NAGENT.modal.alert('页面模块未就绪: ' + state.renderTab);
      }
    }
    document.querySelectorAll('.sidebar__item').forEach((item) => {
      item.classList.remove('sidebar__item--active');
    });
    const navItem = document.querySelector('[data-tab="' + state.sidebarTab + '"]');
    if (navItem) navItem.classList.add('sidebar__item--active');
    const parentTab = parentByChild[state.sidebarTab];
    if (parentTab) {
      applySubmenuState(parentTab, readSubmenuPref(parentTab));
    }
    const title = document.getElementById('topbar-title');
    if (title) title.textContent = resolveTitle(state.activeTab, state.currentSubdomain);
    // TopNav render/destroy and mount visibility handled by onTabActivated (app.js)
    if (global.NAGENT && global.NAGENT.app && typeof global.NAGENT.app.onTabActivated === 'function') {
      global.NAGENT.app.onTabActivated(state);
    }
  }

  function navigatePath(path) {
    let target;
    const base = window.location.href || (window.location.protocol + '//' + window.location.host + window.location.pathname);
    try { target = new URL(path, base); } catch (_) { return; }
    if (target.origin !== new URL(base).origin) return;
    const historyTarget = target.pathname + target.search + target.hash;
    const currentTarget = window.location.pathname + (window.location.search || '') + (window.location.hash || '');
    if (currentTarget !== historyTarget) history.pushState({ path: historyTarget }, '', historyTarget);
    const state = resolveRoute(target.pathname);
    applyRoute(state);
  }

  function closeAllPopouts() {
    document.querySelectorAll('.sidebar__submenu').forEach((sub) => sub.classList.remove('sidebar__submenu--open'));
    document.querySelectorAll('.sidebar__item--parent').forEach((p) => p.classList.remove('sidebar__item--parent-open'));
  }

  function closeTopModal() {
    const modals = Array.from(document.querySelectorAll('.modal-backdrop')).filter((modal) => !modal.hidden);
    const modal = modals[modals.length - 1];
    if (!modal) return false;
    const close = modal.querySelector('.modal-close');
    if (close) close.click();
    else modal.remove();
    return true;
  }

  // 左导落地规则（项目 FE 规范，无例外）：从左导进入带顶导的子域时，
  // 固定落在该子域顶导最左侧第一个菜单（topnavConfig 首项 path）；
  // 无顶导的普通 tab 回落 pathByTab。深链直达与顶导点击不走这里，
  // 仍可直达同子域其他 entry。禁止引入左导落点特判或例外映射。
  function sidebarLandingPath(name) {
    const items = topnavConfig[name];
    if (Array.isArray(items) && items.length && items[0] && items[0].path) {
      return items[0].path;
    }
    return pathByTab[name];
  }

  function navigateTo(name) {
    if (isParent(name)) {
      if (!document.body.classList.contains('sidebar-expanded')) return;
      const submenu = document.querySelector(`[data-submenu-of="${name}"]`);
      const open = !(submenu && submenu.classList.contains('sidebar__submenu--open'));
      applySubmenuState(name, open);
      writeSubmenuPref(name, open);
      return;
    }
    const path = sidebarLandingPath(name);
    if (!path) return;
    navigatePath(path);
  }

  const SIDEBAR_PREF_KEY = 'nagent.sidebar.expanded';
  const SUBMENU_PREF_PREFIX = 'nagent.sidebar.submenu.';

  function readSidebarPref() {
    try {
      const value = localStorage.getItem(SIDEBAR_PREF_KEY);
      if (value === '0') return false;
      if (value === '1') return true;
    } catch (_) { /* localStorage 不可用时回落默认 */ }
    return true;
  }

  function writeSidebarPref(expanded) {
    try { localStorage.setItem(SIDEBAR_PREF_KEY, expanded ? '1' : '0'); } catch (_) { /* ignore */ }
  }

  function applySidebarTooltips(expanded) {
    const items = document.querySelectorAll('.sidebar__nav > .sidebar__item, .sidebar__nav > .sidebar__group > .sidebar__item--parent');
    items.forEach((item) => {
      const label = item.querySelector(':scope > .sidebar__item-label');
      if (!label) return;
      const name = label.textContent.trim();
      item.setAttribute('aria-label', name);
      if (expanded) item.removeAttribute('title');
      else item.setAttribute('title', name);
    });
  }

  function applySidebarExpanded(expanded) {
    const toggle = document.getElementById('sidebar-toggle');
    document.body.classList.toggle('sidebar-expanded', expanded);
    if (toggle) toggle.setAttribute('aria-expanded', String(expanded));
    applySidebarTooltips(expanded);
  }

  function readSubmenuPref(parentTab) {
    try {
      const value = localStorage.getItem(SUBMENU_PREF_PREFIX + parentTab);
      if (value === '0') return false;
      if (value === '1') return true;
    } catch (_) { /* localStorage 不可用时回落默认 */ }
    return true;
  }

  function writeSubmenuPref(parentTab, open) {
    try { localStorage.setItem(SUBMENU_PREF_PREFIX + parentTab, open ? '1' : '0'); } catch (_) { /* ignore */ }
  }

  function applySubmenuState(parentTab, open) {
    const submenu = document.querySelector(`[data-submenu-of="${parentTab}"]`);
    const parentNav = document.querySelector(`[data-tab="${parentTab}"]`);
    if (submenu) submenu.classList.toggle('sidebar__submenu--open', open);
    if (parentNav) parentNav.classList.toggle('sidebar__item--parent-open', open);
  }

  function initNavigation() {
    applySidebarExpanded(readSidebarPref());
    tabConfig.filter((c) => c.parent).forEach((c) => {
      applySubmenuState(c.tab, readSubmenuPref(c.tab));
    });
    const toggle = document.getElementById('sidebar-toggle');
    if (toggle) {
      toggle.addEventListener('click', () => {
        const expanded = !document.body.classList.contains('sidebar-expanded');
        applySidebarExpanded(expanded);
        writeSidebarPref(expanded);
        if (expanded) {
          tabConfig.filter((c) => c.parent).forEach((c) => {
            applySubmenuState(c.tab, readSubmenuPref(c.tab));
          });
        } else {
          closeAllPopouts();
        }
      });
    }
    document.querySelectorAll('.sidebar__item').forEach((link) => {
      link.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        navigateTo(link.dataset.tab);
      });
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      if (closeTopModal()) return;
      closeAllPopouts();
    });
    window.addEventListener('popstate', () => applyRoute(resolveRoute(window.location.pathname)));
    navigatePath(window.location.pathname + (window.location.search || '') + (window.location.hash || ''));
  }

  global.NAGENT = namespace;
  global.NAGENT.navigation = {
    initNavigation, navigateTo, switchTab: navigateTo, tabNames, pathByTab,
    resolveRoute, applyRoute, navigatePath, activeTopnavItem, buildRouteByPath,
    topnavConfig, selectedTabFromPath, DEFAULT_CHILD, tabConfig, sidebarLandingPath,
  };
}(window));
