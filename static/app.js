/*
 * 苍穹外卖 Web 系统 —— 三端单页前端（WP6）
 * 原生 HTML/CSS/JS，同源调用 /api/v1/**，无构建链。
 */
(function (global) {
  'use strict';

  var API_PREFIX = '/api/v1';
  var TOKEN_KEY = 'sky_takeout_token';
  var USER_KEY = 'sky_takeout_user';
  var MAX_QUANTITY = 99;
  var QTY_LIMIT_MESSAGE = '单菜品最多 99 份';

  /* ------------------------------------------------------------------
   * 纯函数（无 DOM 依赖，可在 Node.js 中通过 module.exports 调用）
   * ------------------------------------------------------------------ */

  function formatMoney(cents) {
    var value = Number(cents);
    if (!isFinite(value)) {
      value = 0;
    }
    var sign = value < 0 ? '-' : '';
    var abs = Math.abs(Math.round(value));
    var yuan = Math.floor(abs / 100);
    var rest = abs % 100;
    var frac = rest < 10 ? '0' + rest : String(rest);
    return sign + yuan + '.' + frac;
  }

  function escapeHtml(text) {
    return String(text === null || text === undefined ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function clampQuantity(value) {
    var n = parseInt(value, 10);
    if (!isFinite(n)) {
      n = 1;
    }
    if (n < 1) {
      n = 1;
    }
    if (n > MAX_QUANTITY) {
      n = MAX_QUANTITY;
    }
    return n;
  }

  function orderStatusLabel(status) {
    var map = {
      pending_pay: '待支付',
      pending_accept: '待接单',
      accepted: '已接单',
      delivering: '配送中',
      completed: '已完成',
      cancelled: '已取消'
    };
    return map[status] || String(status || '未知状态');
  }

  /* ------------------------------------------------------------------
   * 浏览器端实现
   * ------------------------------------------------------------------ */

  var state = {
    token: null,
    user: null,
    route: {name: 'stores', params: {}},
    storeSearch: '',
    activeCategory: 'all',
    cartStoreId: null
  };

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $all(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function readStorage() {
    try {
      state.token = global.localStorage.getItem(TOKEN_KEY) || null;
      var raw = global.localStorage.getItem(USER_KEY);
      state.user = raw ? JSON.parse(raw) : null;
    } catch (err) {
      state.token = null;
      state.user = null;
    }
  }

  function writeSession(token, user) {
    state.token = token;
    state.user = user;
    try {
      if (token) {
        global.localStorage.setItem(TOKEN_KEY, token);
        global.localStorage.setItem(USER_KEY, JSON.stringify(user || {}));
      } else {
        global.localStorage.removeItem(TOKEN_KEY);
        global.localStorage.removeItem(USER_KEY);
      }
    } catch (err) {
      /* 存储不可用时静默降级为内存会话 */
    }
  }

  /* ---------------------------- API 封装 ---------------------------- */

  function apiRequest(method, path, body) {
    var headers = {'Content-Type': 'application/json'};
    if (state.token) {
      headers.Authorization = 'Bearer ' + state.token;
    }
    var options = {method: method, headers: headers};
    if (body !== undefined && body !== null) {
      options.body = JSON.stringify(body);
    }
    return fetch(API_PREFIX + path, options).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (err) {
            data = {detail: text};
          }
        }
        if (!res.ok) {
          var error = new Error(extractError(data) || '请求失败');
          error.status = res.status;
          error.payload = data;
          if (res.status === 401) {
            writeSession(null, null);
          }
          throw error;
        }
        return data;
      });
    });
  }

  function extractError(data) {
    if (!data) {
      return '';
    }
    if (typeof data.detail === 'string') {
      return data.detail;
    }
    if (data.detail && typeof data.detail === 'object') {
      return extractError(data.detail);
    }
    return data.message || '';
  }

  function apiGet(path) {
    return apiRequest('GET', path);
  }

  function apiPost(path, body) {
    return apiRequest('POST', path, body || {});
  }

  function apiPatch(path, body) {
    return apiRequest('PATCH', path, body || {});
  }

  /* ---------------------------- Toast 反馈 -------------------------- */

  function showToast(message, kind, action) {
    var host = $('#toast-region');
    if (!host) {
      return;
    }
    var toast = document.createElement('div');
    toast.className = 'toast toast--' + (kind || 'info');
    toast.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    var text = document.createElement('span');
    text.className = 'toast__text';
    text.textContent = message;
    toast.appendChild(text);
    if (action) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn--small toast__action';
      btn.textContent = action.label;
      btn.addEventListener('click', function () {
        host.removeChild(toast);
        if (action.onAction) {
          action.onAction();
        }
      });
      toast.appendChild(btn);
    }
    host.appendChild(toast);
    if (kind !== 'error') {
      global.setTimeout(function () {
        if (toast.parentNode) {
          toast.parentNode.removeChild(toast);
        }
      }, 4000);
    }
  }

  /* ---------------------------- 弹窗 -------------------------------- */

  var dialogState = {lastFocus: null};

  function openDialog(config) {
    closeDialog(true);
    var overlay = $('#modal-root');
    if (!overlay) {
      return;
    }
    overlay.innerHTML = '';
    overlay.hidden = false;
    dialogState.lastFocus = document.activeElement;

    var dialog = document.createElement('div');
    dialog.className = 'dialog';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'dialog-title');

    var title = document.createElement('h2');
    title.id = 'dialog-title';
    title.className = 'dialog__title';
    title.textContent = config.title || '确认操作';
    dialog.appendChild(title);

    if (config.message) {
      var msg = document.createElement('p');
      msg.className = 'dialog__message';
      msg.textContent = config.message;
      dialog.appendChild(msg);
    }

    var input = null;
    var errorNode = null;
    if (config.inputLabel) {
      var field = document.createElement('div');
      field.className = 'field';
      var label = document.createElement('label');
      label.className = 'field__label';
      label.setAttribute('for', 'dialog-input');
      label.textContent = config.inputLabel;
      input = document.createElement('input');
      input.id = 'dialog-input';
      input.className = 'field__input';
      input.type = config.inputType || 'text';
      input.required = true;
      errorNode = document.createElement('p');
      errorNode.className = 'field__error';
      errorNode.id = 'dialog-input-error';
      errorNode.hidden = true;
      input.setAttribute('aria-describedby', 'dialog-input-error');
      field.appendChild(label);
      field.appendChild(input);
      field.appendChild(errorNode);
      dialog.appendChild(field);
    }

    var secondInput = null;
    var secondErrorNode = null;
    if (config.secondInputLabel) {
      var secondField = document.createElement('div');
      secondField.className = 'field';
      var secondLabel = document.createElement('label');
      secondLabel.className = 'field__label';
      secondLabel.setAttribute('for', 'dialog-second-input');
      secondLabel.textContent = config.secondInputLabel;
      secondInput = document.createElement('input');
      secondInput.id = 'dialog-second-input';
      secondInput.className = 'field__input';
      secondInput.type = 'text';
      secondInput.required = true;
      secondErrorNode = document.createElement('p');
      secondErrorNode.className = 'field__error';
      secondErrorNode.id = 'dialog-second-input-error';
      secondErrorNode.hidden = true;
      secondInput.setAttribute('aria-describedby', 'dialog-second-input-error');
      secondField.appendChild(secondLabel);
      secondField.appendChild(secondInput);
      secondField.appendChild(secondErrorNode);
      dialog.appendChild(secondField);
    }

    var actions = document.createElement('div');
    actions.className = 'dialog__actions';

    var cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn btn--secondary';
    cancelBtn.textContent = config.cancelText || '取消';
    cancelBtn.addEventListener('click', function () {
      closeDialog();
    });
    actions.appendChild(cancelBtn);

    var confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'btn btn--primary';
    confirmBtn.textContent = config.confirmText || '确认';
    confirmBtn.addEventListener('click', function () {
      var value = input ? input.value : null;
      if (input && !String(value || '').trim()) {
        errorNode.hidden = false;
        errorNode.textContent = config.inputErrorText || '请输入必填内容';
        input.classList.add('field__input--invalid');
        input.focus();
        return;
      }
      if (input) {
        errorNode.hidden = true;
        input.classList.remove('field__input--invalid');
      }
      if (secondInput && !secondInput.value.trim()) {
        secondErrorNode.hidden = false;
        secondErrorNode.textContent = config.secondInputErrorText || '请输入必填内容';
        secondInput.classList.add('field__input--invalid');
        secondInput.focus();
        return;
      }
      if (secondInput) {
        secondErrorNode.hidden = true;
        secondInput.classList.remove('field__input--invalid');
      }
      var secondValue = secondInput ? secondInput.value : null;
      closeDialog();
      if (config.onConfirm) {
        config.onConfirm(value, secondValue);
      }
    });
    actions.appendChild(confirmBtn);
    dialog.appendChild(actions);
    overlay.appendChild(dialog);

    overlay.onkeydown = function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeDialog();
        return;
      }
      if (event.key === 'Tab') {
        var focusables = $all('button, input, [href], select, textarea', dialog);
        if (!focusables.length) {
          return;
        }
        var first = focusables[0];
        var last = focusables[focusables.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    overlay.onclick = function (event) {
      if (event.target === overlay) {
        closeDialog();
      }
    };

    if (input) {
      input.focus();
    } else {
      confirmBtn.focus();
    }
  }

  function closeDialog(silent) {
    var overlay = $('#modal-root');
    if (!overlay) {
      return;
    }
    overlay.hidden = true;
    overlay.innerHTML = '';
    overlay.onkeydown = null;
    overlay.onclick = null;
    if (!silent && dialogState.lastFocus && typeof dialogState.lastFocus.focus === 'function') {
      try {
        dialogState.lastFocus.focus();
      } catch (err) {
        /* 焦点目标可能已卸载 */
      }
    }
    dialogState.lastFocus = null;
  }

  /* ---------------------------- 路由 -------------------------------- */

  function parseHash() {
    var raw = (global.location.hash || '#/stores').replace(/^#/, '');
    var parts = raw.split('/').filter(Boolean);
    if (!parts.length) {
      return {name: 'stores', params: {}};
    }
    if (parts[0] === 'stores' && parts[1]) {
      return {name: 'store', params: {storeId: parts[1]}};
    }
    if (parts[0] === 'orders' && parts[1]) {
      return {name: 'order', params: {orderId: parts[1]}};
    }
    if (parts[0] === 'orders') {
      return {name: 'orders', params: {}};
    }
    if (parts[0] === 'cart') {
      return {name: 'cart', params: {}};
    }
    if (parts[0] === 'merchant') {
      return {name: parts[1] === 'dishes' ? 'merchant-dishes' : 'merchant-orders', params: {}};
    }
    if (parts[0] === 'admin') {
      var sub = parts[1] || 'merchants';
      if (sub === 'categories') {
        return {name: 'admin-categories', params: {}};
      }
      if (sub === 'audit-logs') {
        return {name: 'admin-audit', params: {}};
      }
      return {name: 'admin-merchants', params: {}};
    }
    return {name: parts[0], params: {}};
  }

  function navigate(hash) {
    if (global.location.hash === hash) {
      render();
    } else {
      global.location.hash = hash;
    }
  }

  /* ---------------------------- 通用渲染 ---------------------------- */

  function clear(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function button(label, className, onClick) {
    var btn = el('button', 'btn ' + (className || 'btn--secondary'), label);
    btn.type = 'button';
    btn.addEventListener('click', onClick);
    return btn;
  }

  function sectionTitle(text) {
    return el('h2', 'section__title', text);
  }

  function emptyState(text) {
    var box = el('div', 'empty-state');
    box.appendChild(el('p', 'empty-state__text', text));
    return box;
  }

  function errorState(message, onRetry) {
    var box = el('div', 'error-state');
    box.setAttribute('role', 'alert');
    box.appendChild(el('p', 'error-state__text', message || '加载失败'));
    if (onRetry) {
      box.appendChild(button('刷新重试', 'btn--primary', onRetry));
    }
    return box;
  }

  function renderNav() {
    var nav = $('#role-nav');
    clear(nav);
    var links = [];
    links.push({label: '店铺', hash: '#/stores'});
    if (state.user) {
      links.push({label: '我的订单', hash: '#/orders'});
      links.push({label: '购物车', hash: '#/cart'});
      if (state.user.role === 'merchant') {
        links.push({label: '商家订单看板', hash: '#/merchant/orders'});
        links.push({label: '菜品管理', hash: '#/merchant/dishes'});
      }
      if (state.user.role === 'admin') {
        links.push({label: '商家审核', hash: '#/admin/merchants'});
        links.push({label: '分类维护', hash: '#/admin/categories'});
        links.push({label: '审计日志', hash: '#/admin/audit-logs'});
      }
    }
    links.forEach(function (item) {
      var a = el('a', 'nav__link', item.label);
      a.href = item.hash;
      nav.appendChild(a);
    });
  }

  function renderAccount() {
    var box = $('#auth-area');
    clear(box);
    if (state.user) {
      box.appendChild(el('span', 'account-bar__name', state.user.username));
      box.appendChild(button('退出登录', 'btn--secondary', function () {
        writeSession(null, null);
        showToast('已退出登录', 'info');
        navigate('#/stores');
        render();
      }));
    } else {
      box.appendChild(button('登录', 'btn--secondary', function () {
        openLoginDialog();
      }));
      box.appendChild(button('注册', 'btn--primary', function () {
        openRegisterDialog();
      }));
    }
  }

  function requireLogin() {
    if (state.user) {
      return true;
    }
    showToast('请先登录后再继续操作', 'error', {
      label: '去登录',
      onAction: function () {
        openLoginDialog();
      }
    });
    return false;
  }

  function handleApiError(error, onRetry) {
    var status = error && error.status;
    if (status === 401) {
      renderNav();
      renderAccount();
      showToast('登录状态已失效，请重新登录', 'error', {
        label: '去登录',
        onAction: function () {
          openLoginDialog();
        }
      });
      return;
    }
    var message = (error && error.message) || '请求失败，请稍后重试';
    if (status === 409) {
      showToast(message + '（并发冲突，卡片保持原位）', 'error', {
        label: '刷新',
        onAction: function () {
          if (onRetry) {
            onRetry();
          } else {
            render();
          }
        }
      });
      return;
    }
    showToast(message, 'error', {
      label: '刷新',
      onAction: function () {
        if (onRetry) {
          onRetry();
        } else {
          render();
        }
      }
    });
  }

  /* ---------------------------- 登录/注册 ---------------------------- */

  function openLoginDialog() {
    openDialog({
      title: '登录',
      message: '请使用已有账号登录以继续点餐。',
      inputLabel: '用户名',
      confirmText: '登录',
      inputErrorText: '用户名不能为空',
      onConfirm: function (username) {
        openPasswordDialog(username, 'login');
      }
    });
  }

  function openRegisterDialog() {
    openDialog({
      title: '注册顾客账号',
      message: '注册后自动获得顾客角色，可浏览、加购与下单。',
      inputLabel: '用户名',
      confirmText: '下一步',
      inputErrorText: '用户名不能为空',
      onConfirm: function (username) {
        openPasswordDialog(username, 'register');
      }
    });
  }

  function openPasswordDialog(username, mode) {
    openDialog({
      title: mode === 'register' ? '设置密码' : '输入密码',
      message: '账号：' + username + '，请输入 6~32 位密码。',
      inputLabel: '密码',
      inputType: 'password',
      confirmText: mode === 'register' ? '注册' : '登录',
      inputErrorText: '密码不能为空',
      onConfirm: function (password) {
        var req = mode === 'register'
          ? apiPost('/auth/register', {username: username, password: password}).then(function () {
              return apiPost('/auth/login', {username: username, password: password});
            })
          : apiPost('/auth/login', {username: username, password: password});
        req.then(function (data) {
          writeSession(data.access_token, data.user || {});
          showToast(mode === 'register' ? '注册成功，已自动登录' : '登录成功', 'info');
          renderNav();
          renderAccount();
          render();
        }).catch(function (error) {
          showToast((error && error.message) || '登录失败', 'error');
        });
      }
    });
  }

  /* ---------------------------- 店铺列表 ---------------------------- */

  function renderStores(main) {
    var hero = el('section', 'hero');
    hero.appendChild(el('h1', 'hero__title', '选择店铺'));
    hero.appendChild(el('p', 'hero__desc', '浏览已过审并营业中的店铺，选择心仪店铺开始点餐。'));
    main.appendChild(hero);

    var searchWrap = el('div', 'search-bar');
    var input = el('input', 'field__input search-bar__input');
    input.type = 'search';
    input.id = 'store-search';
    input.placeholder = '按店铺名称或描述即时筛选';
    input.value = state.storeSearch;
    input.setAttribute('aria-label', '按店铺名称或描述搜索');
    var activeStoreCategory = 'all';
    var categoryPills = el('div', 'category-bar');
    categoryPills.id = 'store-category-pills';
    categoryPills.setAttribute('aria-label', '店铺分类快捷筛选');
    var quickCats = [
      {key: 'all', label: '全部门店'},
      {key: '川', label: '川湘热辣'},
      {key: '粤', label: '粤式鲜味'},
      {key: 'open', label: '营业中'}
    ];

    var listWrap = el('div', 'store-list');
    listWrap.id = 'store-list';
    listWrap.appendChild(el('p', 'loading-text', '正在加载店铺…'));

    var allStores = [];
    function renderQuickPills() {
      clear(categoryPills);
      quickCats.forEach(function (cat) {
        var active = activeStoreCategory === cat.key;
        var pill = el('button', 'category-bar__tab' + (active ? ' category-bar__tab--active is-active' : ''), cat.label);
        pill.type = 'button';
        pill.setAttribute('aria-pressed', active ? 'true' : 'false');
        pill.addEventListener('click', function () {
          activeStoreCategory = cat.key;
          renderQuickPills();
          applyStoreFilter();
        });
        categoryPills.appendChild(pill);
      });
    }

    function applyStoreFilter() {
      var keyword = input.value.trim();
      state.storeSearch = keyword;
      var q = keyword.toLowerCase();
      clear(listWrap);
      var filtered = allStores.filter(function (store) {
        var name = String((store && store.store_name) || '');
        var desc = String((store && store.description) || '');
        var matchCat = true;
        if (activeStoreCategory === 'open') {
          matchCat = store && store.business_status === 'open';
        } else if (activeStoreCategory !== 'all') {
          matchCat = (name + desc).indexOf(activeStoreCategory) !== -1;
        }
        var matchQ = !q || name.toLowerCase().indexOf(q) !== -1 || desc.toLowerCase().indexOf(q) !== -1;
        return matchCat && matchQ;
      });
      if (!filtered.length) {
        listWrap.appendChild(emptyState('暂无匹配店铺，换个关键词或分类试试。'));
        return;
      }
      filtered.forEach(function (store) {
        listWrap.appendChild(storeCard(store));
      });
    }

    renderQuickPills();
    input.addEventListener('input', applyStoreFilter);
    input.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        applyStoreFilter();
      }
    });
    var searchBtn = button('搜索', 'btn--primary', applyStoreFilter);
    searchWrap.appendChild(input);
    searchWrap.appendChild(searchBtn);
    main.appendChild(searchWrap);
    main.appendChild(categoryPills);
    main.appendChild(listWrap);

    apiGet('/stores').then(function (data) {
      allStores = normalizeList(data);
      applyStoreFilter();
    }).catch(function (error) {
      clear(listWrap);
      listWrap.appendChild(errorState((error && error.message) || '店铺加载失败', function () {
        render();
      }));
    });
  }

  function normalizeList(data) {
    if (Array.isArray(data)) {
      return data;
    }
    if (data && Array.isArray(data.items)) {
      return data.items;
    }
    return [];
  }

  function detectFoodTheme(text) {
    var s = String(text || '');
    if (/川|辣|宫保|麻婆|毛血旺|水煮|麻辣/.test(s)) {
      return { kind: 'spicy', pill: '川香招牌' };
    }
    if (/粤|清|汤|蒸|粥|白切|虾饺|点心/.test(s)) {
      return { kind: 'canton', pill: '粤式鲜味' };
    }
    if (/饮|茶|汁|水|奶|咖啡|果|豆浆/.test(s)) {
      return { kind: 'drink', pill: '冰爽饮品' };
    }
    return { kind: 'warm', pill: '匠心推荐' };
  }

  function buildCoverSvg(kind) {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 64 64');
    svg.setAttribute('class', 'cover-svg');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');

    function add(tag, attrs) {
      var node = document.createElementNS(ns, tag);
      Object.keys(attrs).forEach(function (k) {
        node.setAttribute(k, String(attrs[k]));
      });
      svg.appendChild(node);
    }

    if (kind === 'spicy') {
      add('circle', { cx: 32, cy: 36, r: 20, fill: '#fff7ed', opacity: '0.92' });
      add('path', { d: 'M14 34h36a18 18 0 0 1-36 0Z', fill: '#dc2626' });
      add('path', { d: 'M16 34c2-7 8-11 16-11s14 4 16 11Z', fill: '#fb923c' });
      add('path', { d: 'M24 20c0-4 2-6 2-8M32 18c0-4 2-6 2-8M40 20c0-4 2-6 2-8', stroke: '#ffffff', 'stroke-width': '2.5', 'stroke-linecap': 'round', fill: 'none' });
      add('circle', { cx: 26, cy: 31, r: 2.5, fill: '#fef08a' });
      add('circle', { cx: 36, cy: 30, r: 2.2, fill: '#dc2626' });
    } else if (kind === 'canton') {
      add('circle', { cx: 32, cy: 34, r: 20, fill: '#ecfdf5', opacity: '0.92' });
      add('path', { d: 'M14 35h36a18 18 0 0 1-36 0Z', fill: '#0f766e' });
      add('rect', { x: 18, y: 29, width: 28, height: 6, rx: 3, fill: '#fde68a' });
      add('circle', { cx: 25, cy: 26, r: 5, fill: '#ffffff' });
      add('circle', { cx: 39, cy: 26, r: 5, fill: '#ffffff' });
      add('circle', { cx: 32, cy: 23, r: 5, fill: '#fef3c7' });
    } else if (kind === 'drink') {
      add('circle', { cx: 32, cy: 34, r: 20, fill: '#fffbeb', opacity: '0.92' });
      add('path', { d: 'M22 22h20l-3 28H25Z', fill: '#f59e0b' });
      add('rect', { x: 20, y: 18, width: 24, height: 5, rx: 2.5, fill: '#ffffff' });
      add('path', { d: 'M34 18l4-8', stroke: '#c2410c', 'stroke-width': '3', 'stroke-linecap': 'round' });
      add('circle', { cx: 29, cy: 36, r: 2.5, fill: '#fef3c7' });
      add('circle', { cx: 35, cy: 42, r: 2.8, fill: '#fef3c7' });
    } else {
      add('circle', { cx: 32, cy: 34, r: 20, fill: '#fff7ed', opacity: '0.92' });
      add('rect', { x: 14, y: 22, width: 36, height: 26, rx: 6, fill: '#ea580c' });
      add('rect', { x: 18, y: 26, width: 13, height: 18, rx: 3, fill: '#ffffff' });
      add('rect', { x: 33, y: 26, width: 13, height: 8, rx: 3, fill: '#fed7aa' });
      add('rect', { x: 33, y: 36, width: 13, height: 8, rx: 3, fill: '#fde68a' });
    }
    return svg;
  }

  function coverBanner(text, pillOverride, isDish) {
    var theme = detectFoodTheme(text);
    var prefix = isDish ? 'dish-cover' : 'store-cover';
    var box = el('div', prefix + ' ' + prefix + '--' + theme.kind);
    box.appendChild(buildCoverSvg(theme.kind));
    box.appendChild(el('span', 'cover-pill', pillOverride || theme.pill));
    return box;
  }

  function storeCard(store) {
    var card = el('article', 'card store-card');
    var open = store.business_status === 'open';
    card.appendChild(coverBanner((store.store_name || '') + ' ' + (store.description || ''), open ? '热销门店' : '休息中', false));
    card.appendChild(el('h2', 'card__title', store.store_name || '未命名店铺'));
    card.appendChild(el('p', 'card__desc', store.description || '暂无店铺描述'));
    var badge = el('span', 'badge ' + (open ? 'badge--ok' : 'badge--muted'), open ? '营业中' : '已打烊');
    card.appendChild(badge);
    var action = button('进店点餐', 'btn--primary', function () {
      navigate('#/stores/' + store.id);
    });
    card.appendChild(action);
    return card;
  }

  /* ---------------------------- 菜单页 ------------------------------ */

  function renderStore(main, storeId) {
    var head = el('section', 'hero hero--compact');
    head.appendChild(el('h1', 'hero__title', '店铺菜单'));
    main.appendChild(head);

    var categoryBar = el('nav', 'category-bar');
    categoryBar.setAttribute('aria-label', '菜品分类');
    categoryBar.id = 'category-bar';
    main.appendChild(categoryBar);

    var menuWrap = el('div', 'menu-list');
    menuWrap.id = 'menu-list';
    menuWrap.appendChild(el('p', 'loading-text', '正在加载菜单…'));
    main.appendChild(menuWrap);

    apiGet('/stores/' + storeId).then(function (store) {
      clear(head);
      head.appendChild(el('h1', 'hero__title', store.store_name || '店铺菜单'));
      var open = store.business_status === 'open';
      head.appendChild(el('p', 'hero__desc', open ? '营业中，可正常下单。' : '已打烊：暂不可加购或下单。'));
      return apiGet('/stores/' + storeId + '/menu');
    }).then(function (data) {
      var dishes = normalizeList(data);
      renderCategoryBar(categoryBar, dishes, menuWrap, storeId);
    }).catch(function (error) {
      clear(menuWrap);
      menuWrap.appendChild(errorState((error && error.message) || '菜单加载失败', function () {
        render();
      }));
    });
  }

  function renderCategoryBar(bar, dishes, menuWrap, storeId) {
    clear(bar);
    var groups = {};
    dishes.forEach(function (dish) {
      var key = dish.category_name || dish.category || '全部菜品';
      if (!groups[key]) {
        groups[key] = [];
      }
      groups[key].push(dish);
    });
    var keys = ['all'].concat(Object.keys(groups));
    if (state.activeCategory !== 'all' && !groups[state.activeCategory]) {
      state.activeCategory = 'all';
    }
    keys.forEach(function (key) {
      var label = key === 'all' ? '全部' : key;
      var tab = el('button', 'category-bar__tab' + (state.activeCategory === key ? ' category-bar__tab--active' : ''), label);
      tab.type = 'button';
      tab.setAttribute('aria-pressed', state.activeCategory === key ? 'true' : 'false');
      tab.addEventListener('click', function () {
        state.activeCategory = key;
        renderCategoryBar(bar, dishes, menuWrap, storeId);
      });
      bar.appendChild(tab);
    });

    clear(menuWrap);
    var visible = state.activeCategory === 'all' ? dishes : (groups[state.activeCategory] || []);
    if (!visible.length) {
      menuWrap.appendChild(emptyState('该分类暂无在售菜品。'));
      return;
    }
    visible.forEach(function (dish) {
      menuWrap.appendChild(dishCard(dish, storeId));
    });
  }

  function dishCard(dish, storeId) {
    var card = el('article', 'card dish-card');
    var dishTag = dish.category_name || dish.category || '';
    card.appendChild(coverBanner((dish.name || '') + ' ' + dishTag + ' ' + (dish.description || ''), dishTag || undefined, true));
    card.appendChild(el('h2', 'card__title', dish.name || '未命名菜品'));
    var specLabel = (!dish.spec || dish.spec === 'standard') ? '标准份' : String(dish.spec);
    card.appendChild(el('span', 'spec-tag', '规格：' + specLabel));
    card.appendChild(el('p', 'card__desc', dish.description || '暂无描述'));
    var price = el('p', 'price-text', '¥' + formatMoney(dish.price));
    card.appendChild(price);
    if (dish.on_sale === 0) {
      card.appendChild(el('p', 'badge badge--muted', '已下架（不可加购）'));
      return card;
    }

    var qtyRow = el('div', 'qty-row');
    var minus = button('−', 'btn--secondary qty-btn', function () {
      var value = clampQuantity(input.value) - 1;
      input.value = clampQuantity(value);
      syncQty();
    });
    var input = el('input', 'field__input qty-input');
    input.type = 'number';
    input.min = '1';
    input.max = String(MAX_QUANTITY);
    input.value = '1';
    input.setAttribute('aria-label', '购买数量');
    var plus = button('+', 'btn--secondary qty-btn', function () {
      input.value = clampQuantity(Number(input.value) + 1);
      syncQty();
    });
    var hint = el('p', 'field__error');
    hint.id = 'qty-hint-' + dish.id;
    hint.hidden = true;

    function syncQty() {
      var value = clampQuantity(input.value);
      input.value = String(value);
      var atMax = value >= MAX_QUANTITY;
      plus.disabled = atMax;
      minus.disabled = value <= 1;
      if (atMax) {
        hint.hidden = false;
        hint.textContent = QTY_LIMIT_MESSAGE;
      } else {
        hint.hidden = true;
        hint.textContent = '';
      }
    }
    input.addEventListener('change', syncQty);
    input.addEventListener('input', syncQty);
    syncQty();

    qtyRow.appendChild(minus);
    qtyRow.appendChild(input);
    qtyRow.appendChild(plus);
    card.appendChild(qtyRow);
    card.appendChild(hint);

    card.appendChild(button('+ 加入购物车', 'btn--primary', function () {
      if (!requireLogin()) {
        return;
      }
      apiPost('/cart/items', {
        store_id: Number(storeId),
        dish_id: dish.id,
        spec: dish.spec || 'standard',
        quantity: clampQuantity(input.value)
      }).then(function () {
        showToast('已加入购物车：' + (dish.name || '菜品'), 'info');
      }).catch(function (error) {
        handleApiError(error, function () {
          render();
        });
      });
    }));
    return card;
  }

  /* ---------------------------- 购物车 ------------------------------ */

  function renderCart(main) {
    main.appendChild(el('h1', 'page__title', '购物车'));
    var wrap = el('div', 'stack');
    wrap.id = 'cart-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载购物车…'));
    main.appendChild(wrap);

    if (!requireLogin()) {
      clear(wrap);
      wrap.appendChild(emptyState('登录后可查看购物车。'));
      return;
    }

    apiGet('/cart').then(function (data) {
      clear(wrap);
      var items = normalizeList(data);
      if (!items.length) {
        wrap.appendChild(emptyState('购物车为空，去菜单页挑选菜品吧。'));
        wrap.appendChild(button('去选店铺', 'btn--primary', function () {
          navigate('#/stores');
        }));
        return;
      }
      var total = 0;
      items.forEach(function (item) {
        var line = (item.price || item.unit_price || 0) * (item.quantity || 0);
        total += line;
        wrap.appendChild(cartRow(item));
      });
      var summary = el('section', 'card summary-card');
      summary.appendChild(el('p', 'summary-card__total', '合计：¥' + formatMoney(total)));
      summary.appendChild(button('去下单', 'btn--primary', function () {
        openCheckoutDialog(items, total);
      }));
      wrap.appendChild(summary);
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '购物车加载失败', function () {
        render();
      }));
    });
  }

  function cartRow(item) {
    var card = el('article', 'card');
    card.appendChild(el('h2', 'card__title', item.dish_name || item.name || '菜品'));
    card.appendChild(el('p', 'card__desc', '规格：' + (item.spec || 'standard')));
    card.appendChild(el('p', 'price-text', '单价 ¥' + formatMoney(item.price || item.unit_price || 0) + ' × ' + item.quantity));
    card.appendChild(button('移除', 'btn--secondary', function () {
      apiRequest('DELETE', '/cart/items/' + item.id).then(function () {
        showToast('已从购物车移除', 'info');
        render();
      }).catch(function (error) {
        handleApiError(error);
      });
    }));
    return card;
  }

  /* ---------------------------- 下单 -------------------------------- */

  function openCheckoutDialog(items, total) {
    var storeId = items.length ? items[0].store_id : null;
    openDialog({
      title: '确认下单',
      message: '合计 ¥' + formatMoney(total) + '，请填写配送地址与联系方式。',
      inputLabel: '配送地址',
      inputErrorText: '配送地址不能为空',
      secondInputLabel: '联系方式',
      secondInputErrorText: '联系方式不能为空',
      confirmText: '提交订单',
      onConfirm: function (address, contact) {
        submitOrder(address, contact, storeId, total);
      }
    });
  }

  function submitOrder(address, contact, storeId, total) {
    if (!String(address || '').trim()) {
      var addrInput = $('#dialog-input');
      var addrErr = $('#dialog-input-error');
      if (addrErr) {
        addrErr.textContent = '配送地址不能为空';
        addrErr.hidden = false;
      }
      if (addrInput) {
        addrInput.classList.add('field__input--invalid');
        addrInput.setAttribute('aria-invalid', 'true');
        addrInput.focus();
      }
      return;
    }
    apiPost('/orders', {
      store_id: Number(storeId),
      address: address,
      contact: contact,
      idempotency_key: 'idem-' + Date.now() + '-' + Math.floor(Math.random() * 1000000)
    }).then(function (order) {
      showToast('下单成功，订单金额 ¥' + formatMoney(order.total_amount !== undefined ? order.total_amount : total), 'info');
      navigate('#/orders/' + (order.id || (order.order && order.order.id) || ''));
    }).catch(function (error) {
      handleApiError(error);
    });
  }

  /* ---------------------------- 订单列表 ---------------------------- */

  function renderOrders(main) {
    main.appendChild(el('h1', 'page__title', '我的订单'));
    var wrap = el('div', 'stack');
    wrap.id = 'order-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载订单…'));
    main.appendChild(wrap);

    if (!requireLogin()) {
      clear(wrap);
      wrap.appendChild(emptyState('登录后可查看订单。'));
      return;
    }

    apiGet('/orders').then(function (data) {
      clear(wrap);
      var orders = normalizeList(data);
      if (!orders.length) {
        wrap.appendChild(emptyState('还没有订单，快去下一单吧。'));
        wrap.appendChild(button('去点餐', 'btn--primary', function () {
          navigate('#/stores');
        }));
        return;
      }
      orders.forEach(function (order) {
        wrap.appendChild(orderRow(order));
      });
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '订单加载失败', function () {
        render();
      }));
    });
  }

  function orderStatusBadge(status) {
    var cls = 'badge--muted';
    if (status === 'completed') {
      cls = 'badge--ok';
    } else if (status === 'cancelled') {
      cls = 'badge--danger';
    } else if (status === 'pending_pay' || status === 'pending_accept') {
      cls = 'badge--warn';
    } else if (status === 'accepted' || status === 'delivering') {
      cls = 'badge--ok';
    }
    return el('span', 'badge ' + cls, orderStatusLabel(status));
  }

  function orderProgressTimeline(status) {
    var steps = [
      {key: 'pending_accept', label: '1. 待接单'},
      {key: 'accepted', label: '2. 已接单'},
      {key: 'delivering', label: '3. 配送中'},
      {key: 'completed', label: '4. 已完成'}
    ];
    var indexMap = {
      pending_pay: -1,
      pending_accept: 0,
      accepted: 1,
      delivering: 2,
      completed: 3,
      cancelled: -2
    };
    var current = indexMap.hasOwnProperty(status) ? indexMap[status] : -1;
    var nav = el('ol', 'progress-steps');
    nav.setAttribute('aria-label', '订单进度时间轴');
    steps.forEach(function (step, idx) {
      var li = el('li', 'progress-step');
      if (status === 'cancelled') {
        li.classList.add('is-cancelled');
      } else if (status === 'completed' || idx < current) {
        li.classList.add('is-done');
      } else if (idx === current) {
        li.classList.add('is-current');
        li.setAttribute('aria-current', 'step');
      }
      li.textContent = step.label;
      nav.appendChild(li);
    });
    return nav;
  }

  function orderRow(order) {
    var card = el('article', 'card');
    card.appendChild(el('h2', 'card__title', order.order_no || ('订单 #' + order.id)));
    card.appendChild(orderStatusBadge(order.status));
    card.appendChild(el('p', 'price-text', '金额 ¥' + formatMoney(order.total_amount)));
    card.appendChild(button('查看详情', 'btn--primary', function () {
      navigate('#/orders/' + order.id);
    }));
    return card;
  }

  /* ---------------------------- 订单详情 ---------------------------- */

  function renderOrderDetail(main, orderId) {
    var wrap = el('div', 'stack');
    wrap.id = 'order-detail';
    wrap.appendChild(el('p', 'loading-text', '正在加载订单详情…'));
    main.appendChild(wrap);

    if (!requireLogin()) {
      clear(wrap);
      wrap.appendChild(emptyState('登录后可查看订单详情。'));
      return;
    }

    apiGet('/orders/' + orderId).then(function (order) {
      clear(wrap);
      renderOrderDetailPage(wrap, order);
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '订单详情加载失败', function () {
        render();
      }));
    });
  }

  function renderOrderDetailPage(container, order) {
    container.appendChild(el('h1', 'page__title', order.order_no || ('订单 #' + order.id)));

    if (order.status === 'cancelled') {
      var banner = el('div', 'cancel-banner');
      banner.setAttribute('role', 'alert');
      banner.textContent = '已取消：' + (order.cancel_reason || '未提供原因');
      container.appendChild(banner);
    }

    container.appendChild(orderProgressTimeline(order.status));

    var info = el('section', 'card');
    info.appendChild(orderStatusBadge(order.status));
    info.appendChild(el('p', 'card__desc', '配送地址：' + (order.address || '')));
    info.appendChild(el('p', 'card__desc', '联系方式：' + (order.contact || '')));
    info.appendChild(el('p', 'price-text', '订单金额 ¥' + formatMoney(order.total_amount)));
    container.appendChild(info);

    var items = normalizeList(order.items || order.order_items);
    if (items.length) {
      var itemsBox = el('section', 'card');
      itemsBox.appendChild(sectionTitle('订单明细'));
      items.forEach(function (item) {
        itemsBox.appendChild(el('p', 'card__desc',
          (item.dish_name || item.name) + ' × ' + item.quantity +
          '（¥' + formatMoney(item.unit_price_snapshot !== undefined ? item.unit_price_snapshot : item.price) + '）'));
      });
      container.appendChild(itemsBox);
    }

    var actions = el('div', 'action-bar');
    if (order.status === 'pending_pay') {
      actions.appendChild(button('立即支付', 'btn--primary', function () {
        apiPost('/orders/' + order.id + '/pay', {result: 'success'}).then(function () {
          showToast('支付成功', 'info');
          render();
        }).catch(function (error) {
          handleApiError(error);
        });
      }));
      actions.appendChild(button('取消订单', 'btn--secondary', function () {
        openDialog({
          title: '确认取消订单',
          message: '确认取消该待支付订单吗？取消后不可恢复。',
          confirmText: '确认取消',
          onConfirm: function () {
            cancelOrder(order.id);
          }
        });
      }));
    }
    if (order.status === 'pending_accept') {
      actions.appendChild(button('取消订单', 'btn--secondary', function () {
        openDialog({
          title: '确认取消订单',
          message: '该订单已支付，取消后系统将执行退款模拟（已支付将标记退款模拟）。',
          confirmText: '确认取消',
          onConfirm: function () {
            cancelOrder(order.id);
          }
        });
      }));
    }
    if (order.status === 'delivering') {
      actions.appendChild(button('确认收货', 'btn--primary', function () {
        apiPost('/orders/' + order.id + '/confirm-receipt', {}).then(function () {
          showToast('已确认收货，订单完成', 'info');
          render();
        }).catch(function (error) {
          handleApiError(error);
        });
      }));
    }
    if (actions.childNodes.length) {
      container.appendChild(actions);
    }
  }

  function cancelOrder(orderId) {
    apiPost('/orders/' + orderId + '/cancel', {reason: '用户主动取消'}).then(function () {
      showToast('订单已取消', 'info');
      render();
    }).catch(function (error) {
      handleApiError(error);
    });
  }

  /* ---------------------------- 商家看板 ---------------------------- */

  function renderMerchantOrders(main) {
    main.appendChild(el('h1', 'page__title', '商家订单看板'));
    var wrap = el('div', 'stack');
    wrap.id = 'merchant-order-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载本店订单…'));
    main.appendChild(wrap);

    apiGet('/merchant/orders').then(function (data) {
      clear(wrap);
      var orders = normalizeList(data);
      if (!orders.length) {
        wrap.appendChild(emptyState('本店暂无订单。'));
        return;
      }
      var columns = [
        {status: 'pending_pay', title: '待支付'},
        {status: 'pending_accept', title: '待接单'},
        {status: 'accepted', title: '已接单'},
        {status: 'delivering', title: '配送中'},
        {status: 'completed', title: '已完成'},
        {status: 'cancelled', title: '已取消'}
      ];
      var grouped = {};
      var known = {};
      columns.forEach(function (col) {
        grouped[col.status] = [];
        known[col.status] = true;
      });
      var others = [];
      var revenueCents = 0;
      orders.forEach(function (order) {
        var status = order && order.status;
        if (status === 'completed') {
          revenueCents += Number(order.total_amount || 0);
        }
        if (known[status]) {
          grouped[status].push(order);
        } else {
          others.push(order);
        }
      });
      var kpiGrid = el('div', 'kpi-grid');
      [
        {label: '待接单', value: String(grouped.pending_accept.length), cls: 'kpi-card__value--accent'},
        {label: '制作 / 配送中', value: String(grouped.accepted.length + grouped.delivering.length), cls: ''},
        {label: '已完成', value: String(grouped.completed.length), cls: ''},
        {label: '完成总额', value: '¥' + formatMoney(revenueCents), cls: 'kpi-card__value--price'}
      ].forEach(function (item) {
        var box = el('div', 'kpi-card');
        box.appendChild(el('span', 'kpi-card__label', item.label));
        box.appendChild(el('span', ('kpi-card__value ' + item.cls).trim(), item.value));
        kpiGrid.appendChild(box);
      });
      wrap.appendChild(kpiGrid);
      var renderCols = columns.slice();
      if (others.length) {
        renderCols.push({status: 'other', title: '其他'});
        grouped.other = others;
      }
      var board = el('div', 'merchant-board');
      renderCols.forEach(function (col) {
        var columnEl = el('section', 'merchant-board__column');
        columnEl.setAttribute('data-status', col.status);
        columnEl.appendChild(el('h2', 'merchant-board__title', col.title + '（' + grouped[col.status].length + '）'));
        var listEl = el('div', 'stack merchant-board__list');
        if (!grouped[col.status].length) {
          listEl.appendChild(emptyState('暂无' + col.title + '订单'));
        } else {
          grouped[col.status].forEach(function (order) {
            listEl.appendChild(merchantOrderCard(order));
          });
        }
        columnEl.appendChild(listEl);
        board.appendChild(columnEl);
      });
      wrap.appendChild(board);
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '订单看板加载失败', function () {
        render();
      }));
    });
  }

  function merchantOrderCard(order) {
    var card = el('article', 'card');
    card.appendChild(el('h2', 'card__title', order.order_no || ('订单 #' + order.id)));
    card.appendChild(orderStatusBadge(order.status));
    card.appendChild(el('p', 'price-text', '金额 ¥' + formatMoney(order.total_amount)));

    var actions = el('div', 'action-bar');
    if (order.status === 'pending_accept') {
      actions.appendChild(button('接单', 'btn--primary', function () {
        apiPost('/merchant/orders/' + order.id + '/transition', {action: 'accept'}).then(function () {
          showToast('已接单', 'info');
          render();
        }).catch(function (error) {
          handleApiError(error, function () {
            render();
          });
        });
      }));
      actions.appendChild(button('拒单', 'btn--secondary', function () {
        openDialog({
          title: '拒单确认',
          message: '请填写拒单原因，已支付订单将自动执行退款模拟。',
          inputLabel: '拒单原因',
          confirmText: '提交拒单',
          inputErrorText: '拒单原因不能为空',
          onConfirm: function (reason) {
            apiPost('/merchant/orders/' + order.id + '/transition', {action: 'reject', reason: reason}).then(function () {
              showToast('已拒单', 'info');
              render();
            }).catch(function (error) {
              handleApiError(error, function () {
                render();
              });
            });
          }
        });
      }));
    }
    if (order.status === 'accepted') {
      actions.appendChild(button('开始配送', 'btn--primary', function () {
        apiPost('/merchant/orders/' + order.id + '/transition', {action: 'deliver'}).then(function () {
          showToast('已开始配送', 'info');
          render();
        }).catch(function (error) {
          handleApiError(error, function () {
            render();
          });
        });
      }));
    }
    if (order.status === 'delivering') {
      actions.appendChild(button('完成订单', 'btn--primary', function () {
        apiPost('/merchant/orders/' + order.id + '/transition', {action: 'complete'}).then(function () {
          showToast('订单已完成', 'info');
          render();
        }).catch(function (error) {
          handleApiError(error, function () {
            render();
          });
        });
      }));
    }
    if (actions.childNodes.length) {
      card.appendChild(actions);
    }
    return card;
  }

  /* ---------------------------- 商家菜品 ---------------------------- */

  function renderMerchantDishes(main) {
    main.appendChild(el('h1', 'page__title', '菜品管理'));
    var form = el('section', 'card form-card');
    form.appendChild(sectionTitle('新增菜品'));
    var nameInput = textInput('dish-name', '菜品名称');
    var priceInput = textInput('dish-price', '价格（分，整数）');
    form.appendChild(nameInput.field);
    form.appendChild(priceInput.field);
    form.appendChild(button('新增菜品', 'btn--primary', function () {
      var name = nameInput.input.value.trim();
      var priceText = priceInput.input.value;
      var price = Number(priceText);
      if (!name || !/^\d+$/.test(priceText) || !Number.isSafeInteger(price) || price < 0) {
        showToast('请填写菜品名称与合法价格（分）', 'error');
        return;
      }
      apiPost('/merchant/dishes', {name: name, price: price, on_sale: 1, spec: 'standard'}).then(function () {
        showToast('菜品已新增', 'info');
        render();
      }).catch(function (error) {
        handleApiError(error);
      });
    }));
    main.appendChild(form);

    var wrap = el('div', 'stack');
    wrap.id = 'merchant-dish-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载菜品…'));
    main.appendChild(wrap);

    apiGet('/merchant/dishes').then(function (data) {
      clear(wrap);
      var dishes = normalizeList(data);
      if (!dishes.length) {
        wrap.appendChild(emptyState('暂无菜品，请先新增。'));
        return;
      }
      dishes.forEach(function (dish) {
        wrap.appendChild(merchantDishCard(dish));
      });
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '菜品加载失败', function () {
        render();
      }));
    });
  }

  function textInput(id, label) {
    var field = el('div', 'field');
    var lab = el('label', 'field__label', label);
    lab.setAttribute('for', id);
    var input = el('input', 'field__input');
    input.id = id;
    input.type = 'text';
    field.appendChild(lab);
    field.appendChild(input);
    return {field: field, input: input};
  }

  function merchantDishCard(dish) {
    var card = el('article', 'card dish-card');
    var dishTag = dish.category_name || dish.category || '';
    card.appendChild(coverBanner((dish.name || '') + ' ' + dishTag, dish.on_sale ? '在售中' : '已下架', true));
    card.appendChild(el('h2', 'card__title', dish.name));
    card.appendChild(el('p', 'price-text', '¥' + formatMoney(dish.price)));
    card.appendChild(el('span', 'badge ' + (dish.on_sale ? 'badge--ok' : 'badge--muted'), dish.on_sale ? '在售中' : '已下架'));
    var editor = el('div', 'form');
    editor.hidden = true;
    var nameInput = textInput('edit-dish-name-' + dish.id, '菜品名称');
    var priceInput = textInput('edit-dish-price-' + dish.id, '价格（分，整数）');
    nameInput.input.value = dish.name || '';
    priceInput.input.value = String(dish.price);
    editor.appendChild(nameInput.field);
    editor.appendChild(priceInput.field);
    var saveButton = button('保存', 'btn--primary', function () {
      var name = nameInput.input.value.trim();
      var priceText = priceInput.input.value.trim();
      var price = Number(priceText);
      if (!name || !/^\d+$/.test(priceText) || !Number.isSafeInteger(price)) {
        showToast('请填写菜品名称与合法价格（分）', 'error');
        return;
      }
      saveButton.disabled = true;
      apiPatch('/merchant/dishes/' + dish.id, {name: name, price: price}).then(function () {
        showToast('菜品已更新', 'info');
        render();
      }).catch(function (error) {
        saveButton.disabled = false;
        handleApiError(error);
      });
    });
    editor.appendChild(saveButton);
    editor.appendChild(button('取消编辑', 'btn--secondary', function () {
      editor.hidden = true;
    }));
    card.appendChild(button('编辑', 'btn--secondary', function () {
      editor.hidden = false;
      nameInput.input.focus();
    }));
    card.appendChild(editor);
    card.appendChild(button('删除', 'btn--secondary', function () {
      openDialog({
        title: '删除菜品',
        message: '确认删除该菜品吗？',
        confirmText: '确认删除',
        onConfirm: function () {
          apiRequest('DELETE', '/merchant/dishes/' + dish.id).then(function () {
            showToast('菜品已删除', 'info');
            render();
          }).catch(function (error) {
            handleApiError(error);
          });
        }
      });
    }));
    card.appendChild(button(dish.on_sale ? '下架' : '上架', 'btn--secondary', function () {
      apiPatch('/merchant/dishes/' + dish.id, {on_sale: dish.on_sale ? 0 : 1}).then(function () {
        showToast('菜品状态已更新', 'info');
        render();
      }).catch(function (error) {
        handleApiError(error);
      });
    }));
    return card;
  }

  /* ---------------------------- 管理员 ------------------------------ */

  function renderAdminMerchants(main) {
    main.appendChild(el('h1', 'page__title', '商家审核与启停'));
    var wrap = el('div', 'stack');
    wrap.id = 'admin-merchant-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载商家…'));
    main.appendChild(wrap);

    apiGet('/admin/merchants').then(function (data) {
      clear(wrap);
      var merchants = normalizeList(data);
      if (!merchants.length) {
        wrap.appendChild(emptyState('暂无商家记录。'));
        return;
      }
      var pendingCount = merchants.filter(function (m) { return m.review_status === 'pending'; }).length;
      var enabledCount = merchants.filter(function (m) { return Boolean(m.enabled); }).length;
      var kpiGrid = el('div', 'kpi-grid');
      [
        {label: '商家总数', value: String(merchants.length), cls: ''},
        {label: '待审核', value: String(pendingCount), cls: 'kpi-card__value--accent'},
        {label: '已启用门店', value: String(enabledCount), cls: ''}
      ].forEach(function (item) {
        var box = el('div', 'kpi-card');
        box.appendChild(el('span', 'kpi-card__label', item.label));
        box.appendChild(el('span', ('kpi-card__value ' + item.cls).trim(), item.value));
        kpiGrid.appendChild(box);
      });
      wrap.appendChild(kpiGrid);
      merchants.forEach(function (merchant) {
        wrap.appendChild(adminMerchantCard(merchant));
      });
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '商家列表加载失败', function () {
        render();
      }));
    });
  }

  function adminMerchantCard(merchant) {
    var card = el('article', 'card');
    var storeName = merchant.store_name || ('商家 #' + merchant.id);
    card.appendChild(el('h2', 'card__title', storeName));
    var reviewStatus = merchant.review_status || 'pending';
    var reviewMap = {
      approved: {text: '审核：已通过', cls: 'badge--ok'},
      rejected: {text: '审核：已驳回', cls: 'badge--danger'},
      pending: {text: '审核：待审核', cls: 'badge--warn'}
    };
    var reviewInfo = reviewMap[reviewStatus] || {text: '审核：' + reviewStatus, cls: 'badge--muted'};
    var badges = el('div', 'badge-row');
    badges.appendChild(el('span', 'badge ' + reviewInfo.cls, reviewInfo.text));
    badges.appendChild(el('span', 'badge ' + (merchant.enabled ? 'badge--ok' : 'badge--muted'), merchant.enabled ? '状态：已启用' : '状态：已停用'));
    card.appendChild(badges);
    var actions = el('div', 'action-bar');
    if (reviewStatus === 'pending') {
      actions.appendChild(button('审核通过', 'btn--primary', function () {
        openDialog({
          title: '确认审核通过',
          message: '确认通过商家「' + storeName + '」的入驻审核吗？',
          confirmText: '确认通过',
          onConfirm: function () {
            apiPost('/admin/merchants/' + merchant.id + '/review', {action: 'approve'}).then(function () {
              showToast('审核通过', 'info');
              render();
            }).catch(function (error) {
              handleApiError(error);
            });
          }
        });
      }));
      actions.appendChild(button('驳回', 'btn--secondary', function () {
        openDialog({
          title: '驳回商家',
          message: '驳回须填写理由。',
          inputLabel: '驳回原因',
          confirmText: '提交驳回',
          inputErrorText: '驳回原因不能为空',
          onConfirm: function (reason) {
            apiPost('/admin/merchants/' + merchant.id + '/review', {action: 'reject', reject_reason: reason}).then(function () {
              showToast('已驳回', 'info');
              render();
            }).catch(function (error) {
              handleApiError(error);
            });
          }
        });
      }));
    }
    var toggleLabel = merchant.enabled ? '停用' : '启用';
    actions.appendChild(button(toggleLabel, 'btn--secondary', function () {
      openDialog({
        title: '确认' + toggleLabel + '商家',
        message: '确认' + toggleLabel + '商家「' + storeName + '」吗？',
        confirmText: '确认' + toggleLabel,
        onConfirm: function () {
          apiPost('/admin/merchants/' + merchant.id + '/toggle', {}).then(function () {
            showToast('启停状态已更新', 'info');
            render();
          }).catch(function (error) {
            handleApiError(error);
          });
        }
      });
    }));
    card.appendChild(actions);
    return card;
  }

  function renderAdminCategories(main) {
    main.appendChild(el('h1', 'page__title', '分类维护'));
    var form = el('section', 'card form-card');
    form.appendChild(sectionTitle('新增分类'));
    var nameInput = textInput('category-name', '分类名称');
    form.appendChild(nameInput.field);
    form.appendChild(button('新增分类', 'btn--primary', function () {
      var name = nameInput.input.value.trim();
      if (!name) {
        showToast('分类名称不能为空', 'error');
        return;
      }
      apiPost('/admin/categories', {name: name, sort: 0}).then(function () {
        showToast('分类已新增', 'info');
        render();
      }).catch(function (error) {
        handleApiError(error);
      });
    }));
    main.appendChild(form);

    var wrap = el('div', 'stack');
    wrap.id = 'admin-category-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载分类…'));
    main.appendChild(wrap);

    apiGet('/admin/categories').then(function (data) {
      clear(wrap);
      var categories = normalizeList(data);
      if (!categories.length) {
        wrap.appendChild(emptyState('暂无分类。'));
        return;
      }
      categories.forEach(function (category) {
        wrap.appendChild(adminCategoryCard(category));
      });
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '分类加载失败', function () {
        render();
      }));
    });
  }

  function adminCategoryCard(category) {
    var card = el('article', 'card');
    card.appendChild(el('h2', 'card__title', category.name));
    card.appendChild(el('p', 'card__desc', '排序：' + (category.sort || 0)));
    var enabled = Boolean(category.enabled);
    card.appendChild(el('p', 'card__desc', enabled ? '已启用' : '已停用（软停用）'));
    var actions = el('div', 'action-bar');
    actions.appendChild(button('编辑', 'btn--secondary', function () {
      openDialog({
        title: '编辑分类',
        message: '修改分类名称。',
        inputLabel: '分类名称',
        confirmText: '保存',
        inputErrorText: '分类名称不能为空',
        onConfirm: function (name) {
          apiPatch('/admin/categories/' + category.id, {name: name}).then(function () {
            showToast('分类已更新', 'info');
            render();
          }).catch(function (error) {
            handleApiError(error);
          });
        }
      });
    }));
    actions.appendChild(button(enabled ? '软停用' : '启用', 'btn--secondary', function () {
      apiPatch('/admin/categories/' + category.id, {
        enabled: enabled ? 0 : 1
      }).then(function () {
        showToast('分类状态已更新', 'info');
        render();
      }).catch(function (error) {
        handleApiError(error);
      });
    }));
    card.appendChild(actions);
    return card;
  }

  function renderAdminAudit(main) {
    main.appendChild(el('h1', 'page__title', '审计日志'));
    var wrap = el('div', 'stack');
    wrap.id = 'admin-audit-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载审计日志…'));
    main.appendChild(wrap);

    apiGet('/admin/audit-logs').then(function (data) {
      clear(wrap);
      var logs = normalizeList(data);
      if (!logs.length) {
        wrap.appendChild(emptyState('暂无审计记录。'));
        return;
      }
      var tableWrap = el('div', 'audit-table-wrap');
      var table = el('table', 'table audit-table');
      var thead = el('thead');
      var headRow = el('tr');
      ['时间', '操作者', '动作', '对象', '结果'].forEach(function (col) {
        headRow.appendChild(el('th', '', col));
      });
      thead.appendChild(headRow);
      table.appendChild(thead);

      var tbody = el('tbody');
      logs.forEach(function (log) {
        var tr = el('tr');
        tr.appendChild(el('td', 'audit-time', log.created_at || '—'));
        tr.appendChild(el('td', '', '#' + log.actor_user_id + (log.actor_role ? '（' + log.actor_role + '）' : '')));
        tr.appendChild(el('td', '', log.action || '审计事件'));
        tr.appendChild(el('td', '', (log.target_type || '') + ' #' + (log.target_id || '')));
        var resultTd = el('td');
        var resText = String(log.result || '—');
        var ok = /ok|success|allow|pass|approved/i.test(resText);
        resultTd.appendChild(el('span', 'badge ' + (ok ? 'badge--ok' : 'badge--warn'), resText));
        tr.appendChild(resultTd);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      tableWrap.appendChild(table);
      wrap.appendChild(tableWrap);
    }).catch(function (error) {
      clear(wrap);
      wrap.appendChild(errorState((error && error.message) || '审计日志加载失败', function () {
        render();
      }));
    });
  }

  /* ---------------------------- 主渲染 ------------------------------ */

  function render() {
    state.route = parseHash();
    renderNav();
    renderAccount();
    var main = $('#main-content');
    clear(main);
    var route = state.route;
    if (route.name === 'stores') {
      renderStores(main);
    } else if (route.name === 'store') {
      renderStore(main, route.params.storeId);
    } else if (route.name === 'cart') {
      renderCart(main);
    } else if (route.name === 'orders') {
      renderOrders(main);
    } else if (route.name === 'order') {
      renderOrderDetail(main, route.params.orderId);
    } else if (route.name === 'merchant-orders') {
      renderMerchantOrders(main);
    } else if (route.name === 'merchant-dishes') {
      renderMerchantDishes(main);
    } else if (route.name === 'admin-merchants') {
      renderAdminMerchants(main);
    } else if (route.name === 'admin-categories') {
      renderAdminCategories(main);
    } else if (route.name === 'admin-audit') {
      renderAdminAudit(main);
    } else {
      renderStores(main);
    }
  }

  function init() {
    readStorage();
    global.addEventListener('hashchange', render);
    render();
  }

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }
  }

  var api = {
    formatMoney: formatMoney,
    escapeHtml: escapeHtml,
    clampQuantity: clampQuantity,
    orderStatusLabel: orderStatusLabel,
    renderOrderDetailPage: renderOrderDetailPage,
    QTY_LIMIT_MESSAGE: QTY_LIMIT_MESSAGE,
    MAX_QUANTITY: MAX_QUANTITY
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
    module.exports.formatMoney = formatMoney;
    module.exports.escapeHtml = escapeHtml;
    module.exports.clampQuantity = clampQuantity;
    module.exports.orderStatusLabel = orderStatusLabel;
  }
  global.SkyTakeout = api;
})(typeof window !== 'undefined' ? window : globalThis);
