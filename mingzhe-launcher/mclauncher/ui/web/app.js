(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const TYPE_LABELS = {
    release: '正式版',
    snapshot: '快照',
    old_beta: '旧测试版',
    old_alpha: '旧 Alpha',
  };
  const LOADER_LABELS = {
    vanilla: '原版',
    fabric: 'Fabric',
    quilt: 'Quilt',
    forge: 'Forge',
    neoforge: 'NeoForge',
  };
  const PAGE_TITLES = {
    home: ['启动游戏', '使用 Microsoft 正版账号登录后启动'],
    versions: ['版本管理', '下载官方版本，选择并自动安装加载器'],
    accounts: ['账号', '使用 Microsoft 正版账号登录'],
    logs: ['日志', '启动器运行记录与最新游戏日志'],
  };

  const state = {
    ready: false,
    data: null,
    versions: null,
    versionsLoading: false,
    currentPage: 'home',
    busy: false,
    initializing: false,
    initFailures: 0,
    modalVersion: null,
    modalLoaderValid: true,
    loaderRequestId: 0,
    toastTimer: null,
    logRefreshTimer: null,
    searchTimer: null,
  };

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (character) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[character]));
  }

  function formatBytes(value) {
    let number = Number(value);
    if (!Number.isFinite(number) || number <= 0) {
      return '0 B';
    }
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let index = 0;
    while (number >= 1024 && index < units.length - 1) {
      number /= 1024;
      index += 1;
    }
    return `${number >= 100 || index === 0 ? number.toFixed(0) : number.toFixed(1)} ${units[index]}`;
  }

  async function apiCall(name, ...args) {
    try {
      if (!window.pywebview || !window.pywebview.api) {
        return { ok: false, error: '界面桥接尚未就绪' };
      }
      return await window.pywebview.api[name](...args);
    } catch (error) {
      return { ok: false, error: error && error.message ? error.message : String(error) };
    }
  }

  function setStatus(text) {
    const element = $('status-text');
    if (element) {
      element.textContent = text || '就绪';
    }
  }

  function toast(message, isError = false, duration = 3800) {
    const element = $('toast');
    if (!element) {
      return;
    }
    element.textContent = message || '';
    element.classList.toggle('error', Boolean(isError));
    element.classList.remove('hidden');
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      element.classList.add('hidden');
    }, duration);
  }

  function scheduleLogRefresh() {
    clearTimeout(state.logRefreshTimer);
    state.logRefreshTimer = setTimeout(() => {
      if (state.ready && state.currentPage === 'logs') {
        refreshLogs(true);
      }
    }, 220);
  }

  function renderActionButtons() {
    const installed = (state.data && state.data.installed) || [];
    const accounts = (state.data && state.data.accounts) || [];
    const hasActiveAccount = accounts.some((account) => account.active);
    const clientConfigured = Boolean(state.data && state.data.config && state.data.config.client_id);
    const officialButton = $('official-launch-btn');
    if (officialButton) {
      officialButton.disabled = state.busy || installed.length === 0 || !hasActiveAccount;
    }
    const loginButton = $('login-btn');
    if (loginButton) {
      loginButton.disabled = state.busy || !clientConfigured;
    }
    document.querySelectorAll('[data-idle]').forEach((button) => {
      if (button.id === 'official-launch-btn' || button.id === 'login-btn') {
        return;
      }
      if (button.id === 'install-confirm-btn') {
        button.disabled = state.busy || !state.modalVersion || !state.modalLoaderValid;
        return;
      }
      button.disabled = state.busy;
    });
  }

  function setBusy(busy, label) {
    state.busy = Boolean(busy);
    const chip = $('busy-chip');
    if (chip) {
      chip.classList.toggle('hidden', !state.busy);
    }
    const labelElement = $('busy-label');
    if (labelElement) {
      labelElement.textContent = label || '处理中';
    }
    if (state.data) {
      state.data.busy = state.busy;
      state.data.busy_label = label || '';
    }
    renderActionButtons();
  }

  function showProgress(event) {
    const panel = $('progress-panel');
    if (!panel) {
      return;
    }
    panel.classList.remove('hidden');
    $('progress-phase').textContent = event.phase || '下载';
    const percent = Math.max(0, Math.min(100, Number(event.percent) || 0));
    $('progress-fill').style.width = `${percent.toFixed(1)}%`;
    let text = `${percent.toFixed(1)}%`;
    if (event.total_files) {
      text += ` · 文件 ${event.finished_files || 0}/${event.total_files}`;
    }
    if (event.total_bytes) {
      text += ` · ${formatBytes(event.processed_bytes)} / ${formatBytes(event.total_bytes)}`;
    }
    if (event.speed_bps) {
      text += ` · ${formatBytes(event.speed_bps)}/s`;
    }
    $('progress-text').textContent = text;
  }

  function hideProgress() {
    const panel = $('progress-panel');
    if (panel) {
      panel.classList.add('hidden');
    }
    const fill = $('progress-fill');
    if (fill) {
      fill.style.width = '0%';
    }
    const text = $('progress-text');
    if (text) {
      text.textContent = '';
    }
  }

  function refreshState(refreshJava = false, silent = false) {
    return apiCall('get_state', Boolean(refreshJava)).then((result) => {
      if (!result || result.ok === false) {
        if (!silent) {
          toast((result && result.error) || '读取启动器状态失败', true);
        }
        return false;
      }
      state.data = result;
      renderState();
      return true;
    });
  }

  function renderState() {
    const data = state.data;
    if (!data) {
      return;
    }
    $('app-version').textContent = `v${(data.app && data.app.version) || '0.1.0'}`;
    $('game-dir-text').textContent = data.game_dir || '-';
    const installed = data.installed || [];
    $('installed-count').textContent = String(installed.length);

    const javaList = data.java || [];
    const seenMajors = new Set();
    const javaParts = [];
    for (const item of javaList) {
      if (!item || seenMajors.has(item.major)) {
        continue;
      }
      seenMajors.add(item.major);
      javaParts.push(`Java ${item.major}${item.managed ? '（管理）' : ''}`);
    }
    $('java-summary').textContent = javaParts.length ? javaParts.join(' / ') : '未检测到 Java';

    renderInstalledSelector();
    renderInstalledList();
    renderAccounts();
    updateLaunchMeta();
    setBusy(Boolean(data.busy), data.busy_label || '');
    if (state.versions) {
      renderVersionList();
    }
    renderActionButtons();
  }

  function renderInstalledSelector() {
    const select = $('launch-version');
    const installed = (state.data && state.data.installed) || [];
    const previous = select.value;
    select.innerHTML = '';
    if (!installed.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '暂无已安装版本';
      select.appendChild(option);
      select.disabled = true;
      return;
    }
    select.disabled = false;
    for (const version of installed) {
      const option = document.createElement('option');
      option.value = version.id;
      option.textContent = `${version.id} · ${version.loader || '版本'}`;
      select.appendChild(option);
    }
    if (installed.some((version) => version.id === previous)) {
      select.value = previous;
    } else {
      select.value = installed[0].id;
    }
  }

  function renderInstalledList() {
    const container = $('installed-list');
    const installed = (state.data && state.data.installed) || [];
    const current = $('launch-version') ? $('launch-version').value : '';
    if (!installed.length) {
      container.innerHTML = '<div class="empty-state">还没有安装版本。请到“版本管理”下载原版或包含加载器的版本。</div>';
      return;
    }
    container.innerHTML = installed.map((version) => {
      const selected = version.id === current ? ' is-selected' : '';
      const base = version.inherits_from ? `继承 ${escapeHtml(version.inherits_from)}` : '原版';
      return `<button class="installed-item${selected}" data-select-version="${escapeHtml(version.id)}">
        <span class="installed-title">
          <span class="version-id">${escapeHtml(version.id)}</span>
          <span class="pill pill-blue">${escapeHtml(version.loader || '版本')}</span>
        </span>
        <span class="installed-meta">${base} · Java ${escapeHtml(version.java == null ? '?' : version.java)}</span>
      </button>`;
    }).join('');
  }

  function updateLaunchMeta() {
    const meta = $('launch-version-meta');
    if (!meta) {
      return;
    }
    const installed = (state.data && state.data.installed) || [];
    const versionId = $('launch-version').value;
    const version = installed.find((item) => item.id === versionId);
    if (!version) {
      meta.textContent = installed.length ? '' : '还没有安装任何版本。';
      renderActionButtons();
      return;
    }
    const parts = [`加载器：${version.loader || '未知'}`];
    parts.push(version.inherits_from ? `基于 ${version.inherits_from}` : '原版');
    if (version.java) {
      parts.push(`Java ${version.java}`);
    }
    meta.textContent = parts.join(' · ');
    renderActionButtons();
  }

  function renderAccounts() {
    const data = state.data;
    if (!data) {
      return;
    }
    const accounts = data.accounts || [];
    const activeAccount = accounts.find((account) => account.active);
    const clientConfigured = Boolean(data.config && data.config.client_id);

    const summary = $('account-summary');
    if (summary) {
      summary.textContent = activeAccount ? activeAccount.name : '未登录';
      summary.classList.toggle('muted', !activeAccount);
    }

    const homeName = $('home-account-name');
    if (homeName) {
      homeName.textContent = activeAccount ? activeAccount.name : '尚未登录正版账号';
    }
    const homeNote = $('home-account-note');
    if (homeNote) {
      homeNote.textContent = activeAccount
        ? '启动前会刷新正版会话并验证 Minecraft: Java Edition 所有权。'
        : '请先到“账号”页面登录拥有 Minecraft: Java Edition 的 Microsoft 账号。';
    }

    const list = $('accounts-list');
    if (list) {
      if (!accounts.length) {
        list.innerHTML = '<div class="empty-state">还没有登录任何 Microsoft 账号。</div>';
      } else {
        list.innerHTML = accounts.map((account) => {
          const activeClass = account.active ? ' is-active' : '';
          const current = account.active
            ? '<span class="pill pill-success">当前</span>'
            : `<button class="btn btn-secondary btn-sm" data-account-active="${escapeHtml(account.uuid)}" data-idle>设为当前</button>`;
          return `<div class="account-item${activeClass}">
            <div class="account-main">
              <div class="account-name">${escapeHtml(account.name)}</div>
              <div class="account-meta">${escapeHtml(account.uuid)}</div>
            </div>
            <div class="account-actions">
              ${current}
              <button class="btn btn-quiet btn-sm" data-account-remove="${escapeHtml(account.uuid)}" data-idle>移除</button>
            </div>
          </div>`;
        }).join('');
      }
    }

    const clientStatus = $('client-id-status');
    if (clientStatus) {
      clientStatus.textContent = clientConfigured ? '已配置（由本版本内置）' : '未配置';
      clientStatus.classList.toggle('warn-text', !clientConfigured);
    }
    const loginHint = $('login-hint');
    if (loginHint) {
      loginHint.textContent = clientConfigured
        ? '点击登录后会在浏览器中打开 Microsoft 授权页面。请使用拥有 Minecraft: Java Edition 的账号。'
        : '此版本尚未配置 Microsoft Client ID，暂时不能开始正版登录。';
    }
  }

  function showLoginPanel(event) {
    const panel = $('login-panel');
    if (panel) {
      panel.classList.remove('hidden');
    }
    const code = $('login-code');
    if (code) {
      code.textContent = event.user_code || '----';
    }
    const uri = $('login-uri');
    if (uri) {
      uri.textContent = event.verification_uri || '';
    }
    setStatus(`请在浏览器中输入设备代码：${event.user_code || ''}`);
  }

  function hideLoginPanel() {
    const panel = $('login-panel');
    if (panel) {
      panel.classList.add('hidden');
    }
    const code = $('login-code');
    if (code) {
      code.textContent = '----';
    }
    const uri = $('login-uri');
    if (uri) {
      uri.textContent = '';
    }
  }

  async function onLogin() {
    if (state.busy) {
      return;
    }
    setStatus('正在请求 Microsoft 设备代码…');
    const result = await apiCall('login');
    if (!result || result.ok === false) {
      toast((result && result.error) || '无法开始 Microsoft 登录', true);
      setStatus('登录未开始');
    }
  }

  async function onCancelLogin() {
    const result = await apiCall('cancel_login');
    if (!result || result.ok === false) {
      toast((result && result.error) || '无法取消登录', true);
    } else {
      setStatus('正在取消登录…');
    }
  }

  async function onAccountsListClick(event) {
    const activeButton = event.target.closest('[data-account-active]');
    if (activeButton) {
      const result = await apiCall('set_active_account', activeButton.dataset.accountActive);
      if (!result || result.ok === false) {
        toast((result && result.error) || '无法切换账号', true);
        return;
      }
      toast('已切换当前正版账号');
      await refreshState(false);
      return;
    }
    const removeButton = event.target.closest('[data-account-remove]');
    if (removeButton) {
      if (!window.confirm('确定从启动器移除这个正版账号？')) {
        return;
      }
      const result = await apiCall('remove_account', removeButton.dataset.accountRemove);
      if (!result || result.ok === false) {
        toast((result && result.error) || '无法移除账号', true);
        return;
      }
      toast('已移除账号');
      await refreshState(false);
    }
  }

  async function onOfficialLaunch() {
    const versionId = $('launch-version').value;
    if (!versionId) {
      toast('请先安装至少一个版本。', true);
      return;
    }
    setStatus('正在准备正版启动…');
    const result = await apiCall('launch', versionId);
    if (!result || result.ok === false) {
      toast((result && result.error) || '无法开始正版启动', true);
      setStatus('正版启动未开始');
    }
  }

  async function onRefreshState() {
    const ok = await refreshState(true);
    if (ok) {
      toast('状态已刷新');
    }
  }

  function setPage(page) {
    const target = page && $('page-' + page) ? page : 'home';
    state.currentPage = target;
    document.querySelectorAll('.nav-item').forEach((button) => {
      button.classList.toggle('is-active', button.dataset.page === target);
    });
    document.querySelectorAll('.page').forEach((section) => {
      section.classList.toggle('is-active', section.id === 'page-' + target);
    });
    const title = PAGE_TITLES[target] || PAGE_TITLES.home;
    $('page-title').textContent = title[0];
    $('page-subtitle').textContent = title[1];
    if (target === 'versions') {
      if (!state.versions && !state.versionsLoading) {
        loadVersions(false);
      } else if (state.versions) {
        renderVersionList();
      }
    }
    if (target === 'logs') {
      refreshLogs(true);
    }
  }

  async function loadVersions(refresh) {
    if (state.versionsLoading) {
      return;
    }
    state.versionsLoading = true;
    const refreshButton = $('refresh-versions-btn');
    if (refreshButton) {
      refreshButton.disabled = true;
    }
    $('versions-status').textContent = '正在读取官方版本清单…';
    if (!state.versions) {
      $('versions-list').innerHTML = '<div class="empty-state">正在加载版本清单…</div>';
    }
    const result = await apiCall('get_versions', Boolean(refresh));
    state.versionsLoading = false;
    if (refreshButton) {
      refreshButton.disabled = false;
    }
    if (!result || result.ok === false) {
      $('versions-status').textContent = `读取版本清单失败：${(result && result.error) || '未知错误'}`;
      toast('读取版本清单失败', true);
      return;
    }
    state.versions = result;
    renderVersionList();
  }

  function renderVersionList() {
    if (!state.versions) {
      return;
    }
    const allVersions = state.versions.versions || [];
    const type = $('version-type').value || 'release';
    const query = $('version-search').value.trim().toLowerCase();
    const installedSet = new Set(((state.data && state.data.installed) || []).map((version) => version.id));
    const filtered = allVersions.filter((version) => {
      if (version.type !== type) {
        return false;
      }
      return !query || version.id.toLowerCase().includes(query);
    });
    const shown = filtered.slice(0, 400);
    const rows = shown.map((version) => {
      const installed = installedSet.has(version.id);
      const date = version.release_time ? String(version.release_time).slice(0, 10) : '';
      const typeLabel = TYPE_LABELS[version.type] || version.type;
      return `<div class="version-row${installed ? ' is-installed' : ''}">
        <div class="version-main">
          <span class="version-id">${escapeHtml(version.id)}</span>
          <span class="pill pill-neutral">${escapeHtml(typeLabel)}</span>
          ${installed ? '<span class="pill pill-success">已安装</span>' : ''}
        </div>
        <span class="version-date">${escapeHtml(date)}</span>
        <button class="btn btn-secondary btn-sm" data-install="${escapeHtml(version.id)}" data-idle>安装</button>
      </div>`;
    }).join('');
    $('versions-list').innerHTML = rows || '<div class="empty-state">没有匹配的版本。请换一个关键词或切换版本类型。</div>';
    let status = `共 ${filtered.length} 个${type === 'release' ? '正式版' : '快照'}`;
    if (filtered.length > shown.length) {
      status += `，仅显示前 ${shown.length} 条，可用搜索定位更旧的版本`;
    }
    if (state.versions.warning) {
      status += ` · ${state.versions.warning}`;
    }
    $('versions-status').textContent = status;
    renderActionButtons();
  }

  function openInstallModal(versionId) {
    if (state.busy) {
      toast('当前有任务进行中，请稍候。', true);
      return;
    }
    state.modalVersion = versionId;
    state.modalLoaderValid = true;
    state.loaderRequestId += 1;
    $('install-modal-title').textContent = versionId;
    $('install-loader').value = 'vanilla';
    $('install-loader-version').disabled = false;
    $('install-loader-version').innerHTML = '<option value="">自动（优先最新稳定版）</option>';
    $('loader-version-field').classList.add('hidden');
    $('install-loader-hint').textContent = '将下载原版游戏文件，并自动检查 Java 运行时。';
    $('install-modal').classList.remove('hidden');
    renderActionButtons();
  }

  function closeInstallModal() {
    $('install-modal').classList.add('hidden');
    state.modalVersion = null;
    state.modalLoaderValid = true;
    state.loaderRequestId += 1;
    renderActionButtons();
  }

  async function onLoaderChange() {
    const kind = $('install-loader').value;
    const field = $('loader-version-field');
    const select = $('install-loader-version');
    const hint = $('install-loader-hint');
    if (kind === 'vanilla') {
      state.loaderRequestId += 1;
      state.modalLoaderValid = true;
      select.disabled = false;
      select.innerHTML = '<option value="">自动（优先最新稳定版）</option>';
      field.classList.add('hidden');
      hint.textContent = '将下载原版游戏文件，并自动检查 Java 运行时。';
      renderActionButtons();
      return;
    }
    state.modalLoaderValid = false;
    field.classList.remove('hidden');
    select.disabled = true;
    select.innerHTML = '<option value="">正在读取加载器版本…</option>';
    hint.textContent = `正在读取 ${LOADER_LABELS[kind] || kind} 可用版本…`;
    renderActionButtons();
    const versionId = state.modalVersion;
    const requestId = ++state.loaderRequestId;
    const result = await apiCall('get_loader_versions', kind, versionId);
    if (requestId !== state.loaderRequestId || state.modalVersion !== versionId) {
      return;
    }
    select.disabled = false;
    if (!result || result.ok === false) {
      select.innerHTML = '<option value="">读取失败</option>';
      hint.textContent = `加载器版本读取失败：${(result && result.error) || '未知错误'}`;
      state.modalLoaderValid = false;
      renderActionButtons();
      return;
    }
    const versions = result.versions || [];
    if (!versions.length) {
      select.innerHTML = '<option value="">没有可用版本</option>';
      hint.textContent = `当前 Minecraft ${versionId} 没有可用的 ${LOADER_LABELS[kind] || kind} 版本。`;
      state.modalLoaderValid = false;
      renderActionButtons();
      return;
    }
    select.innerHTML = '<option value="">自动（优先最新稳定版）</option>' + versions.map((item) => {
      const suffix = item.stable ? '' : '（测试版）';
      return `<option value="${escapeHtml(item.version)}">${escapeHtml(item.version)}${suffix}</option>`;
    }).join('');
    hint.textContent = `共找到 ${versions.length} 个 ${LOADER_LABELS[kind] || kind} 版本，默认使用最新稳定版。`;
    state.modalLoaderValid = true;
    renderActionButtons();
  }

  async function onConfirmInstall() {
    if (!state.modalVersion) {
      return;
    }
    const kind = $('install-loader').value;
    if (kind !== 'vanilla' && !state.modalLoaderValid) {
      return;
    }
    const loaderVersion = $('install-loader-version').value || null;
    const versionId = state.modalVersion;
    const result = await apiCall('install', versionId, kind === 'vanilla' ? null : kind, loaderVersion);
    if (!result || result.ok === false) {
      toast((result && result.error) || '无法开始安装', true);
      return;
    }
    closeInstallModal();
    setStatus(`已开始安装：${versionId}`);
  }

  async function refreshLogs(silent = false) {
    const activity = await apiCall('get_activity_log');
    if (activity && activity.ok !== false) {
      const target = $('activity-log');
      const text = activity.text || '暂无运行记录。';
      if (target && target.textContent !== text) {
        target.textContent = text;
        target.scrollTop = target.scrollHeight;
      }
    } else if (!silent) {
      toast((activity && activity.error) || '读取运行日志失败', true);
    }
    const game = await apiCall('get_game_log');
    if (game && game.ok !== false) {
      const target = $('game-log');
      const text = game.text || '暂无游戏日志。';
      if (target && target.textContent !== text) {
        target.textContent = text;
        target.scrollTop = target.scrollHeight;
      }
      $('game-log-name').textContent = game.name ? `最新：${game.name}` : '';
    } else if (!silent) {
      toast((game && game.error) || '读取游戏日志失败', true);
    }
  }

  function handleEvent(event) {
    if (!event || !event.type) {
      return;
    }
    switch (event.type) {
      case 'busy':
        setBusy(Boolean(event.busy), event.label || '');
        break;
      case 'message':
        setStatus(event.text || '');
        scheduleLogRefresh();
        break;
      case 'progress':
        showProgress(event);
        break;
      case 'error':
        setStatus(`错误：${event.message || '操作失败'}`);
        toast(event.message || '操作失败', true, 6000);
        scheduleLogRefresh();
        break;
      case 'login_code':
        showLoginPanel(event);
        break;
      case 'login_success':
        hideLoginPanel();
        toast('正版登录成功', false);
        break;
      case 'task_done':
        if (event.label === '登录正版账号') {
          hideLoginPanel();
        }
        setBusy(false, '');
        hideProgress();
        refreshState(false);
        scheduleLogRefresh();
        break;
      case 'launch_started':
        toast(`游戏已启动：${event.version_id}`, false);
        setStatus('游戏已启动，可查看日志。');
        scheduleLogRefresh();
        break;
      case 'launch_exit':
        toast(`游戏已退出（退出码 ${event.code}）`, event.code !== 0, 5000);
        setStatus(event.code === 0 ? '游戏已正常退出。' : `游戏已退出，退出码 ${event.code}。`);
        scheduleLogRefresh();
        break;
      default:
        break;
    }
  }

  function bindEvents() {
    document.querySelectorAll('.nav-item').forEach((button) => {
      button.addEventListener('click', () => setPage(button.dataset.page));
    });
    $('quick-versions-btn').addEventListener('click', () => setPage('versions'));
    $('quick-logs-btn').addEventListener('click', () => setPage('logs'));
    $('refresh-state-btn').addEventListener('click', onRefreshState);
    const officialLaunchButton = $('official-launch-btn');
    if (officialLaunchButton) {
      officialLaunchButton.addEventListener('click', onOfficialLaunch);
    }
    const homeAccountsButton = $('home-go-accounts-btn');
    if (homeAccountsButton) {
      homeAccountsButton.addEventListener('click', () => setPage('accounts'));
    }
    const loginButton = $('login-btn');
    if (loginButton) {
      loginButton.addEventListener('click', onLogin);
    }
    const loginCancelButton = $('login-cancel-btn');
    if (loginCancelButton) {
      loginCancelButton.addEventListener('click', onCancelLogin);
    }
    const accountsList = $('accounts-list');
    if (accountsList) {
      accountsList.addEventListener('click', onAccountsListClick);
    }

    $('launch-version').addEventListener('change', () => {
      updateLaunchMeta();
      renderInstalledList();
    });
    $('installed-list').addEventListener('click', (event) => {
      const target = event.target.closest('[data-select-version]');
      if (!target) {
        return;
      }
      $('launch-version').value = target.dataset.selectVersion;
      updateLaunchMeta();
      renderInstalledList();
    });

    $('version-search').addEventListener('input', () => {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(renderVersionList, 120);
    });
    $('version-type').addEventListener('change', renderVersionList);
    $('refresh-versions-btn').addEventListener('click', () => loadVersions(true));
    $('versions-list').addEventListener('click', (event) => {
      const target = event.target.closest('[data-install]');
      if (target) {
        openInstallModal(target.dataset.install);
      }
    });

    $('install-modal-close').addEventListener('click', closeInstallModal);
    $('install-modal').addEventListener('click', (event) => {
      if (event.target === $('install-modal')) {
        closeInstallModal();
      }
    });
    $('install-loader').addEventListener('change', onLoaderChange);
    $('install-confirm-btn').addEventListener('click', onConfirmInstall);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !$('install-modal').classList.contains('hidden')) {
        closeInstallModal();
      }
    });

    $('open-logs-btn').addEventListener('click', async () => {
      const result = await apiCall('open_directory', 'logs');
      if (!result || result.ok === false) {
        toast((result && result.error) || '无法打开日志目录', true);
      }
    });
    $('refresh-logs-btn').addEventListener('click', () => refreshLogs(false));

    setInterval(() => {
      if (state.ready && state.currentPage === 'logs') {
        refreshLogs(true);
      }
    }, 3000);
  }

  window.mzPush = (event) => {
    try {
      handleEvent(event);
    } catch (error) {
      // Keep a UI error from breaking the bridge callback.
      console.error(error);
    }
  };

  async function init() {
    if (state.ready || state.initializing) {
      return;
    }
    if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api.get_state !== 'function') {
      setTimeout(waitForApi, 120);
      return;
    }
    state.initializing = true;
    let ok = false;
    try {
      ok = await refreshState(false, true);
    } catch (error) {
      setStatus(`界面初始化失败：${error && error.message ? error.message : String(error)}`);
    } finally {
      state.initializing = false;
    }
    if (!ok) {
      state.initFailures += 1;
      if (state.initFailures < 10) {
        setTimeout(waitForApi, 300);
      } else {
        setStatus('无法读取启动器状态，请重新打开窗口。');
      }
      return;
    }
    state.initFailures = 0;
    state.ready = true;
    setPage('home');
    setStatus('就绪');
  }

  function waitForApi() {
    if (state.ready || state.initializing) {
      return;
    }
    if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api.get_state !== 'function') {
      setTimeout(waitForApi, 120);
      return;
    }
    init();
  }

  let started = false;
  function startApp() {
    if (started) {
      return;
    }
    started = true;
    bindEvents();
    waitForApi();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startApp);
  } else {
    startApp();
  }
  window.addEventListener('pywebviewready', () => {
    if (started) {
      waitForApi();
    }
  });
})();
