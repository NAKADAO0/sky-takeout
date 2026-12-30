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

  var ICON_PATHS = {
    lunchbox: ['M3 11h18', 'M5 11a7 7 0 0 1 14 0', 'M12 4V2', 'M4 15h16a1 1 0 0 1 1 1v1a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3v-1a1 1 0 0 1 1-1Z'],
    store: ['M4 9l1.5-4h13L20 9', 'M5 9v10h14V9', 'M4 9h16', 'M9 19v-5h6v5'],
    orders: ['M7 3h10v18l-2-1.5L13 21l-2-1.5L9 21l-2-1.5V3Z', 'M9 8h6', 'M9 12h6'],
    cart: ['M3 4h2l2.5 10h10L20 7H6', 'M9 19h.01', 'M17 19h.01'],
    truck: ['M3 7h11v9H3Z', 'M14 10h4l3 3v3h-7Z', 'M7 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z', 'M18 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z'],
    dish: ['M4 12h16a8 8 0 0 1-16 0Z', 'M8 8c0-2 2-3 2-5', 'M14 8c0-2 2-3 2-5'],
    admin: ['M12 3l7 3v5c0 4-3 8-7 10-4-2-7-6-7-10V6Z', 'M9 12l2 2 4-4'],
    category: ['M4 6h16', 'M4 12h16', 'M4 18h10'],
    audit: ['M6 3h9l3 3v15H6Z', 'M9 10h6', 'M9 14h6', 'M9 18h3'],
    search: ['M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Z', 'M20 20l-4-4'],
    flame: ['M12 3c3 4 5 6 5 10a5 5 0 0 1-10 0c0-3 2-4 3-7', 'M12 13c1.5 2 2 2.5 2 4a2 2 0 0 1-4 0c0-1.5 1-2.5 2-4Z'],
    fish: ['M3 12c3-4 8-5 12-2 2-2 4-2 6-2-1 2-1 4 0 6-2 0-4 0-6-2-4 3-9 2-12-2Z', 'M9 11h.01'],
    bowl: ['M4 12h16a8 8 0 0 1-16 0Z', 'M7 21h10', 'M8 7c0-2 3-2 3-4', 'M13 7c0-2 3-2 3-4'],
    leaf: ['M5 19c0-8 5-13 14-14-1 9-6 14-14 14Z', 'M5 19l7-7'],
    bread: ['M5 12a7 7 0 0 1 14 0v6H5Z', 'M9 8v10', 'M13 8v10'],
    cake: ['M5 11h14v8H5Z', 'M5 15h14', 'M9 11V8', 'M13 11V7', 'M17 11V8'],
    cup: ['M7 8h10l-1.5 12h-7Z', 'M6 8h12', 'M12 8l2-5'],
    clock: ['M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16Z', 'M12 8v4l3 2'],
    check: ['M5 12l4 4 10-10'],
    flag: ['M6 21V4', 'M6 5h11l-2 4 2 4H6'],
    plus: ['M12 5v14', 'M5 12h14'],
    close: ['M6 6l12 12', 'M18 6L6 18'],
    edit: ['M4 20h4l10-10-4-4L4 16Z', 'M13 7l4 4'],
    refresh: ['M20 11a8 8 0 1 0-2 6', 'M20 5v6h-6'],
    logout: ['M10 4H5v16h5', 'M14 8l4 4-4 4', 'M8 12h10'],
    login: ['M10 4h9v16h-9', 'M4 12h11', 'M11 8l4 4-4 4'],
    user: ['M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z', 'M5 20c1-4 4-5 7-5s6 1 7 5'],
    empty: ['M4 7h16v12H4Z', 'M4 7l3-3h10l3 3', 'M9 12h6'],
    spark: ['M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2Z']
  };

  function icon(name, size) {
    var ns = 'http://www.w3.org/2000/svg';
    var px = size || 18;
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('xmlns', ns);
    svg.setAttribute('width', String(px));
    svg.setAttribute('height', String(px));
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    svg.setAttribute('class', 'icon');
    (ICON_PATHS[name] || ICON_PATHS.spark).forEach(function (d) {
      var path = document.createElementNS(ns, 'path');
      path.setAttribute('d', d);
      svg.appendChild(path);
    });
    return svg;
  }

  var BUTTON_ICONS = {
    '搜索': 'search',
    '进店点餐': 'store',
    '+ 加入购物车': 'cart',
    '移除': 'close',
    '去选店铺': 'store',
    '去下单': 'check',
    '去点餐': 'dish',
    '提交订单': 'check',
    '立即支付': 'check',
    '取消订单': 'close',
    '确认收货': 'check',
    '刷新重试': 'refresh',
    '登录': 'login',
    '注册': 'user',
    '退出登录': 'logout',
    '接单': 'check',
    '拒单': 'close',
    '开始配送': 'truck',
    '完成订单': 'flag',
    '新增菜品': 'plus',
    '新增分类': 'plus',
    '+ 添加店铺': 'plus',
    '确认添加': 'plus',
    '编辑': 'edit',
    '保存': 'check',
    '删除': 'close',
    '审核通过': 'check',
    '驳回': 'close',
    '停用': 'close',
    '启用': 'check',
    '软停用': 'close'
  };

  var viewId = 0;
  var sessionId = 0;
  var pollTimer = null;
  var cartPainter = null;
  var cartRevision = 0;
  var cartBusy = false;
  var actionBusy = false;
  var storeNames = Object.create(null);
  var deliveryText = '预计 30–45 分钟送达 · 本地免配送费 · 无起送限制';

  function readStorage() {
    state.user = null;
    try {
      state.token = global.localStorage.getItem(TOKEN_KEY) || null;
    } catch (err) {
      state.token = null;
    }
  }

  function resetSession(token, user) {
    sessionId += 1;
    state.token = token;
    state.user = user;
    state.storeSearch = '';
    state.storeFilter = 'all';
    state.sortSales = false;
    state.activeCategory = 'all';
    state.cartStoreId = null;
    cartPainter = null;
    cartSync = null;
    cartBusy = false;
    cartRevision += 1;
    clear($('#toast-region'));
    clear($('#print-receipt'));
    closeDialog(true);
  }

  function writeSession(token, user) {
    var oldToken = state.token;
    resetSession(token, user);
    try {
      if (token) {
        global.localStorage.setItem(USER_KEY, JSON.stringify(user || {}));
        global.localStorage.setItem(TOKEN_KEY, token);
      } else if (global.localStorage.getItem(TOKEN_KEY) === oldToken) {
        global.localStorage.removeItem(TOKEN_KEY);
        global.localStorage.removeItem(USER_KEY);
      }
    } catch (err) {
      /* 本机存储不可用时保留当前内存会话。 */
    }
  }

  function isCustomer() {
    return Boolean(state.token && state.user && state.user.role === 'customer');
  }

  function localKey(name) {
    if (!isCustomer() || !state.user.id) {
      throw new Error('请使用顾客账号登录');
    }
    return 'sky_takeout_v13:' + state.user.id + ':' + encodeURIComponent(state.user.username) + ':' + name;
  }

  function localData(name, fallback, required) {
    if (!isCustomer()) { return fallback; }
    try {
      var raw = global.localStorage.getItem(localKey(name));
      return raw === null ? fallback : JSON.parse(raw);
    } catch (err) {
      if (required) { throw new Error('无法读取本机数据，请检查存储设置后重试'); }
      return fallback;
    }
  }

  function saveLocal(name, value) {
    var key = localKey(name);
    try {
      var raw = JSON.stringify(value);
      global.localStorage.setItem(key, raw);
      if (global.localStorage.getItem(key) !== raw) { throw new Error('写入失败'); }
    } catch (err) {
      throw new Error('本机存储不可用，请允许保存数据后重试');
    }
  }

  function obsoleteError() {
    var error = new Error('当前会话已切换');
    error.obsolete = true;
    return error;
  }

  async function apiRequest(method, path, body) {
    var owner = sessionId;
    var token = state.token;
    var headers = {'Content-Type': 'application/json'};
    if (token) { headers.Authorization = 'Bearer ' + token; }
    var options = {method: method, headers: headers, cache: 'no-store'};
    if (body !== undefined && body !== null) { options.body = JSON.stringify(body); }
    var res = await fetch(API_PREFIX + path, options);
    var text = await res.text();
    if (owner !== sessionId) { throw obsoleteError(); }
    var data = null;
    if (text) {
      try { data = JSON.parse(text); } catch (err) { data = {detail: text}; }
    }
    if (!res.ok) {
      var error = new Error(extractError(data) || '请求失败');
      error.status = res.status;
      error.payload = data;
      if (token && (res.status === 401 || (res.status === 403 && (path === '/auth/me' || /账号或所属商家已停用/.test(error.message))))) {
        writeSession(null, null);
        render();
        showToast(res.status === 401 ? '登录状态已失效，请重新登录' : error.message, 'error', {label: '去登录', onAction: openLoginDialog});
        error.obsolete = true;
      }
      throw error;
    }
    return data;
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
    if (kind === 'error') {
      $all('.toast--error', host).forEach(function (previous) { previous.remove(); });
      if (!action) {
        var dismiss = button('关闭', 'btn--secondary toast__action', function () { toast.remove(); }, 'close');
        toast.appendChild(dismiss);
      }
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
    clear(overlay);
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
      if (config.submit) {
        if (confirmBtn.disabled) { return; }
        confirmBtn.disabled = true;
        cancelBtn.disabled = true;
        dialog.setAttribute('aria-busy', 'true');
        submitError.hidden = true;
        Promise.resolve().then(function () {
          return config.submit(value, secondValue);
        }).then(function (done) {
          if (!dialog.isConnected) { return; }
          dialog.removeAttribute('aria-busy');
          closeDialog();
          if (typeof done === 'function') { done(); }
        }).catch(function (error) {
          if (!dialog.isConnected || overlay.firstElementChild !== dialog) { return; }
          dialog.removeAttribute('aria-busy');
          confirmBtn.disabled = false;
          cancelBtn.disabled = false;
          if (error && error.obsolete) { closeDialog(); return; }
          submitError.textContent = (error && error.message) || '操作失败，请重试';
          submitError.hidden = false;
          submitError.focus();
        });
        return;
      }
      closeDialog();
      if (config.onConfirm) { config.onConfirm(value, secondValue); }
    });
    if (input) { input.name = config.inputName || 'value'; }
    if (secondInput) { secondInput.name = config.secondInputName || 'secondValue'; }
    if (config.setup) { config.setup(dialog, input, secondInput); }
    var submitError = el('p', 'field__error');
    submitError.hidden = true;
    submitError.tabIndex = -1;
    submitError.setAttribute('role', 'alert');
    dialog.appendChild(submitError);
    actions.appendChild(confirmBtn);
    dialog.appendChild(actions);
    overlay.appendChild(dialog);
    overlay.onkeydown = function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeDialog();
        return;
      }
      if (event.key === 'Enter' && event.target.tagName === 'INPUT' && event.target.type !== 'checkbox' && !event.isComposing) {
        event.preventDefault();
        confirmBtn.click();
        return;
      }
      if (event.key === 'Tab') {
        var focusables = $all('button, input, [href], select, textarea', dialog).filter(function (node) {
          return !node.disabled && !node.hidden && node.getClientRects().length;
        });
        if (!focusables.length) { event.preventDefault(); return; }
        var first = focusables[0];
        var last = focusables[focusables.length - 1];
        if (event.shiftKey && (document.activeElement === first || focusables.indexOf(document.activeElement) < 0)) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && (document.activeElement === last || focusables.indexOf(document.activeElement) < 0)) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    overlay.onclick = function (event) {
      if (event.target === overlay) { closeDialog(); }
    };
    (input || confirmBtn).focus();
  }

  function closeDialog(silent) {
    if (!silent && $('#modal-root [aria-busy=true]')) { return; }
    var overlay = $('#modal-root');
    if (!overlay) {
      return;
    }
    overlay.hidden = true;
    clear(overlay);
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

  function button(label, className, onClick, iconName) {
    var btn = el('button', 'btn ' + (className || 'btn--secondary'));
    btn.type = 'button';
    var resolvedIcon = iconName || BUTTON_ICONS[label];
    if (resolvedIcon) {
      btn.appendChild(icon(resolvedIcon, 16));
    }
    btn.appendChild(el('span', 'btn__label', label));
    btn.addEventListener('click', onClick);
    return btn;
  }

  function sectionTitle(text) {
    return el('h2', 'section__title', text);
  }

  function emptyState(text) {
    var box = el('div', 'empty-state');
    var ic = icon('empty', 32);
    ic.setAttribute('class', 'icon empty-state__icon');
    box.appendChild(ic);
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

  function appendNodes(parent) {
    for (var i = 1; i < arguments.length; i += 1) {
      if (arguments[i]) { parent.appendChild(arguments[i]); }
    }
    return parent;
  }

  function selectField(id, label, entries, initial) {
    var field = el('div', 'field');
    var lab = el('label', 'field__label', label);
    lab.htmlFor = id;
    var input = el('select', 'field__input');
    input.id = id;
    input.name = id;
    entries.forEach(function (entry) {
      var option = el('option', '', entry[1]);
      option.value = String(entry[0]);
      input.appendChild(option);
    });
    if (initial !== undefined) { input.value = String(initial); }
    appendNodes(field, lab, input);
    return {field: field, input: input};
  }

  function renderNav() {
    var nav = $('#role-nav');
    var primary = $('#main-nav');
    clear(nav);
    clear(primary);
    var role = state.user && state.user.role;
    var area = role === 'merchant' ? '后厨工作台' : role === 'admin' ? '平台数据后台' : '本地配送';
    var home = el('a', 'nav__link workspace-home');
    home.href = role === 'merchant' ? '#/merchant/orders' : role === 'admin' ? '#/admin/merchants' : '#/stores';
    appendNodes(home, icon(role === 'admin' ? 'admin' : role === 'merchant' ? 'dish' : 'truck', 18), el('span', '', area));
    primary.appendChild(home);
    var links = [['店铺', '#/stores', 'store', ['stores', 'store']]];
    if (isCustomer()) {
      links.push(['我的订单', '#/orders', 'orders', ['orders', 'order']], ['购物车', '#/cart', 'cart', ['cart']]);
    } else if (role === 'merchant') {
      links.push(['商家订单看板', '#/merchant/orders', 'truck', ['merchant-orders']], ['菜品管理', '#/merchant/dishes', 'dish', ['merchant-dishes']]);
    } else if (role === 'admin') {
      links.push(['商家审核', '#/admin/merchants', 'admin', ['admin-merchants']], ['分类维护', '#/admin/categories', 'category', ['admin-categories']], ['审计日志', '#/admin/audit-logs', 'audit', ['admin-audit']]);
    }
    links.forEach(function (item) {
      var a = el('a', 'nav__link');
      a.href = item[1];
      appendNodes(a, icon(item[2], 16), el('span', '', item[0]));
      if (item[3].indexOf(state.route.name) >= 0) {
        a.classList.add('is-active');
        a.setAttribute('aria-current', 'page');
      }
      nav.appendChild(a);
    });
  }

  function renderAccount() {
    var box = $('#auth-area');
    clear(box);
    if (state.user) {
      var names = {customer: '顾客', merchant: '商家', admin: '管理员'};
      var chip = el('span', 'user-chip');
      appendNodes(chip, icon('user', 16), el('span', '', names[state.user.role] || '账号'), el('span', 'account-bar__name', state.user.username));
      appendNodes(box, chip, button('退出登录', 'btn--secondary', function () {
        writeSession(null, null);
        if (global.location.hash !== '#/stores') { global.location.hash = '#/stores'; }
        render();
        showToast('已退出登录', 'info');
      }));
    } else if (state.token) {
      box.appendChild(el('span', 'loading-text', '正在验证账号…'));
    } else {
      appendNodes(box, button('登录', 'btn--secondary', openLoginDialog), button('注册', 'btn--primary', openRegisterDialog));
    }
  }

  function requireLogin() {
    if (isCustomer()) { return true; }
    if (state.user) {
      showToast('请使用顾客账号进行点餐操作', 'error', {label: '知道了'});
    } else {
      showToast('请先登录后再继续操作', 'error', {label: '去登录', onAction: openLoginDialog});
    }
    return false;
  }

  function handleApiError(error, onRetry) {
    if (error && error.obsolete) { return; }
    var message = (error && error.message) || '请求失败，请稍后重试';
    if (error && error.status === 401) {
      showToast('登录状态已失效，请重新登录', 'error', {label: '去登录', onAction: openLoginDialog});
      return;
    }
    if (error && error.status === 409) { message += '（并发冲突，卡片保持原位）'; }
    showToast(message, 'error', {label: '刷新', onAction: onRetry || render});
  }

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
        var loginPage = viewId;
        req.then(function (data) {
          if (loginPage !== viewId) { return; }
          writeSession(data.access_token, data.user || {});
          showToast(mode === 'register' ? '注册成功，已自动登录' : '登录成功', 'info');
          var route = parseHash().name;
          var role = state.user.role;
          var mismatched = (route.indexOf('merchant-') === 0 && role !== 'merchant') || (route.indexOf('admin-') === 0 && role !== 'admin') || (['cart', 'orders', 'order'].indexOf(route) >= 0 && role !== 'customer');
          if (mismatched) {
            navigate(role === 'merchant' ? '#/merchant/orders' : role === 'admin' ? '#/admin/merchants' : '#/stores');
          } else { render(); }
        }).catch(function (error) {
          if (loginPage !== viewId || error.obsolete) { return; }
          showToast((error && error.message) || '登录失败', 'error', {label: '重新登录', onAction: openLoginDialog});
        });
      }
    });
  }

  /* ---------------------------- 店铺列表 ---------------------------- */

  function renderStores(main) {
    var hero = el('section', 'hero discovery-hero');
    var welcome = el('div', 'discovery-intro');
    appendNodes(welcome, el('h1', 'hero__title', '选择店铺'), el('p', 'hero__desc', deliveryText));
    if (!state.user || isCustomer()) {
      var saved = addresses();
      var address = button('送达地址 · ' + (saved.length ? saved[0].address : '选择地址'), 'btn--secondary address-button', function () {
        if (requireLogin()) { openAddressBook(); }
      }, 'flag');
      welcome.appendChild(address);
    }
    var search = el('div', 'search-bar');
    var input = el('input', 'field__input search-bar__input');
    input.type = 'search';
    input.id = 'store-search';
    input.placeholder = '按店铺名称或描述即时筛选';
    input.value = state.storeSearch;
    input.setAttribute('aria-label', '按店铺名称或描述搜索');
    var label = el('label', 'search-label', '搜菜品 / 店铺');
    label.htmlFor = input.id;
    appendNodes(search, icon('search', 20), label, input, button('搜索', 'btn--primary', applyStoreFilter));
    appendNodes(hero, welcome, search);
    var pills = el('div', 'category-bar');
    pills.id = 'store-category-pills';
    pills.setAttribute('aria-label', '店铺分类快捷筛选');
    var filters = [
      ['all', '全部门店', 'store'],
      ['hot-spicy', '川湘热辣', 'flame', [FOOD_TERMS.spicy, FOOD_TERMS.hunan]],
      ['canton', '粤式鲜味', 'fish', [FOOD_TERMS.canton]],
      ['jp-noodle', '日料面食', 'bowl', [FOOD_TERMS.japanese, FOOD_TERMS.noodle]],
      ['light-bakery', '轻食烘焙', 'leaf', [FOOD_TERMS.light, FOOD_TERMS.bakery]],
      ['drink-dessert', '饮品甜品', 'cup', [FOOD_TERMS.drink, FOOD_TERMS.dessert, /烘焙/]],
      ['open', '营业中', 'clock']
    ];
    var list = el('div', 'store-list');
    list.id = 'store-list';
    var result = el('span', 'result-count');
    result.setAttribute('aria-live', 'polite');
    var allStores = [];
    var loaded = false;
    filters.forEach(function (entry) {
      var pill = el('button', 'category-bar__tab');
      pill.type = 'button';
      pill.dataset.filter = entry[0];
      appendNodes(pill, icon(entry[2], 15), el('span', '', entry[1]));
      pill.addEventListener('click', function () {
        state.storeFilter = entry[0];
        applyStoreFilter();
      });
      pills.appendChild(pill);
    });
    var sort = button('销量优先', 'btn--secondary sales-sort', function () {
      state.sortSales = !state.sortSales;
      applyStoreFilter();
    }, 'flame');
    var tools = appendNodes(el('div', 'row-between store-tools'), result, sort);
    function applyStoreFilter() {
      state.storeSearch = input.value;
      var keyword = input.value.trim().toLowerCase();
      var key = state.storeFilter || 'all';
      var active = filters.find(function (entry) { return entry[0] === key; }) || filters[0];
      $all('button', pills).forEach(function (pill) {
        var selected = pill.dataset.filter === key;
        pill.classList.toggle('is-active', selected);
        pill.classList.toggle('category-bar__tab--active', selected);
        pill.setAttribute('aria-pressed', String(selected));
      });
      sort.setAttribute('aria-pressed', String(Boolean(state.sortSales)));
      if (!loaded) { return; }
      var matches = allStores.filter(function (store) {
        var description = (store.store_name || '') + ' ' + (store.description || '');
        var haystack = description + ' ' + (Array.isArray(store.dish_names) ? store.dish_names.join(' ') : '');
        var category = key === 'open' ? store.business_status === 'open' : !active[3] || active[3].some(function (pattern) {
          return pattern.test(description);
        });
        return category && (!keyword || haystack.toLowerCase().indexOf(keyword) >= 0);
      });
      if (state.sortSales) {
        matches.sort(function (a, b) { return Number(b.sales_count || 0) - Number(a.sales_count || 0) || a.id - b.id; });
      }
      clear(list);
      result.textContent = '附近门店 · ' + matches.length + ' 家';
      if (!matches.length) { list.appendChild(emptyState('暂无匹配店铺，换个关键词或分类试试。')); }
      matches.forEach(function (store) { list.appendChild(storeCard(store, keyword)); });
    }
    input.addEventListener('input', applyStoreFilter);
    input.addEventListener('keydown', function (event) { if (event.key === 'Enter') { applyStoreFilter(); } });
    appendNodes(main, hero, pills, tools, list);
    list.appendChild(el('p', 'loading-text', '正在加载店铺…'));
    applyStoreFilter();
    apiGet('/stores').then(function (data) {
      if (!list.isConnected) { return; }
      allStores = normalizeList(data);
      allStores.forEach(function (store) { storeNames[store.id] = store.store_name; });
      loaded = true;
      applyStoreFilter();
    }).catch(function (error) {
      if (!list.isConnected || error.obsolete) { return; }
      clear(list);
      list.appendChild(errorState(error.message || '店铺加载失败', render));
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

  var FOOD_TERMS = {
    hunan: /湘菜|湘味|湘辣|湘式|湖南菜|湘西菜|剁椒|小炒肉|小炒黄牛肉|口味虾|臭豆腐|擂椒/,
    spicy: /川菜|川味|川式|川香|川湘|四川菜|巴蜀|麻辣|香辣|辣子鸡|宫保|麻婆|毛血旺|水煮鱼|水煮牛肉|火锅|串串|夫妻肺片/,
    canton: /粤菜|粤式|粤味|粤鲜|广式|港式|潮汕|海鲜|清蒸|烧腊|点心|白切|虾饺|烧鹅|叉烧|豉汁|老火汤|靓汤|干炒牛河/,
    japanese: /日料|日式|日本料理|定食|寿司|刺身|鳗鱼|天妇罗|照烧|味噌|豚骨|丼饭|章鱼小丸子/,
    noodle: /面食|面馆|面条|(?:手工|手擀|拉|拌|牛肉|刀削|炸酱|担担|热干|油泼|乌冬|荞麦|重庆小|汤|烩|炒|凉|意)面(?!包|粉|团|糊)|米粉|河粉|螺蛳粉|酸辣粉|米线|馄饨|水饺|饺子/,
    light: /轻食|沙拉|健康餐|低卡|低脂餐|藜麦|鸡胸|牛油果|三明治|谷物碗/,
    bakery: /烘焙|面包|吐司|可颂|贝果|曲奇|蛋挞|法棍|欧包/,
    dessert: /甜品|甜点|蛋糕|布丁|提拉米苏|慕斯|双皮奶|杨枝甘露|糖水|芝麻糊|冰粉|冰酪|大福|糍粑|巴斯克|奶油千层/,
    drink: /饮品|饮料|茶饮|奶茶|果茶|柠茶|绿茶|红茶|乌龙|茶铺|茶馆|咖啡|拿铁|豆浆|酸梅汤|果汁|橙汁|西瓜汁|葡萄汁|柠檬水|鲜榨|汽水|牛奶|鲜橙/
  };

  function detectFoodTheme(text) {
    var s = String(text || '');
    if (FOOD_TERMS.hunan.test(s)) {
      return { kind: 'hunan', pill: '湘辣鲜香' };
    }
    if (FOOD_TERMS.spicy.test(s)) {
      return { kind: 'spicy', pill: '川香招牌' };
    }
    if (FOOD_TERMS.bakery.test(s)) {
      return { kind: 'bakery', pill: '现烤烘焙' };
    }
    if (FOOD_TERMS.japanese.test(s) || /樱花定食|丼/.test(s)) {
      return { kind: 'japanese', pill: '和风日料' };
    }
    if (FOOD_TERMS.noodle.test(s)) {
      return { kind: 'noodle', pill: '手作面食' };
    }
    if (FOOD_TERMS.light.test(s) || /全麦|青禾/.test(s)) {
      return { kind: 'light', pill: '轻食健康' };
    }
    if (FOOD_TERMS.dessert.test(s)) {
      return { kind: 'dessert', pill: '甜蜜甜品' };
    }
    if (/豉汁|粤菜|粤式|粤鲜|白切|虾饺|清蒸|烧鹅/.test(s)) {
      return { kind: 'canton', pill: '粤式鲜味' };
    }
    if (FOOD_TERMS.drink.test(s) || /柠檬|酸梅|茶$/.test(s)) {
      return { kind: 'drink', pill: '冰爽饮品' };
    }
    if (FOOD_TERMS.canton.test(s) || /排骨|汤$|粥$/.test(s)) {
      return { kind: 'canton', pill: '粤式鲜味' };
    }
    if (/麦香/.test(s)) { return { kind: 'bakery', pill: '现烤烘焙' }; }
    if (/樱花/.test(s)) { return { kind: 'japanese', pill: '和风日料' }; }
    if (/热销|招牌|推荐|爆款|热卖/.test(s)) {
      return { kind: 'hot', pill: '热销爆款' };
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
      add('circle', { cx: 32, cy: 35, r: 23, fill: '#fff7ed', opacity: '0.92' });
      add('path', { d: 'M12 33h40a20 20 0 0 1-40 0Z', fill: '#dc2626' });
      add('path', { d: 'M15 33c2-7 8-11 17-11s15 4 17 11Z', fill: '#fb923c' });
      add('path', { d: 'M12 36c8 5 32 5 40 0', stroke: '#b91c1c', 'stroke-width': '2', fill: 'none' });
      add('path', { d: 'M24 17c0-4 2-6 2-9M32 15c0-4 2-6 2-9M40 17c0-4 2-6 2-9', stroke: '#ffffff', 'stroke-width': '2.4', 'stroke-linecap': 'round', fill: 'none' });
      add('path', { d: 'M22 30c3-3 6-3 9 0-3 3-6 3-9 0ZM36 29c2-2 4-2 6 0-2 2-4 2-6 0Z', fill: '#fef08a' });
      add('circle', { cx: 29, cy: 28, r: 2, fill: '#991b1b' });
      add('circle', { cx: 38, cy: 31, r: 1.8, fill: '#991b1b' });
      add('path', { d: 'M20 53h24', stroke: '#fdba74', 'stroke-width': '3', 'stroke-linecap': 'round' });
    } else if (kind === 'hunan') {
      add('circle', { cx: 32, cy: 35, r: 23, fill: '#fef2f2', opacity: '0.92' });
      add('path', { d: 'M13 34h38a19 19 0 0 1-38 0Z', fill: '#b91c1c' });
      add('ellipse', { cx: 32, cy: 34, rx: 18, ry: 5, fill: '#f97316' });
      add('path', { d: 'M23 28c2-5 6-8 9-8s7 3 9 8', fill: '#fbbf24' });
      add('path', { d: 'M20 29l5 6-2 4M30 26l2 7-3 4M40 28l-4 6 1 4M46 30l-6 5', stroke: '#15803d', 'stroke-width': '3', 'stroke-linecap': 'round', fill: 'none' });
      add('path', { d: 'M22 17c0-4 2-5 2-8M32 15c0-4 2-5 2-8M42 17c0-4 2-5 2-8', stroke: '#ffffff', 'stroke-width': '2.4', 'stroke-linecap': 'round', fill: 'none' });
      add('circle', { cx: 27, cy: 31, r: 2.2, fill: '#fde047' });
      add('circle', { cx: 37, cy: 30, r: 2, fill: '#fde047' });
    } else if (kind === 'canton') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#ecfdf5', opacity: '0.92' });
      add('path', { d: 'M16 36h32a16 16 0 0 1-32 0Z', fill: '#0f766e' });
      add('path', { d: 'M16 36h32', stroke: '#115e59', 'stroke-width': '2' });
      add('path', { d: 'M19 29h26l-2 6H21Z', fill: '#fde68a' });
      add('circle', { cx: 24, cy: 25, r: 5, fill: '#ffffff' });
      add('circle', { cx: 32, cy: 22, r: 5, fill: '#fef3c7' });
      add('circle', { cx: 40, cy: 25, r: 5, fill: '#ffffff' });
      add('path', { d: 'M24 22l2 3M32 19l2 3M40 22l2 3', stroke: '#0f766e', 'stroke-width': '1.6', 'stroke-linecap': 'round' });
      add('path', { d: 'M23 14c0-3 2-4 2-6M33 12c0-3 2-4 2-6M43 14c0-3 2-4 2-6', stroke: '#ffffff', 'stroke-width': '2', 'stroke-linecap': 'round', fill: 'none', opacity: '0.85' });
    } else if (kind === 'japanese') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#fef2f2', opacity: '0.92' });
      add('rect', { x: 12, y: 39, width: 40, height: 8, rx: 3, fill: '#92400e' });
      add('rect', { x: 16, y: 41, width: 32, height: 2, fill: '#b45309' });
      add('path', { d: 'M17 39c0-7 5-11 11-11s11 4 11 11Z', fill: '#ffffff' });
      add('path', { d: 'M19 34c3-4 14-4 17 0', stroke: '#fb7185', 'stroke-width': '4', 'stroke-linecap': 'round', fill: 'none' });
      add('rect', { x: 39, y: 30, width: 13, height: 9, rx: 2, fill: '#1c1917' });
      add('circle', { cx: 45.5, cy: 34.5, r: 2.4, fill: '#f97316' });
      add('circle', { cx: 45.5, cy: 34.5, r: 1, fill: '#fef3c7' });
      add('path', { d: 'M13 27l6-3M19 24l-6 3', stroke: '#78350f', 'stroke-width': '2', 'stroke-linecap': 'round' });
      add('path', { d: 'M51 22l3-2M54 20l-3 2', stroke: '#16a34a', 'stroke-width': '3', 'stroke-linecap': 'round' });
    } else if (kind === 'noodle') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#fffbeb', opacity: '0.92' });
      add('path', { d: 'M12 32h40a20 20 0 0 1-40 0Z', fill: '#ea580c' });
      add('path', { d: 'M15 32c2-8 8-12 17-12s15 4 17 12Z', fill: '#fde68a' });
      add('path', { d: 'M18 30c5-5 10 4 15-1s10 4 15-1', stroke: '#f59e0b', 'stroke-width': '2.4', 'stroke-linecap': 'round', fill: 'none' });
      add('circle', { cx: 26, cy: 26, r: 5, fill: '#ffffff' });
      add('circle', { cx: 26, cy: 26, r: 2.2, fill: '#facc15' });
      add('path', { d: 'M38 20l10-9M42 22l10-9', stroke: '#78350f', 'stroke-width': '2', 'stroke-linecap': 'round' });
      add('path', { d: 'M22 14c0-3 2-4 2-6M33 12c0-3 2-4 2-6', stroke: '#ffffff', 'stroke-width': '2', 'stroke-linecap': 'round', fill: 'none', opacity: '0.9' });
      add('path', { d: 'M20 52h26', stroke: '#fdba74', 'stroke-width': '3', 'stroke-linecap': 'round' });
    } else if (kind === 'light') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#f0fdf4', opacity: '0.92' });
      add('path', { d: 'M13 31h38a19 19 0 0 1-38 0Z', fill: '#ffffff' });
      add('path', { d: 'M13 31a19 19 0 0 0 38 0Z', fill: '#dcfce7' });
      add('path', { d: 'M18 29c2-7 8-11 14-11s12 4 14 11Z', fill: '#86efac' });
      add('circle', { cx: 23, cy: 27, r: 4, fill: '#16a34a' });
      add('circle', { cx: 33, cy: 24, r: 4.5, fill: '#4ade80' });
      add('circle', { cx: 42, cy: 27, r: 3.6, fill: '#22c55e' });
      add('circle', { cx: 38, cy: 30, r: 3, fill: '#ef4444' });
      add('circle', { cx: 28, cy: 31, r: 2.4, fill: '#f59e0b' });
      add('path', { d: 'M19 36c8 4 18 4 26 0', stroke: '#15803d', 'stroke-width': '2', 'stroke-linecap': 'round', fill: 'none' });
      add('path', { d: 'M50 15c-5 2-7 6-7 11 5 0 9-3 9-8', fill: '#bbf7d0' });
    } else if (kind === 'bakery') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#fefce8', opacity: '0.92' });
      add('path', { d: 'M12 40h40v7H12Z', fill: '#d97706' });
      add('path', { d: 'M15 40c0-8 5-15 12-18 2 4 1 7-1 10 4-3 8-4 12-2 3 2 5 5 5 10Z', fill: '#f59e0b' });
      add('path', { d: 'M20 38c1-5 4-9 8-11M27 38c2-4 5-7 9-8M35 38c1-3 3-5 5-6', stroke: '#fde68a', 'stroke-width': '2', 'stroke-linecap': 'round', fill: 'none' });
      add('path', { d: 'M18 20l2-4M26 17l2-4M34 18l2-4', stroke: '#fcd34d', 'stroke-width': '2', 'stroke-linecap': 'round' });
      add('circle', { cx: 22, cy: 31, r: 1.6, fill: '#fef3c7' });
      add('circle', { cx: 31, cy: 28, r: 1.6, fill: '#fef3c7' });
      add('circle', { cx: 39, cy: 31, r: 1.6, fill: '#fef3c7' });
    } else if (kind === 'dessert') {
      add('circle', { cx: 32, cy: 35, r: 23, fill: '#fdf2f8', opacity: '0.92' });
      add('path', { d: 'M14 43h36v5H14Z', fill: '#be185d' });
      add('path', { d: 'M18 43V28l14-9 14 9v15Z', fill: '#fbcfe8' });
      add('path', { d: 'M18 31h28', stroke: '#f9a8d4', 'stroke-width': '3' });
      add('path', { d: 'M32 19c0-4 3-6 3-9', stroke: '#dc2626', 'stroke-width': '2.4', 'stroke-linecap': 'round', fill: 'none' });
      add('circle', { cx: 35.5, cy: 10, r: 3, fill: '#ef4444' });
      add('path', { d: 'M20 34h24M20 38h24', stroke: '#ffffff', 'stroke-width': '2', opacity: '0.85' });
      add('circle', { cx: 24, cy: 25, r: 1.8, fill: '#ffffff' });
      add('circle', { cx: 32, cy: 23, r: 1.8, fill: '#ffffff' });
      add('circle', { cx: 40, cy: 25, r: 1.8, fill: '#ffffff' });
    } else if (kind === 'drink') {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#fffbeb', opacity: '0.92' });
      add('path', { d: 'M21 22h22l-3 28H24Z', fill: '#f59e0b' });
      add('path', { d: 'M24 30h16l-2 18H26Z', fill: '#fbbf24', opacity: '0.75' });
      add('rect', { x: 19, y: 17, width: 26, height: 6, rx: 3, fill: '#ffffff' });
      add('path', { d: 'M34 17l5-10', stroke: '#c2410c', 'stroke-width': '3', 'stroke-linecap': 'round' });
      add('path', { d: 'M28 46c3 2 6 2 9 0', stroke: '#fef3c7', 'stroke-width': '2.4', 'stroke-linecap': 'round', fill: 'none' });
      add('circle', { cx: 28, cy: 35, r: 2.4, fill: '#fef3c7' });
      add('circle', { cx: 35, cy: 40, r: 2.6, fill: '#fef3c7' });
      add('circle', { cx: 31, cy: 44, r: 2, fill: '#fef3c7' });
      add('circle', { cx: 43, cy: 26, r: 5, fill: '#fde047' });
      add('path', { d: 'M43 21v10M38 26h10', stroke: '#facc15', 'stroke-width': '1.6' });
    } else if (kind === 'hot') {
      add('circle', { cx: 32, cy: 35, r: 23, fill: '#fff7ed', opacity: '0.92' });
      add('path', { d: 'M14 33h36a18 18 0 0 1-36 0Z', fill: '#ea580c' });
      add('path', { d: 'M18 33c1-7 6-11 14-11s13 4 14 11Z', fill: '#fdba74' });
      add('path', { d: 'M32 12c4 5 7 8 7 12a7 7 0 0 1-14 0c0-4 3-6 7-12Z', fill: '#dc2626' });
      add('path', { d: 'M32 19c2 3 4 4 4 7a4 4 0 0 1-8 0c0-3 2-4 4-7Z', fill: '#fde047' });
      add('path', { d: 'M20 22l2-3M44 22l-2-3', stroke: '#ffffff', 'stroke-width': '2.2', 'stroke-linecap': 'round' });
      add('circle', { cx: 25, cy: 29, r: 2, fill: '#ffffff' });
      add('circle', { cx: 39, cy: 29, r: 2, fill: '#ffffff' });
    } else {
      add('circle', { cx: 32, cy: 34, r: 23, fill: '#fff7ed', opacity: '0.92' });
      add('rect', { x: 13, y: 22, width: 38, height: 27, rx: 7, fill: '#ea580c' });
      add('rect', { x: 17, y: 26, width: 14, height: 19, rx: 4, fill: '#ffffff' });
      add('rect', { x: 34, y: 26, width: 13, height: 8, rx: 3, fill: '#fed7aa' });
      add('rect', { x: 34, y: 37, width: 13, height: 8, rx: 3, fill: '#fde68a' });
      add('path', { d: 'M24 15c0-3 2-4 2-7M32 13c0-3 2-4 2-7', stroke: '#ffffff', 'stroke-width': '2', 'stroke-linecap': 'round', fill: 'none' });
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

  function storeCover(store) {
    var name = store.store_name || '';
    var theme = detectFoodTheme(name);
    return coverBanner(theme.kind === 'warm' ? name + ' ' + (store.description || '') : name, store.business_status === 'open' ? '营业中' : '休息中', false);
  }

  function storeCard(store, keyword) {
    var card = el('article', 'card store-card');
    var open = store.business_status === 'open';
    var cover = storeCover(store);
    var name = el('h2', 'card__title', store.store_name || '未命名店铺');
    var meta = el('div', 'row store-meta');
    if (Number.isSafeInteger(store.sales_count) && store.sales_count >= 0) {
      meta.appendChild(el('span', 'sales-count', '销量 ' + store.sales_count + ' 单'));
    }
    appendNodes(meta, icon('clock', 15), el('span', '', open ? '预计 30–45 分钟' : '已打烊'));
    var match = (store.dish_names || []).filter(function (dish) { return keyword && String(dish).toLowerCase().indexOf(keyword) >= 0; });
    var desc = el('p', 'card__desc', match.length ? '在售 · ' + match.join('、') : store.description || '暂无店铺描述');
    var action = button('进店点餐', 'btn--primary', function () { navigate('#/stores/' + store.id); });
    var foot = appendNodes(el('div', 'row-between store-foot'), el('span', 'delivery-note', '免配送费 · 无起送限制'), action);
    appendNodes(card, cover, name, desc, meta, foot);
    return card;
  }

  function measureTopbar() {
    var bar = $('#topbar');
    if (bar) {
      document.documentElement.style.setProperty('--topbar-height', Math.ceil(bar.getBoundingClientRect().height) + 'px');
    }
  }

  function renderStore(main, storeId) {
    measureTopbar();
    var id = Number(storeId);
    var head = el('section', 'hero hero--compact store-head');
    head.appendChild(el('h1', 'hero__title', '店铺菜单'));
    var layout = el('div', 'menu-layout');
    var categoryBar = el('nav', 'category-bar');
    categoryBar.id = 'category-bar';
    categoryBar.setAttribute('aria-label', '菜品分类');
    var menuWrap = el('div', 'menu-list');
    menuWrap.id = 'menu-list';
    menuWrap.appendChild(el('p', 'loading-text', '正在加载菜单…'));
    appendNodes(layout, categoryBar, menuWrap);
    appendNodes(main, head, layout);
    if (state.menuStore !== id) { state.activeCategory = 'all'; }
    state.menuStore = id;
    Promise.all([apiGet('/stores/' + id), apiGet('/stores/' + id + '/menu')]).then(function (values) {
      if (!menuWrap.isConnected) { return; }
      var store = values[0];
      var open = store.business_status === 'open';
      storeNames[id] = store.store_name;
      clear(head);
      var copy = el('div', 'store-head__copy');
      appendNodes(copy, el('h1', 'hero__title', store.store_name || '店铺菜单'), el('p', 'hero__desc', store.description || ''), el('p', 'store-delivery', open ? '营业中，可正常下单。' + deliveryText : '已打烊：暂不可加购或下单。'));
      appendNodes(head, storeCover(store), copy);
      renderCategoryBar(categoryBar, normalizeList(values[1]), menuWrap, id, open);
    }).catch(function (error) {
      if (!menuWrap.isConnected || error.obsolete) { return; }
      clear(menuWrap);
      menuWrap.appendChild(errorState(error.message || '菜单加载失败', render));
    });
    if (isCustomer()) {
      main.classList.add('has-bag');
      var dock = el('aside', 'bag-dock');
      dock.id = 'cart-bar';
      dock.setAttribute('aria-label', '购物袋');
      main.appendChild(dock);
      bindCart(dock, function (rows) { renderBagDock(dock, rows, id); });
    }
  }

  function renderCategoryBar(bar, dishes, menuWrap, storeId, open) {
    var groups = new Map();
    groups.set('all', {label: '全部', dishes: dishes});
    dishes.forEach(function (dish) {
      var key = 'category-' + (dish.category_id || dish.category_name || 'other');
      if (!groups.has(key)) { groups.set(key, {label: dish.category_name || dish.category || '全部菜品', dishes: []}); }
      groups.get(key).dishes.push(dish);
    });
    if (!groups.has(state.activeCategory)) { state.activeCategory = 'all'; }
    function showCategory(key) {
      state.activeCategory = key;
      $all('button', bar).forEach(function (tab) {
        var selected = tab.dataset.category === key;
        tab.setAttribute('aria-pressed', String(selected));
        tab.classList.toggle('category-bar__tab--active', selected);
      });
      clear(menuWrap);
      var variants = new Map();
      groups.get(key).dishes.forEach(function (dish) {
        var name = JSON.stringify([dish.category_id, dish.name]);
        if (!variants.has(name)) { variants.set(name, []); }
        variants.get(name).push(dish);
      });
      if (!variants.size) { menuWrap.appendChild(emptyState('该分类暂无在售菜品。')); }
      variants.forEach(function (choices) { menuWrap.appendChild(dishCard(choices.find(isDishOnSale) || choices[0], storeId, choices, open)); });
    }
    clear(bar);
    groups.forEach(function (group, key) {
      var tab = el('button', 'category-bar__tab');
      tab.type = 'button';
      tab.dataset.category = key;
      appendNodes(tab, icon(key === 'all' ? 'category' : 'dish', 16), el('span', '', group.label));
      tab.addEventListener('click', function () { showCategory(key); });
      bar.appendChild(tab);
    });
    showCategory(state.activeCategory);
  }

  function specLabel(spec) {
    return String(spec || 'standard').replace(/^standard(?= · |$)/, '标准份');
  }

  function isDishOnSale(dish) {
    return Boolean(dish && (dish.on_sale === undefined || Number(dish.on_sale) === 1));
  }

  function dishFlavors(dish) {
    var category = dish.category_name || dish.category || '';
    return /饮品|甜品|茶饮/.test(category) ? ['少糖', '无糖', '少冰', '去冰'] : ['少辣', '免辣', '少盐', '不要葱'];
  }

  function dishCard(dish, storeId, variants, open) {
    var card = el('article', 'card dish-card');
    var tag = dish.category_name || dish.category || '';
    var chosen = dish;
    var desc = el('p', 'card__desc', dish.description || '暂无描述');
    var price = el('p', 'price-text', '¥' + formatMoney(dish.price));
    var spec = el('span', 'spec-tag', '规格：' + specLabel(dish.spec));
    var themeText = tag && tag !== '热销' ? tag : dish.name + ' ' + tag;
    appendNodes(card, coverBanner(themeText, tag || undefined, true), el('h2', 'card__title', dish.name || '未命名菜品'), spec, desc, price);
    if (!isDishOnSale(dish) || !open) {
      card.appendChild(el('p', 'badge badge--muted', open ? '已下架（不可加购）' : '已打烊（不可加购）'));
      return card;
    }
    var adding = false;
    var unavailable = el('p', 'badge badge--muted');
    unavailable.setAttribute('role', 'status');
    unavailable.hidden = true;
    var options = el('div', 'dish-options');
    var variant;
    if (variants.length > 1) {
      variant = selectField('dish-spec-' + dish.id, '选择规格', variants.map(function (item) {
        return [item.id, specLabel(item.spec) + ' · ¥' + formatMoney(item.price) + (isDishOnSale(item) ? '' : '（已下架）')];
      }), dish.id);
      variants.forEach(function (item, index) {
        variant.input.options[index].disabled = !isDishOnSale(item);
      });
      variant.input.addEventListener('change', syncVariant);
      options.appendChild(variant.field);
    }
    var flavors = dishFlavors(dish);
    var taste = selectField('dish-taste-' + dish.id, '口味偏好', [['', '保持原味']].concat(flavors.map(function (item) { return [item, item]; })), '');
    appendNodes(options, taste.field);
    card.appendChild(options);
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

    function syncVariant() {
      chosen = variant ? variants.find(function (item) { return String(item.id) === variant.input.value; }) : dish;
      var available = isDishOnSale(chosen);
      if (chosen) {
        price.textContent = '¥' + formatMoney(chosen.price);
        spec.textContent = '规格：' + specLabel(chosen.spec);
        desc.textContent = chosen.description || '暂无描述';
      }
      unavailable.hidden = available;
      unavailable.textContent = available ? '' : '已下架（不可加购）';
      var ready = available && !adding && (!state.user || isCustomer());
      addButton.toggleAttribute('data-cart-add', ready);
      addButton.disabled = !ready || Boolean(cartSync);
    }
    var addButton = button('+ 加入购物车', 'btn--primary', function () {
      syncVariant();
      if (addButton.disabled || !requireLogin()) { return; }
      var selectedSpec = chosen.spec || 'standard';
      if (taste.input.value) { selectedSpec += ' · ' + taste.input.value; }
      if (Array.from(selectedSpec).length > 64) {
        showToast('规格与口味合计不能超过 64 个字符', 'error', {label: '知道了'});
        return;
      }
      var row = {store_id: Number(storeId), dish_id: chosen.id, dish_name: chosen.name, spec: selectedSpec, price: chosen.price, quantity: clampQuantity(input.value)};
      adding = true;
      syncVariant();
      prepareCart([row], 'add').finally(function () {
        adding = false;
        if (card.isConnected) { syncVariant(); }
      });
    });
    if (state.user && !isCustomer()) { addButton.title = '请使用顾客账号点餐'; }
    appendNodes(card, unavailable, addButton);
    syncVariant();
    return card;
  }

  function cartTotal(rows) {
    return rows.reduce(function (sum, row) { return sum + row.price * row.quantity; }, 0);
  }

  function cartCount(rows) {
    return rows.reduce(function (sum, row) { return sum + row.quantity; }, 0);
  }

  function cartStore(rows) {
    if (!rows.length) { return null; }
    var id = rows[0].store_id;
    var keys = new Set();
    if (!Number.isSafeInteger(id) || id <= 0) { throw new Error('购物车店铺信息无效'); }
    rows.forEach(function (row) {
      if (row.store_id !== id) { throw new Error('购物车包含多个店铺，无法结算'); }
      if (!Number.isSafeInteger(row.dish_id) || row.dish_id <= 0 || !Number.isSafeInteger(row.quantity) || row.quantity < 1 || row.quantity > MAX_QUANTITY || !Number.isSafeInteger(row.price) || row.price < 0 || typeof row.spec !== 'string' || !row.spec.trim() || Array.from(row.spec).length > 64) {
        throw new Error('购物车条目无效，请重新选择菜品');
      }
      var key = JSON.stringify([row.dish_id, row.spec]);
      if (keys.has(key)) { throw new Error('发现重复菜品，请重新选择'); }
      keys.add(key);
    });
    if (!Number.isSafeInteger(cartTotal(rows))) { throw new Error('购物车金额超出有效范围'); }
    return id;
  }

  function cartStamp(rows, includeId) {
    return JSON.stringify(rows.map(function (row) {
      return JSON.stringify([includeId ? row.id : null, row.store_id, row.dish_id, row.spec, row.quantity, row.price, row.dish_name]);
    }).sort());
  }

  function sameLine(a, b) {
    return a.store_id === b.store_id && a.dish_id === b.dish_id && a.spec === b.spec;
  }

  async function readCart() {
    var data = await apiGet('/cart');
    if (!Array.isArray(data) && !(data && Array.isArray(data.items))) { throw new Error('购物车响应无效'); }
    var rows = normalizeList(data).map(function (row) {
      return {id: row.id, store_id: row.store_id, dish_id: row.dish_id, dish_name: row.dish_name || row.name, spec: row.spec || 'standard', quantity: row.quantity, price: row.price !== undefined ? row.price : row.unit_price};
    });
    return checkedCartRows(rows);
  }

  function checkedCartRows(rows) {
    if (!Array.isArray(rows)) { throw new Error('购物车响应无效'); }
    cartStore(rows);
    var ids = new Set();
    rows.forEach(function (row) {
      if (!Number.isSafeInteger(row.id) || row.id <= 0 || ids.has(row.id) || typeof row.dish_name !== 'string' || !row.dish_name.trim()) {
        throw new Error('购物车条目标识或名称无效，请刷新后核对');
      }
      ids.add(row.id);
    });
    return rows;
  }

  var cartSync = null;

  function paintCart(rows) {
    cartRevision += 1;
    state.cartStoreId = cartStore(rows);
    if (cartPainter && isCustomer()) { cartPainter(rows); }
    $all('#menu-list [data-cart-add]').forEach(function (btn) {
      btn.disabled = Boolean(cartSync);
    });
  }

  function bindCart(host, paint) {
    var owner = sessionId;
    function current(revision) {
      return owner === sessionId && host.isConnected && revision === cartRevision;
    }
    function reload(trigger) {
      if (owner !== sessionId || !host.isConnected || (trigger && trigger.disabled)) { return; }
      var revision = ++cartRevision;
      if (trigger) {
        trigger.disabled = true;
      } else {
        clear(host);
        host.appendChild(el('p', 'loading-text', '正在加载购物车…'));
      }
      readCart().then(function (rows) {
        if (!current(revision)) { return; }
        var reviewing = Boolean(cartSync);
        cartSync = null;
        paintCart(rows);
        if (reviewing) { showToast('购物车已同步，请核对数量和金额', 'info'); }
      }).catch(function (error) {
        if (!current(revision) || error.obsolete) { return; }
        if (trigger) {
          trigger.disabled = false;
          showToast('购物车仍未同步，请重新同步后核对', 'warning');
          return;
        }
        clear(host);
        host.appendChild(errorState(error.message || '购物车加载失败', function () { reload(); }));
      });
    }
    cartPainter = function (rows) {
      if (!cartSync) { paint(rows); return; }
      var retry = button('重新同步', 'btn--secondary', function () { reload(retry); }, 'refresh');
      var notice = appendNodes(el('div', 'row'), el('span', '', cartSync.message), retry);
      notice.setAttribute('role', 'alert');
      if (host.id === 'cart-bar') {
        host.replaceChildren(notice);
      } else {
        paint(rows);
        $all('button', host).forEach(function (btn) { btn.disabled = true; });
        host.prepend(notice);
      }
    };
    if (cartSync) { paintCart(cartSync.rows); }
    else { reload(); }
  }

  async function withCart(work, reviewOnly) {
    if (!isCustomer()) { throw new Error('请使用顾客账号登录'); }
    if (cartSync) {
      showToast('请先重新同步并核对购物车', 'warning', {label: '核对购物车', onAction: function () { navigate('#/cart'); }});
      return;
    }
    if (cartBusy) { throw new Error('购物车正在更新，请稍候'); }
    var owner = sessionId;
    var page = viewId;
    var run = function () {
      checkCartSession(owner, page);
      if (!reviewOnly && pendingCartReview()) {
        showToast('上次购物车更新尚未核对，请先确认当前购物车', 'error', {label: '核对购物车', onAction: function () { navigate('#/cart'); }});
        return;
      }
      return work();
    };
    cartBusy = true;
    try {
      if (global.navigator && global.navigator.locks) {
        return await global.navigator.locks.request(localKey('cart-lock'), run);
      }
      return await run();
    } finally {
      if (owner === sessionId) { cartBusy = false; }
    }
  }

  async function updateCartLine(before, line, replace) {
    var owner = sessionId;
    var page = viewId;
    var response;
    function requireSync(rows, message) {
      checkCartSession(owner);
      cartSync = {rows: rows, message: message};
      paintCart(rows);
      if (!cartPainter) {
        showToast(message, 'warning', {label: '核对购物车', onAction: function () { navigate('#/cart'); }});
      }
      return false;
    }
    try {
      if (line.quantity === 0) {
        await apiRequest('DELETE', '/cart/items/' + line.id);
      } else {
        response = await postCartLine(line, replace ? 'replace' : 'add');
      }
    } catch (error) {
      checkCartSession(owner);
      if (error.obsolete || (error.status >= 400 && error.status < 500 && error.status !== 408)) { throw error; }
      return requireSync(before, '操作结果尚未确认，请重新同步并核对购物车，避免重复操作。');
    }
    checkCartSession(owner);
    var index = before.findIndex(function (item) { return sameLine(item, line); });
    var previous = before[index];
    var quantity = line.quantity + (!replace && previous ? previous.quantity : 0);
    if (line.quantity && response && Number.isSafeInteger(response.quantity) && response.quantity > 0 && response.quantity <= MAX_QUANTITY) {
      quantity = response.quantity;
    }
    var message = !line.quantity ? '已从购物车移除' : replace ? '购物车数量已更新为 ' + quantity + ' 份' : '已加入购物车：' + line.dish_name;
    if (page === viewId) { showToast(message, 'info'); }
    var current;
    try {
      current = await readCart();
    } catch (error) {
      checkCartSession(owner);
      if (error.obsolete) { throw error; }
      /* 写入已确认，保留新数量供核对，重新同步只发送 GET。 */
      var snapshot = before.slice();
      if (!line.quantity) {
        snapshot = cartWithout(before, line);
      } else {
        var updated = Object.assign({}, previous || line, {quantity: quantity});
        if (response && Number.isSafeInteger(response.id) && response.id > 0) { updated.id = response.id; }
        snapshot[index < 0 ? snapshot.length : index] = updated;
      }
      return requireSync(snapshot, message + '。购物车暂未同步，请重新同步后核对。');
    }
    checkCartSession(owner);
    paintCart(current);
    return true;
  }

  async function expectCart(expected) {
    var current = await readCart();
    if (cartStamp(current, true) !== cartStamp(expected, true)) {
      paintCart(current);
      throw new Error('购物车或价格已变更，请核对后重试');
    }
    return current;
  }

  async function verifySelection(rows, retained) {
    var existing = new Set((retained || []).map(function (row) { return cartStamp([row]); }));
    var id = cartStore(rows);
    if (!id) { throw new Error('购物车为空'); }
    var values = await Promise.all([apiGet('/stores/' + id), apiGet('/stores/' + id + '/menu')]);
    if (values[0].business_status !== 'open') { throw new Error('店铺已打烊，暂时无法下单'); }
    storeNames[id] = values[0].store_name;
    var menu = normalizeList(values[1]);
    rows.forEach(function (row) {
      var dish = menu.find(function (item) { return item.id === row.dish_id && isDishOnSale(item); });
      var name = row.dish_name || '菜品';
      if (!dish) { throw new Error(name + ' 已下架或分类已停用，请重新选择'); }
      if (dish.price !== row.price) { throw new Error(name + ' 已调价至 ¥' + formatMoney(dish.price) + '，请重新选购'); }
      var base = dish.spec || 'standard';
      /* standard 菜品可从快照恢复旧单项规格，其他基础规格仅兼容未变的实车原行。 */
      var legacy = row.spec.indexOf(' · ') < 0 &&
        (base === 'standard' || existing.has(cartStamp([row])));
      var validSpec = row.spec === base || legacy || dishFlavors(dish).some(function (flavor) {
        return row.spec === base + ' · ' + flavor;
      });
      if (dish.name !== row.dish_name || !validSpec) {
        throw new Error(name + ' 的名称或规格已变更，请重新选择');
      }
    });
  }

  function postCartLine(row, mode) {
    var payload = {store_id: row.store_id, dish_id: row.dish_id, spec: row.spec, quantity: row.quantity};
    if (mode === 'insert') { payload.if_absent = true; }
    else if (mode === 'replace') { payload.replace = true; }
    return apiPost('/cart/items', payload);
  }

  function drafts(required) {
    var saved = localData('drafts', {}, required);
    if (saved && typeof saved === 'object' && !Array.isArray(saved)) { return saved; }
    if (required) { throw new Error('本机草稿数据无效，未修改购物车'); }
    return {};
  }

  function isReviewDraft(key) {
    return key.indexOf('review:') === 0;
  }

  function draftForStore(id) {
    var all = drafts();
    var key = Object.keys(all).find(function (name) {
      if (isReviewDraft(name)) { return false; }
      var rows = all[name];
      return Array.isArray(rows) && rows.length && rows[0] && rows[0].store_id === id;
    });
    return key === undefined ? null : {key: key, rows: all[key]};
  }

  function matchesDraft(all, entry) {
    return entry && Array.isArray(all[entry.key]) && cartStamp(all[entry.key], true) === cartStamp(entry.rows, true);
  }

  function forgetDrafts(entries) {
    var all = drafts(true);
    var changed = false;
    entries.forEach(function (entry) {
      if (matchesDraft(all, entry)) {
        delete all[entry.key];
        changed = true;
      }
    });
    if (changed) { saveLocal('drafts', all); }
  }

  /* 切店成功或用户确认保留当前购物车后，将原车保存为普通草稿。用户核对后保留的目标副本仅供手动恢复。 */
  function stageCartDrafts(all, before, reviewedTarget) {
    var changed = false;
    function copy(rows, manual) {
      var id = cartStore(rows);
      if (!id) { return; }
      var stamp = cartStamp(rows);
      if (Object.keys(all).some(function (key) {
        return isReviewDraft(key) === manual && Array.isArray(all[key]) && cartStamp(all[key]) === stamp;
      })) { return; }
      var base = (manual ? 'review:' : '') + id;
      var key = base;
      var suffix = 1;
      while (Object.prototype.hasOwnProperty.call(all, key)) {
        suffix += 1;
        key = base + ':' + suffix;
      }
      all[key] = rows;
      changed = true;
    }
    copy(before, false);
    if (reviewedTarget) { copy(reviewedTarget, true); }
    if (changed) { saveLocal('drafts', all); }
  }

  function storeLabel(id) {
    return storeNames[id] || '店铺 #' + id;
  }

  function checkCartSession(owner, page) {
    if (owner !== sessionId || !isCustomer() || (page !== undefined && page !== viewId)) { throw obsoleteError(); }
  }

  function cartWithout(rows, line) {
    return rows.filter(function (row) { return row.id !== line.id; });
  }

  var CART_RECOVERY_KEY = 'cart-recovery';

  function pendingCartReview() {
    var record = localData(CART_RECOVERY_KEY, null);
    return record && record.userId === state.user.id ? record : null;
  }

  function cartReviewError(message) {
    var error = new Error(message);
    error.reviewCart = true;
    return error;
  }

  function checkCartRecord(record) {
    var key = localKey(CART_RECOVERY_KEY);
    if ((record && record.userId !== state.user.id) || global.localStorage.getItem(key) !== (record ? JSON.stringify(record) : null)) {
      throw cartReviewError('购物车核对记录已变更，请刷新后重新核对');
    }
    return key;
  }

  function clearCartRecord(record) {
    var key = checkCartRecord(record);
    global.localStorage.removeItem(key);
    if (global.localStorage.getItem(key) !== null) { throw cartReviewError('本机核对记录暂未清除，请刷新后核对'); }
  }

  function describeCart(host, title, rows, name) {
    var id = cartStore(rows);
    host.appendChild(el('h3', '', title + ' · ' + (id ? name || storeLabel(id) : '空车')));
    rows.forEach(function (row) {
      host.appendChild(el('p', 'card__desc', row.dish_name + ' × ' + row.quantity + ' · ' + specLabel(row.spec) + ' · 单价 ¥' + formatMoney(row.price) + ' · 小计 ¥' + formatMoney(row.price * row.quantity)));
    });
    host.appendChild(el('p', 'price-text', '合计 ¥' + formatMoney(cartTotal(rows))));
  }

  async function installCart(before, wanted, source, confirmSwitch) {
    var owner = sessionId;
    var page = viewId;
    var from = cartStore(before);
    var to = cartStore(wanted);
    var switching = from !== null && from !== to;
    if (!to) { throw new Error('购物车为空'); }
    if (switching && confirmSwitch !== true) { throw new Error('请先确认切换店铺'); }
    var items = wanted.map(function (row) {
      return {store_id: row.store_id, dish_id: row.dish_id, dish_name: row.dish_name, spec: row.spec, quantity: row.quantity, price: row.price};
    });
    if (from === to && before.some(function (row) {
      return !items.some(function (next) { return cartStamp([row]) === cartStamp([next]); });
    })) { throw new Error('当前购物车已有不同内容，请先核对，未覆盖原车'); }
    await verifySelection(items, before);
    checkCartSession(owner, page);
    var expected = await expectCart(before);
    checkCartSession(owner, page);
    checkCartRecord(null);
    var all = drafts(true);
    if (source && !matchesDraft(all, source)) { throw new Error('本店草稿已变更，请刷新后重试'); }
    if (cartStamp(expected) === cartStamp(items)) {
      if (source) { forgetDrafts([source]); }
      paintCart(expected);
      return;
    }

    /* 写入前持久保存完整快照，响应丢失或切换会话后仍可核对。 */
    var record = {
      userId: state.user.id, version: Date.now() + '-' + Math.random(),
      before: expected, wanted: items,
      fromName: from ? storeLabel(from) : '空车', toName: storeLabel(to)
    };
    saveLocal(CART_RECOVERY_KEY, record);
    checkCartSession(owner, page);
    checkCartRecord(record);
    var primary = items[0];
    var response;
    try {
      var payload = {
        store_id: primary.store_id, dish_id: primary.dish_id,
        spec: primary.spec, quantity: primary.quantity,
        action: 'install', expected: expected, items: items,
        confirm_switch: switching && confirmSwitch === true
      };
      if (switching) {
        var switched = await apiRequest('DELETE', '/cart/items/' + expected[0].id + '?switch=1', payload);
        if (!switched || switched.deleted !== true || switched.id !== expected[0].id || !switched.installed) {
          throw new Error('切换店铺响应无效，请核对购物车');
        }
        response = switched.installed;
        var installedRows = checkedCartRows(response.items);
        if (!sameLine(response, primary) || response.quantity !== primary.quantity ||
            cartStamp(installedRows) !== cartStamp(items) ||
            !installedRows.some(function (row) { return row.id === response.id && sameLine(row, primary); })) {
          throw new Error('切换后的购物车与确认内容不一致，请核对购物车');
        }
      } else {
        response = await apiPost('/cart/items', payload);
      }
    } catch (error) {
      checkCartSession(owner, page);
      if (error.obsolete) { throw error; }
      var rejected = error.status >= 400 && error.status < 500 && error.status !== 408;
      var message = rejected ? (error.status === 409 ? '购物车已变更，本次更新被拒绝' : error.message || '购物车更新被拒绝') : '购物车更新结果尚未确认，请勿重复提交';
      var latest = rejected && error.status !== 409 ? expected : null;
      /* 冲突或结果不明时只回读，实车恰好等于目标也不能认领本次写入。 */
      for (var attempt = 0; latest === null && attempt < 2; attempt += 1) {
        try {
          latest = await readCart();
        } catch (readError) {
          checkCartSession(owner, page);
          if (readError.obsolete) { throw readError; }
        }
        checkCartSession(owner, page);
      }
      if (rejected) {
        try { clearCartRecord(record); }
        catch (storageError) { message += '，本机记录待核对'; }
      }
      if (latest === null) {
        cartSync = {rows: expected, message: '暂时无法读取实车。以下为更新前快照，请重新同步后核对。'};
      }
      paintCart(latest || expected);
      throw cartReviewError(message + (rejected ? '。请核对购物车后重试。' : '。已保留原车和目标快照，请核对购物车。'));
    }
    checkCartSession(owner, page);
    /* 写入已成功，独立回读实车。后续核对失败不得重放安装请求。 */
    var actual = null;
    try {
      actual = await readCart();
    } catch (readError) {
      if (readError.obsolete) { throw readError; }
    }
    checkCartSession(owner, page);
    var primaryChanged = actual && response && response.id !== undefined && !actual.some(function (row) {
      return row.id === response.id && sameLine(row, primary);
    });
    if (!actual || primaryChanged || cartStamp(actual) !== cartStamp(items)) {
      var notice = actual ? '购物车已更新，但当前实车与提交结果不一致，请核对后再操作。' : '购物车已更新，暂时无法读取实车，请重新同步后核对，勿重复提交。';
      try {
        checkCartRecord(record);
        saveLocal(CART_RECOVERY_KEY, Object.assign({}, record, {committed: true}));
      } catch (storageError) {
        notice += '本机核对记录未能更新。';
      }
      if (!actual) {
        cartSync = {rows: expected, message: notice + '以下为更新前快照。'};
      }
      paintCart(actual || expected);
      return {kind: 'warning', message: notice};
    }
    try {
      checkCartRecord(record);
      if (switching) { stageCartDrafts(drafts(true), expected); }
      if (source) { forgetDrafts([source]); }
      clearCartRecord(record);
    } catch (storageError) {
      showToast('购物车已更新，本机备份暂未清除，请前往购物车核对', 'warning');
    }
    paintCart(actual);
  }

  function prepareCart(rows, mode, draftKey) {
    var owner = sessionId;
    var page = viewId;
    return withCart(async function () {
      var to = cartStore(rows);
      var before = await readCart();
      if (page !== viewId) { return; }
      var from = cartStore(before);
      if (mode === 'reorder' && before.length) {
        showToast('购物车已有菜品，为避免重复或覆盖，请先处理当前购物车', 'error', {label: '查看购物车', onAction: function () { navigate('#/cart'); }});
        return;
      }
      var source = mode === 'restore' ? {key: draftKey || String(to), rows: rows} : null;
      var saved = mode === 'add' && from !== to ? draftForStore(to) : null;
      if (mode === 'add' && (!from || from === to) && !saved) {
        var existing = before.find(function (row) { return sameLine(row, rows[0]); });
        if (existing && existing.quantity + rows[0].quantity > MAX_QUANTITY) { throw new Error(QTY_LIMIT_MESSAGE); }
        await updateCartLine(before, rows[0], false);
        return;
      }
      await verifySelection(rows, before);
      if (page !== viewId || !$('#modal-root').hidden) { return; }
      var switching = from !== null && from !== to;
      var title = switching ? '切换店铺' : mode === 'reorder' ? '再来一单' : saved ? '加入购物车' : '恢复购物车草稿';
      var message = switching ? '将当前购物车保存为本机草稿，再切换至' : '确认加入';
      var choice = null;
      if (saved) {
        message = (switching ? message + storeLabel(to) + '。' : '') + '本次所选：' + rows[0].dish_name + ' × ' + rows[0].quantity + ' · ' + specLabel(rows[0].spec) + '。';
        choice = selectField('cart-draft-choice', '加购方式', [
          ['single', '仅加入本次所选（保留原草稿）'],
          ['merge', '合并本店草稿']
        ], 'single');
      } else {
        message += storeLabel(to) + '的 ' + cartCount(rows) + ' 份菜品，合计 ¥' + formatMoney(cartTotal(rows)) + '。';
      }
      function selection() {
        if (!choice || choice.input.value !== 'merge') { return {wanted: rows, source: source}; }
        if (cartStore(saved.rows) !== to) { throw new Error('草稿店铺信息已变更，请重新核对'); }
        var wanted = saved.rows.map(function (item) { return Object.assign({}, item); });
        var match = wanted.find(function (item) { return sameLine(item, rows[0]); });
        if (match) {
          if (match.quantity + rows[0].quantity > MAX_QUANTITY) { throw new Error(QTY_LIMIT_MESSAGE); }
          match.quantity += rows[0].quantity;
        } else { wanted.push(rows[0]); }
        return {wanted: wanted, source: saved};
      }
      openDialog({
        title: title,
        message: message,
        confirmText: switching ? '确认切换' : (mode === 'reorder' || saved) ? '确认加入购物车' : '恢复草稿',
        setup: function (dialog) {
          if (before.length) { describeCart(dialog, switching ? '原购物车（保存为草稿）' : '当前购物车', before); }
          if (!choice) { describeCart(dialog, '确认后的购物车', rows); return; }
          var preview = el('div');
          preview.setAttribute('aria-live', 'polite');
          appendNodes(dialog, choice.field, preview);
          describeCart(preview, '确认后的购物车', rows);
          choice.input.addEventListener('change', function () {
            if (choice.input.disabled) { return; }
            var errorNode = $('.field__error', dialog);
            var confirm = $('.dialog__actions .btn--primary', dialog);
            clear(preview);
            try {
              var plan = selection();
              describeCart(preview, plan.source ? '合并后的购物车' : '确认后的购物车', plan.wanted);
              errorNode.hidden = true;
              confirm.disabled = false;
            } catch (error) {
              errorNode.textContent = error.message;
              errorNode.hidden = false;
              confirm.disabled = true;
            }
          });
        },
        submit: function () {
          var plan = selection();
          if (choice) { choice.input.disabled = true; }
          return withCart(async function () {
            checkCartSession(owner, page);
            if (mode === 'add' && !switching && !plan.source) {
              await expectCart(before);
              checkCartSession(owner, page);
              await updateCartLine(before, rows[0], false);
              return;
            }
            var review;
            try {
              review = await installCart(before, plan.wanted, plan.source, switching);
            } catch (error) {
              if (!error.reviewCart) { throw error; }
              review = {kind: 'error', message: error.message};
            }
            if (review) {
              return function () {
                showToast(review.message, review.kind, {label: '核对购物车', onAction: function () { navigate('#/cart'); }});
              };
            }
            return function () {
              showToast(mode === 'add' ? '已加入购物车：' + rows[0].dish_name : '购物车已更新，请核对后下单', 'info');
              if (mode !== 'add') { navigate('#/cart'); }
            };
          }).finally(function () {
            if (choice) { choice.input.disabled = false; }
          });
        }
      });
    }).catch(function (error) { if (page === viewId) { handleApiError(error); } });
  }

  function renderBagDock(dock, rows, storeId) {
    clear(dock);
    var count = cartCount(rows);
    var active = cartStore(rows);
    var bag = button('购物袋 · ' + count + ' 份', 'btn--secondary bag-open', function () { navigate('#/cart'); }, 'cart');
    var total = el('strong', 'bag-total', '合计 ¥' + formatMoney(cartTotal(rows)));
    var copy = appendNodes(el('div', 'bag-copy'), total, el('span', '', active && active !== storeId ? '当前为' + storeLabel(active) + '的购物车' : '本地免配送费 · 无起送限制'));
    appendNodes(dock, bag, copy);
    if (pendingCartReview()) {
      dock.appendChild(button('核对购物车', 'btn--primary', function () { navigate('#/cart'); }, 'refresh'));
      return;
    }
    var saved = draftForStore(storeId);
    if (saved) {
      dock.appendChild(button('恢复本店草稿', 'btn--secondary', function () { prepareCart(saved.rows, 'restore', saved.key); }, 'refresh'));
    }
    var checkout = button('去结算', 'btn--primary', function () { navigate('#/cart'); }, 'check');
    checkout.disabled = !count;
    dock.appendChild(checkout);
  }

  function renderCartRecovery(wrap, rows) {
    var record = pendingCartReview();
    if (!record) { return; }
    var owner = sessionId;
    var page = viewId;
    var card = el('section', 'card draft-card');
    var actions = el('div', 'action-bar');
    function current() { return owner === sessionId && page === viewId && card.isConnected; }
    $all('.cart-line button, .summary-card button, .draft-card button', wrap).forEach(function (control) {
      control.disabled = true;
    });
    appendNodes(card, sectionTitle('上次切换尚未核对'),
      el('p', 'card__desc', record.fromName + ' → ' + record.toName + (record.committed ? '。购物车已更新，请核对当前实车与提交内容。' : '。更新结果尚未确认，之前的请求仍可能延迟生效。请先核对实车。') + '原车和目标快照均已保留，目标备份仅可手动恢复。'),
      el('p', 'card__desc', '确认保留后，可从本机分店草稿重新选择原店。刷新和核对均不会修改服务端购物车。'));

    var refresh = button('只读刷新', 'btn--secondary', function () {
      if (!current() || cartBusy || refresh.disabled) { return; }
      refresh.disabled = true;
      withCart(async function () {
        var actual = await readCart();
        if (!current()) { return; }
        paintCart(actual);
        showToast('已刷新购物车，请核对菜品、规格和金额', 'info');
      }, true).catch(function (error) {
        if (current()) { handleApiError(error); }
      }).finally(function () {
        if (current()) { refresh.disabled = false; }
      });
    }, 'refresh');

    var keep = button('保留当前购物车', 'btn--primary', function () {
      if (!current() || cartBusy || !$('#modal-root').hidden) { return; }
      openDialog({
        title: '保留当前购物车',
        message: '请核对下列实车与备份。确认后仅结束本次核对，保留实车及分店草稿。' + (record.committed ? '' : '之前的请求仍可能延迟生效，') + '下单前请再次核对。',
        confirmText: '确认保留',
        setup: function (dialog) {
          describeCart(dialog, '当前购物车（保留）', rows);
          describeCart(dialog, '原购物车备份', record.before, record.fromName);
          describeCart(dialog, '上次确认的目标', record.wanted, record.toName);
        },
        submit: function () {
          return withCart(async function () {
            checkCartSession(owner, page);
            checkCartRecord(record);
            var actual = await readCart();
            checkCartSession(owner, page);
            checkCartRecord(record);
            if (cartStamp(actual, true) !== cartStamp(rows, true)) {
              paintCart(actual);
              return function () { showToast('购物车已变化，已刷新实车，请重新核对后确认', 'warning'); };
            }
            stageCartDrafts(drafts(true), record.before, record.wanted);
            clearCartRecord(record);
            paintCart(actual);
            return function () { showToast('已保留当前购物车，原车与目标草稿可在本机分店草稿中查看', 'info'); };
          }, true);
        }
      });
    }, 'check');
    appendNodes(actions, refresh, keep);
    card.appendChild(actions);
    wrap.prepend(card);
  }

  function renderCart(main) {
    main.appendChild(el('h1', 'page__title', '购物车'));
    var wrap = el('div', 'stack');
    wrap.id = 'cart-list';
    main.appendChild(wrap);
    bindCart(wrap, function (rows) {
      clear(wrap);
      var storeId = cartStore(rows);
      if (!rows.length) {
        appendNodes(wrap, emptyState('购物车为空，去菜单页挑选菜品吧。'), button('去选店铺', 'btn--primary', function () { navigate('#/stores'); }));
      } else {
        var heading = appendNodes(el('div', 'row-between'), sectionTitle(storeLabel(storeId)), button('继续选购', 'btn--secondary', function () { navigate('#/stores/' + storeId); }, 'dish'));
        wrap.appendChild(heading);
        rows.forEach(function (row) { wrap.appendChild(cartRow(row, rows)); });
        var total = cartTotal(rows);
        var summary = el('section', 'card summary-card');
        appendNodes(summary, sectionTitle('费用明细'), el('p', 'card__desc', '商品小计 · ' + cartCount(rows) + ' 份　¥' + formatMoney(total)), el('p', 'card__desc', '配送费 ¥0.00 · 本地免配送费 · 无起送限制'), el('p', 'card__desc', '预计 30–45 分钟送达，无其他费用'), el('p', 'summary-card__total price-text', '合计：¥' + formatMoney(total)), button('去下单', 'btn--primary', function () { openCheckoutDialog(rows, total); }));
        wrap.appendChild(summary);
      }
      var saved = drafts();
      var ids = Object.keys(saved).filter(function (id) { return Array.isArray(saved[id]) && saved[id].length; });
      if (ids.length) { wrap.appendChild(sectionTitle('本机分店草稿')); }
      ids.forEach(function (id) {
        var draft = saved[id];
        var draftStore = draft[0].store_id;
        var caption = storeLabel(draftStore);
        if (isReviewDraft(id)) { caption += ' · 目标备份（仅手动恢复）'; }
        else if (id !== String(draftStore)) { caption += ' · 备份 ' + id.split(':').pop(); }
        var card = el('section', 'card draft-card');
        appendNodes(card, el('h3', '', caption), el('p', 'card__desc', draft.map(function (row) {
          return row.dish_name + ' × ' + row.quantity + ' · ' + specLabel(row.spec);
        }).join('、')), el('p', 'price-text', '保存时合计 ¥' + formatMoney(cartTotal(draft))));
        var actions = el('div', 'action-bar');
        appendNodes(actions, button('恢复草稿', 'btn--primary', function () { prepareCart(draft, 'restore', id); }, 'refresh'), button('删除草稿', 'btn--secondary', function () {
          openDialog({title: '删除草稿', message: '确认移除「' + caption + '」的本机草稿吗？当前购物车不受影响。', confirmText: '确认删除', submit: function () {
            return withCart(function () {
              forgetDrafts([{key: id, rows: draft}]);
              return render;
            });
          }});
        }, 'close'));
        appendNodes(card, actions);
        wrap.appendChild(card);
      });
      renderCartRecovery(wrap, rows);
    });
  }

  function cartRow(item, rows) {
    var card = el('article', 'card cart-line');
    var copy = el('div', 'cart-line__copy');
    appendNodes(copy, el('h2', 'card__title', item.dish_name || '菜品'), el('p', 'card__desc', '规格：' + specLabel(item.spec)), el('p', 'price-text', '单价 ¥' + formatMoney(item.price) + ' × ' + item.quantity));
    var controls = el('div', 'qty-row');
    function change(quantity) {
      var page = viewId;
      var owner = sessionId;
      var operation = document.activeElement === plus ? 'plus' : 'minus';
      if (cartSync) { return; }
      $all('button', controls).forEach(function (btn) { btn.disabled = true; });
      withCart(async function () {
        await expectCart(rows);
        checkCartSession(owner);
        if (page !== viewId) { return; }
        var synced = await updateCartLine(rows, Object.assign({}, item, {quantity: quantity}), true);
        if (!synced || owner !== sessionId || page !== viewId) { return; }
        var next = $('#cart-' + operation + '-' + item.id);
        if (next && !next.disabled) { next.focus(); }
      }).catch(function (error) {
        if (owner !== sessionId || page !== viewId || error.obsolete || cartSync) { return; }
        minus.disabled = item.quantity <= 1;
        plus.disabled = item.quantity >= MAX_QUANTITY;
        remove.disabled = false;
        handleApiError(error);
      });
    }
    var minus = button('−', 'btn--secondary qty-btn', function () { change(item.quantity - 1); });
    minus.id = 'cart-minus-' + item.id;
    minus.disabled = item.quantity <= 1;
    minus.setAttribute('aria-label', '减少' + item.dish_name + '数量');
    var plus = button('+', 'btn--secondary qty-btn', function () { change(item.quantity + 1); });
    plus.id = 'cart-plus-' + item.id;
    plus.disabled = item.quantity >= MAX_QUANTITY;
    plus.setAttribute('aria-label', '增加' + item.dish_name + '数量');
    var remove = button('移除', 'btn--secondary', function () { change(0); });
    appendNodes(controls, minus, el('span', 'qty-value', item.quantity), plus, remove);
    if (plus.disabled) { controls.appendChild(el('span', 'field__error', QTY_LIMIT_MESSAGE)); }
    appendNodes(card, copy, controls, el('strong', 'price-text', '¥' + formatMoney(item.price * item.quantity)));
    return card;
  }

  function addresses() {
    var saved = localData('addresses', []);
    return Array.isArray(saved) ? saved.filter(function (entry) {
      return entry && typeof entry.address === 'string' && typeof entry.contact === 'string';
    }) : [];
  }

  function saveAddress(address, contact) {
    var entries = addresses().filter(function (entry) { return entry.address !== address || entry.contact !== contact; });
    entries.unshift({address: address, contact: contact});
    saveLocal('addresses', entries);
  }

  function addressChooser(dialog, address, contact) {
    var entries = addresses();
    var choices = entries.map(function (entry, index) { return [index, entry.address + ' · ' + entry.contact]; });
    choices.push(['new', '填写新地址']);
    var select = selectField('address-book', '本机地址簿', choices, entries.length ? 0 : 'new');
    function choose() {
      var entry = entries[Number(select.input.value)];
      address.value = entry ? entry.address : '';
      contact.value = entry ? entry.contact : '';
    }
    select.input.addEventListener('change', choose);
    dialog.insertBefore(select.field, address.parentNode);
    address.autocomplete = 'street-address';
    contact.autocomplete = 'tel';
    choose();
    return {input: select.input, entries: entries};
  }

  function openAddressBook() {
    openDialog({
      title: '送达地址', message: '地址仅保存在本机，按当前顾客账号区分。',
      inputLabel: '配送地址', inputName: 'address', inputErrorText: '配送地址不能为空',
      secondInputLabel: '联系方式', secondInputName: 'contact', secondInputErrorText: '联系方式不能为空', confirmText: '保存地址',
      setup: function (dialog, address, contact) {
        var chooser = addressChooser(dialog, address, contact);
        if (chooser.entries.length) {
          var remove = button('删除所选地址', 'btn--secondary', function () {
            var target = chooser.entries[chooser.input.value];
            if (!target || !dialog.isConnected || dialog.hasAttribute('aria-busy') || !isCustomer()) { return; }
            try {
              var latest = addresses();
              var remaining = latest.filter(function (entry) {
                return entry.address !== target.address || entry.contact !== target.contact;
              });
              var missing = remaining.length === latest.length;
              if (!missing) { saveLocal('addresses', remaining); }
              closeDialog();
              render();
              if (missing) {
                openAddressBook();
                showToast('所选地址已不存在，已刷新地址簿', 'info');
              }
            } catch (error) { showToast(error.message, 'error', {label: '知道了'}); }
          }, 'close');
          chooser.input.addEventListener('change', function () { remove.disabled = chooser.input.value === 'new'; });
          dialog.appendChild(remove);
        }
      },
      submit: function (address, contact) {
        saveAddress(address.trim(), contact.trim());
        return render;
      }
    });
  }

  function deliverySlots() {
    var entries = [['尽快送达（预计 30–45 分钟）', '尽快送达（预计 30–45 分钟）']];
    var start = Math.ceil((Date.now() + 45 * 60000) / 1800000) * 1800000;
    function clockText(date) { return String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0'); }
    for (var i = 0; i < 5; i += 1) {
      var from = new Date(start + i * 1800000);
      var to = new Date(from.getTime() + 1800000);
      var label = (from.getMonth() + 1) + '月' + from.getDate() + '日 ' + clockText(from) + '–' + clockText(to);
      entries.push([label, label]);
    }
    return entries;
  }

  function openCheckoutDialog(items, total) {
    var storeId = cartStore(items);
    if (!storeId || !requireLogin()) { return; }
    var key = 'idem-' + (global.crypto && global.crypto.randomUUID ? global.crypto.randomUUID() : Date.now() + '-' + Math.floor(Math.random() * 1000000000));
    var slot;
    var note;
    var remember;
    openDialog({
      title: '确认下单',
      message: '合计 ¥' + formatMoney(total) + '，请填写配送地址与联系方式。',
      inputLabel: '配送地址', inputName: 'address', inputErrorText: '配送地址不能为空',
      secondInputLabel: '联系方式', secondInputName: 'contact', secondInputErrorText: '联系方式不能为空',
      confirmText: '提交订单',
      setup: function (dialog, address, contact) {
        addressChooser(dialog, address, contact);
        slot = selectField('delivery-time', '希望送达时段', deliverySlots());
        note = textInput('order-note', '订单备注（选填）');
        note.input.name = 'note';
        note.input.placeholder = '例如少放辣、送到门口';
        remember = el('input');
        remember.type = 'checkbox';
        remember.checked = true;
        var label = appendNodes(el('label', 'row remember-address'), remember, el('span', '', '保存到本机地址簿'));
        appendNodes(dialog, label, slot.field, note.field, el('p', 'card__desc', '商品 ¥' + formatMoney(total) + ' · 配送费 ¥0.00 · 无起送限制'), el('p', 'price-text', '应付 ¥' + formatMoney(total)));
      },
      submit: function (address, contact) {
        var rawAddress = address.trim();
        var rawContact = contact.trim();
        var delivery = rawAddress + ' ｜ 希望送达：' + slot.input.value;
        if (note.input.value.trim()) { delivery += ' ｜ 备注：' + note.input.value.trim(); }
        var shouldSave = remember.checked;
        return withCart(async function () {
          /* 结算保留实车原行，提交前仍按条目 ID 复核整车。 */
          await verifySelection(items, items);
          await expectCart(items);
          var result = await apiPost('/orders', {store_id: storeId, address: delivery, contact: rawContact, idempotency_key: key});
          var order = result.order || result;
          if (!order.id) { throw new Error('请在我的订单中核对下单结果'); }
          if (shouldSave) {
            try { saveAddress(rawAddress, rawContact); } catch (err) { showToast('订单已创建，地址未能保存到本机', 'warning'); }
          }
          paintCart([]);
          return function () {
            showToast('下单成功，订单金额 ¥' + formatMoney(order.total_amount !== undefined ? order.total_amount : total), 'info');
            navigate('#/orders/' + order.id);
          };
        });
      }
    });
  }

  function renderOrders(main) {
    main.appendChild(el('h1', 'page__title', '我的订单'));
    var wrap = el('div', 'stack');
    wrap.id = 'order-list';
    main.appendChild(wrap);
    follow(wrap, function () { return apiGet('/orders'); }, function (host, data) {
      var orders = normalizeList(data);
      if (!orders.length) {
        appendNodes(host, emptyState('还没有订单，快去下一单吧。'), button('去点餐', 'btn--primary', function () { navigate('#/stores'); }));
      }
      orders.forEach(function (order) {
        var card = orderRow(order);
        card.dataset.order = order.id;
        card.classList.add('order-row');
        if (order.created_at) { card.appendChild(el('span', 'card__desc', localTime(order.created_at))); }
        host.appendChild(card);
      });
    }, 6000);
  }

  function localTime(value) {
    var date = new Date(value);
    return isNaN(date.getTime()) ? String(value || '') : date.toLocaleString('zh-CN', {hour12: false});
  }

  function timeCounter(value, mode) {
    var node = el('span', 'time-counter');
    node.setAttribute('data-time', String(Date.parse(value)));
    node.setAttribute('data-clock', mode);
    updateCounter(node);
    return node;
  }

  function updateCounter(node) {
    var timestamp = Number(node.getAttribute('data-time'));
    if (!Number.isFinite(timestamp)) { node.textContent = '时间信息暂不可用'; return; }
    var remaining = node.getAttribute('data-clock') === 'pay';
    var delta = remaining ? timestamp - Date.now() : Date.now() - timestamp;
    var seconds = Math.max(0, remaining ? Math.ceil(delta / 1000) : Math.floor(delta / 1000));
    var display = String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
    node.textContent = remaining ? '支付倒计时 ' + display : '制作计时 ' + display;
    if (remaining && seconds === 0) {
      var pay = $('#order-detail [data-pay]');
      if (pay) { pay.disabled = true; }
    }
  }

  function stopPolling() {
    if (pollTimer !== null) { global.clearInterval(pollTimer); pollTimer = null; }
  }

  function follow(host, read, paint, period) {
    stopPolling();
    var page = viewId;
    var previous;
    var stamp;
    var next = 0;
    var loading = false;
    var failure = null;
    host.appendChild(el('p', 'loading-text', '正在同步数据…'));
    function current() { return page === viewId && host.isConnected; }
    function blocked() {
      var focus = document.activeElement;
      return !$('#modal-root').hidden || actionBusy || cartBusy || (focus && /^(INPUT|TEXTAREA|SELECT)$/.test(focus.tagName) && host.contains(focus));
    }
    function retry() { next = 0; tick(); }
    async function tick() {
      if (!current()) { return; }
      if (!document.hidden) { $all('[data-clock]', host).forEach(updateCounter); }
      if (loading || blocked() || (document.hidden && previous !== undefined) || Date.now() < next) { return; }
      loading = true;
      try {
        var value = await read();
        if (!current() || blocked()) { return; }
        var signature = JSON.stringify(value);
        if (failure) { failure.remove(); failure = null; }
        if (stamp !== signature) {
          var active = document.activeElement;
          var focusedCard = active && active.closest ? active.closest('[data-order]') : null;
          var label = focusedCard && active.textContent;
          var fragment = document.createDocumentFragment();
          paint(fragment, value, previous);
          host.replaceChildren(fragment);
          if (focusedCard && label) {
            var replacement = $all('[data-order] button', host).find(function (btn) {
              return btn.closest('[data-order]').dataset.order === focusedCard.dataset.order && btn.textContent === label;
            });
            if (replacement) { replacement.focus({preventScroll: true}); }
          }
          previous = value;
          stamp = signature;
        }
        if (host.id === 'order-detail' && (value.status === 'completed' || value.status === 'cancelled')) { stopPolling(); }
      } catch (error) {
        if (!current() || error.obsolete || blocked()) { return; }
        if (previous === undefined || error.status === 403 || error.status === 404) {
          clear(host);
          previous = undefined;
          stamp = undefined;
          failure = null;
        }
        if (!failure) {
          failure = errorState(error.message || '同步失败，请重试', retry);
          host.prepend(failure);
        }
      } finally {
        next = Date.now() + period;
        loading = false;
      }
    }
    pollTimer = global.setInterval(tick, 1000);
    tick();
  }

  function runAction(request, message, trigger, shouldDisable) {
    if (actionBusy) { return; }
    var page = viewId;
    actionBusy = true;
    if (trigger) { trigger.disabled = true; }
    Promise.resolve().then(request).then(function () {
      if (page !== viewId) { return; }
      showToast(message, 'info');
      render();
    }).catch(function (error) {
      if (page === viewId) {
        if (trigger) { trigger.disabled = shouldDisable ? shouldDisable() : false; }
        handleApiError(error);
      }
    }).finally(function () { actionBusy = false; });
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
      {key: 'pending_accept', label: '1. 待接单', icon: 'orders'},
      {key: 'accepted', label: '2. 已接单', icon: 'check'},
      {key: 'delivering', label: '3. 配送中', icon: 'truck'},
      {key: 'completed', label: '4. 已完成', icon: 'flag'}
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
      } else if (idx === current) {
        li.classList.add('is-current');
        li.setAttribute('aria-current', 'step');
      } else if (idx < current) {
        li.classList.add('is-done');
      }
      li.appendChild(icon(step.icon, 16));
      li.appendChild(el('span', '', step.label));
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
    main.appendChild(wrap);
    follow(wrap, function () { return apiGet('/orders/' + orderId); }, renderOrderDetailPage, 4000);
  }

  function orderItems(order) {
    return normalizeList(order.items || order.order_items);
  }

  function orderLines(order) {
    var list = el('div', 'order-lines');
    orderItems(order).forEach(function (item) {
      var price = item.unit_price_snapshot !== undefined ? item.unit_price_snapshot : item.price;
      var row = el('div', 'order-line');
      var copy = appendNodes(el('div'), el('strong', '', (item.dish_name || item.name) + ' × ' + item.quantity), el('p', 'card__desc', '规格：' + specLabel(item.spec) + ' · 单价 ¥' + formatMoney(price)));
      appendNodes(row, copy, el('span', 'line-amount', '¥' + formatMoney(price * item.quantity)));
      list.appendChild(row);
    });
    return list;
  }

  function deliveryInfo(order) {
    var info = el('div', 'delivery-info');
    appendNodes(info, el('p', 'card__desc', '配送地址：' + (order.address || '')), el('p', 'card__desc', '联系方式：' + (order.contact || '')));
    if (order.created_at) { info.appendChild(el('p', 'card__desc', '下单时间：' + localTime(order.created_at))); }
    return info;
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
    var info = el('section', 'card order-info');
    info.appendChild(orderStatusBadge(order.status));
    if (order.status === 'pending_pay' && order.pay_expire_at) { info.appendChild(timeCounter(order.pay_expire_at, 'pay')); }
    appendNodes(info, deliveryInfo(order), el('p', 'card__desc', '本地免配送费 · 无起送限制 · 配送费 ¥0.00'), el('p', 'price-text', '订单金额 ¥' + formatMoney(order.total_amount)));
    container.appendChild(info);
    var items = orderItems(order);
    if (items.length) {
      var itemsBox = el('section', 'card');
      appendNodes(itemsBox, sectionTitle('订单明细'), orderLines(order));
      container.appendChild(itemsBox);
    }
    var actions = el('div', 'action-bar');
    actions.setAttribute('data-order', String(order.id));
    if (order.status === 'pending_pay') {
      var payExpired = function () {
        return Boolean(order.pay_expire_at && Date.parse(order.pay_expire_at) <= Date.now());
      };
      var pay = button('立即支付', 'btn--primary', function () {
        if (payExpired()) { pay.disabled = true; return; }
        runAction(function () {
          if (payExpired()) { throw new Error('支付已超时，请刷新订单'); }
          return apiPost('/orders/' + order.id + '/pay', {result: 'success'});
        }, '支付成功', pay, payExpired);
      });
      pay.setAttribute('data-pay', 'true');
      pay.disabled = payExpired();
      actions.appendChild(pay);
    }
    if (order.status === 'pending_pay' || order.status === 'pending_accept') {
      actions.appendChild(button('取消订单', 'btn--secondary', function () {
        openDialog({
          title: '确认取消订单',
          message: order.status === 'pending_pay' ? '确认取消该待支付订单吗？取消后不可恢复。' : '该订单已支付，取消后系统将执行退款模拟（已支付将标记退款模拟）。',
          confirmText: '确认取消',
          onConfirm: function () { cancelOrder(order.id); }
        });
      }));
    }
    if (['pending_accept', 'accepted', 'delivering'].indexOf(order.status) >= 0) {
      var remind = button('催单', 'btn--secondary', function () {
        var page = viewId;
        remind.disabled = true;
        apiPost('/orders', {action: 'remind', order_id: order.id}).then(function () {
          if (page !== viewId) { return; }
          showToast('已提醒商家，请耐心等待', 'info');
          remind.disabled = false;
        }).catch(function (error) {
          if (page !== viewId) { return; }
          remind.disabled = false;
          if (error.status === 429) { showToast(error.message || '催单过于频繁，请稍后重试', 'error', {label: '知道了'}); }
          else { handleApiError(error); }
        });
      }, 'clock');
      actions.appendChild(remind);
    }
    if (order.status === 'delivering') {
      var receipt = button('确认收货', 'btn--primary', function () {
        runAction(function () { return apiPost('/orders/' + order.id + '/confirm-receipt', {}); }, '已确认收货，订单完成', receipt);
      });
      actions.appendChild(receipt);
    }
    if ((order.status === 'completed' || order.status === 'cancelled') && items.length) {
      var again = button('再来一单', 'btn--primary', function () {
        if (!requireLogin()) { return; }
        again.disabled = true;
        var rows = items.map(function (item) {
          return {store_id: order.store_id, dish_id: item.dish_id, dish_name: item.dish_name || item.name, spec: item.spec || 'standard', quantity: item.quantity, price: item.unit_price_snapshot !== undefined ? item.unit_price_snapshot : item.price};
        });
        prepareCart(rows, 'reorder').finally(function () { again.disabled = false; });
      }, 'refresh');
      actions.appendChild(again);
    }
    if (actions.childNodes.length) { container.appendChild(actions); }
  }

  function cancelOrder(orderId) {
    runAction(function () { return apiPost('/orders/' + orderId + '/cancel', {reason: '用户主动取消'}); }, '订单已取消');
  }

  function kpiGrid(entries) {
    var grid = el('div', 'kpi-grid');
    entries.forEach(function (entry) {
      var card = el('div', 'kpi-card');
      var glyph = icon(entry[2], 20);
      glyph.setAttribute('class', 'icon kpi-card__icon');
      appendNodes(card, glyph, el('span', 'kpi-card__label', entry[0]), el('span', 'kpi-card__value' + (entry[3] ? ' kpi-card__value--' + entry[3] : ''), entry[1]));
      grid.appendChild(card);
    });
    return grid;
  }

  function renderMerchantOrders(main) {
    merchantHeader(main, '商家订单看板');
    var wrap = el('div', 'stack');
    wrap.id = 'merchant-order-list';
    main.appendChild(wrap);
    follow(wrap, function () { return apiGet('/merchant/orders'); }, function (host, data, previous) {
      var orders = normalizeList(data);
      var columns = ['pending_accept', 'accepted', 'delivering', 'pending_pay', 'completed', 'cancelled'];
      var grouped = Object.create(null);
      columns.forEach(function (status) { grouped[status] = []; });
      var revenue = 0;
      orders.forEach(function (order) {
        if (!grouped[order.status]) { grouped[order.status] = []; columns.push(order.status); }
        grouped[order.status].push(order);
        if (order.status === 'completed') { revenue += order.total_amount; }
      });
      if (previous !== undefined) {
        var old = new Map(normalizeList(previous).map(function (order) { return [order.id, order]; }));
        var arrivals = grouped.pending_accept.filter(function (order) { return !old.has(order.id) || old.get(order.id).status !== 'pending_accept'; });
        var reminders = orders.filter(function (order) { return order.reminded && old.has(order.id) && !old.get(order.id).reminded; });
        if (arrivals.length) { showToast('新订单提醒 · ' + arrivals.length + ' 单待接单', 'warning'); }
        if (reminders.length) { showToast('顾客催单 · ' + reminders.map(function (order) { return order.order_no || '#' + order.id; }).join('、'), 'warning'); }
      }
      host.appendChild(kpiGrid([
        ['待接单', grouped.pending_accept.length, 'clock', 'accent'],
        ['制作 / 配送中', grouped.accepted.length + grouped.delivering.length, 'truck'],
        ['已完成', grouped.completed.length, 'check'],
        ['完成总额', '¥' + formatMoney(revenue), 'flame', 'price']
      ]));
      var summary = el('div', 'kitchen-summary');
      summary.setAttribute('role', 'status');
      appendNodes(summary, icon('clock', 20), el('strong', '', '待接单 ' + grouped.pending_accept.length + ' 单'), el('span', '', '自动刷新 · 新单与催单提醒'));
      host.appendChild(summary);
      if (!orders.length) { host.appendChild(emptyState('本店暂无订单。')); }
      var board = el('div', 'merchant-board');
      columns.forEach(function (status) {
        var group = grouped[status];
        var title = orderStatusLabel(status);
        var column = el('section', 'merchant-board__column');
        column.setAttribute('data-status', status);
        column.appendChild(el('h2', 'merchant-board__title', title + '（' + group.length + '）'));
        var list = el('div', 'stack merchant-board__list');
        if (!group.length) { list.appendChild(emptyState('暂无' + title + '订单')); }
        group.slice().sort(function (a, b) {
          if (status === 'pending_accept' || status === 'accepted') { return Number(Boolean(b.reminded)) - Number(Boolean(a.reminded)) || a.id - b.id; }
          return b.id - a.id;
        }).forEach(function (order) { list.appendChild(merchantOrderCard(order)); });
        appendNodes(column, list);
        board.appendChild(column);
      });
      host.appendChild(board);
    }, 4000);
  }

  function printReceipt(order) {
    if (!state.user || state.user.role !== 'merchant') { return; }
    var host = $('#print-receipt');
    clear(host);
    appendNodes(host, el('h1', '', storeNames[state.user.merchant_id] || '苍穹外卖'), el('h2', '', order.order_no || '订单 #' + order.id), el('p', '', orderStatusLabel(order.status)), orderLines(order), el('p', '', '合计 ¥' + formatMoney(order.total_amount)), deliveryInfo(order));
    if (order.reminded) { host.appendChild(el('strong', '', '顾客已催单')); }
    if (order.cancel_reason) { host.appendChild(el('p', '', '取消原因：' + order.cancel_reason)); }
    document.body.classList.add('printing-receipt');
    try { global.print(); } finally {
      document.body.classList.remove('printing-receipt');
      clear(host);
    }
  }

  function merchantOrderCard(order) {
    var card = el('article', 'card kitchen-order' + (order.reminded ? ' is-reminded' : ''));
    card.dataset.order = order.id;
    var header = appendNodes(el('div', 'row-between'), el('h2', 'card__title', order.order_no || ('订单 #' + order.id)), orderStatusBadge(order.status));
    card.appendChild(header);
    if (order.reminded) { card.appendChild(el('span', 'badge badge--danger', '顾客已催单')); }
    if (order.status === 'accepted' && (order.accepted_at || order.updated_at)) { card.appendChild(timeCounter(order.accepted_at || order.updated_at, 'cook')); }
    appendNodes(card, orderLines(order), el('p', 'price-text', '金额 ¥' + formatMoney(order.total_amount)), deliveryInfo(order));
    if (order.cancel_reason) { card.appendChild(el('p', 'card__desc', '取消原因：' + order.cancel_reason)); }
    var actions = el('div', 'action-bar');
    var path = '/merchant/orders/' + order.id + '/transition';
    function transition(label, action, message) {
      var control = button(label, 'btn--primary', function () {
        runAction(function () { return apiPost(path, {action: action}); }, message, control);
      });
      actions.appendChild(control);
    }
    if (order.status === 'pending_accept') {
      transition('接单', 'accept', '已接单');
      actions.appendChild(button('拒单', 'btn--secondary', function () {
        openDialog({
          title: '拒单确认', message: '请填写拒单原因，已支付订单将自动执行退款模拟。',
          inputLabel: '拒单原因', inputName: 'reason', confirmText: '提交拒单', inputErrorText: '拒单原因不能为空',
          submit: async function (reason) {
            await apiPost(path, {action: 'reject', reason: reason.trim()});
            return function () { showToast('已拒单', 'info'); render(); };
          }
        });
      }));
    }
    if (order.status === 'accepted') { transition('开始配送', 'deliver', '已开始配送'); }
    if (order.status === 'delivering') { transition('完成订单', 'complete', '订单已完成'); }
    actions.appendChild(button('打印小票', 'btn--secondary', function () { printReceipt(order); }, 'orders'));
    card.appendChild(actions);
    return card;
  }

  function merchantHeader(main, title) {
    var head = el('div', 'workspace-head row-between');
    var copy = appendNodes(el('div'), el('span', 'workspace-kicker', '后厨工作台'), el('h1', 'page__title', title));
    var controls = el('div', 'row');
    appendNodes(head, copy, controls);
    main.appendChild(head);
    var owner = sessionId;
    var id = state.user.merchant_id;
    function current() { return owner === sessionId && controls.isConnected; }
    function showStatus(store) {
      if (!current()) { return; }
      if (!store || (store.business_status !== 'open' && store.business_status !== 'closed')) {
        throw new Error('营业状态读取失败');
      }
      clear(controls);
      if (id && store.store_name) { storeNames[id] = store.store_name; }
      var open = store.business_status === 'open';
      var label = open ? '打烊' : '开始营业';
      appendNodes(controls, el('strong', '', store.store_name || storeNames[id] || '本店'), el('span', 'badge ' + (open ? 'badge--ok' : 'badge--muted'), open ? '营业中' : '已打烊'));
      var toggle = button(label, 'btn--secondary', function () {
        if (!current()) { return; }
        openDialog({
          title: '确认' + label, message: '确认将本店调整为' + (open ? '打烊' : '营业中') + '吗？', confirmText: '确认' + label,
          submit: async function () {
            if (!current()) { throw obsoleteError(); }
            var target = open ? 'closed' : 'open';
            await apiPatch('/merchant/store', {business_status: target});
            if (!current()) { throw obsoleteError(); }
            var actual = await apiGet('/merchant/store');
            if (!actual || actual.business_status !== target) { throw new Error('营业状态未更新，请刷新后重试'); }
            return function () {
              if (!current()) { return; }
              showStatus(actual);
              showToast('营业状态已更新', 'info');
            };
          }
        });
      }, 'store');
      controls.appendChild(toggle);
    }
    function loadStatus() {
      if (!current()) { return; }
      clear(controls);
      controls.appendChild(el('span', 'loading-text', '正在读取营业状态…'));
      apiGet('/merchant/store').then(showStatus).catch(function (error) {
        if (!current() || error.obsolete) { return; }
        clear(controls);
        appendNodes(controls, el('span', 'card__desc', error.status === 404 ? '店铺尚未公开' : '营业状态读取失败'), button('刷新重试', 'btn--secondary', loadStatus));
      });
    }
    loadStatus();
  }

  function renderMerchantDishes(main) {
    merchantHeader(main, '菜品管理');
    var form = el('section', 'card form-card dish-create');
    form.appendChild(sectionTitle('新增菜品'));
    var wrap = el('div', 'merchant-dishes');
    wrap.id = 'merchant-dish-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载菜品…'));
    appendNodes(main, form, wrap);
    Promise.all([apiGet('/categories'), apiGet('/merchant/dishes')]).then(function (values) {
      if (!wrap.isConnected) { return; }
      var categories = normalizeList(values[0]).filter(function (category) { return category.enabled !== 0 && category.status !== 'disabled'; });
      var dishes = normalizeList(values[1]);
      clear(wrap);
      if (categories.length) { form.appendChild(dishEditor(null, categories)); }
      else { form.appendChild(emptyState('暂无启用分类，请联系管理员。')); }
      if (!dishes.length) { wrap.appendChild(emptyState('暂无菜品，请先新增。')); }
      dishes.forEach(function (dish) { wrap.appendChild(merchantDishCard(dish, categories)); });
    }).catch(function (error) {
      if (!wrap.isConnected || error.obsolete) { return; }
      clear(wrap);
      wrap.appendChild(errorState(error.message || '菜品加载失败', render));
    });
  }

  function textInput(id, label) {
    var field = el('div', 'field');
    var lab = el('label', 'field__label', label);
    lab.setAttribute('for', id);
    var input = el('input', 'field__input');
    input.id = id;
    input.name = id;
    input.type = 'text';
    appendNodes(field, lab, input);
    return {field: field, input: input};
  }

  function dishEditor(dish, categories) {
    var form = el('div', 'form dish-editor');
    var id = function (name) { return dish ? 'edit-dish-' + name + '-' + dish.id : 'dish-' + name; };
    var name = textInput(id('name'), '菜品名称');
    var price = textInput(id('price'), '价格（分，整数）');
    price.input.inputMode = 'numeric';
    var description = textInput(id('description'), '菜品描述');
    var specification = textInput(id('spec'), '规格');
    specification.input.maxLength = 64;
    specification.input.placeholder = '标准份或自定义规格';
    var entries = categories.map(function (category) { return [category.id, category.name]; });
    var hasOriginalCategory = dish && categories.some(function (item) { return item.id === dish.category_id; });
    if (dish && !hasOriginalCategory) { entries.unshift(['', '原分类已停用，请重新选择']); }
    var category = selectField(id('category'), '菜品分类', entries);
    var error = el('p', 'field__error');
    error.setAttribute('role', 'alert');
    error.hidden = true;
    var cancel;
    function restoreDishFields() {
      name.input.value = dish.name || '';
      price.input.value = String(dish.price);
      description.input.value = dish.description || '';
      specification.input.value = dish.spec || 'standard';
      category.input.value = hasOriginalCategory ? String(dish.category_id) : '';
    }
    function clearValidation() {
      error.hidden = true;
      error.textContent = '';
      $all('[aria-invalid]', form).forEach(function (node) { node.removeAttribute('aria-invalid'); });
    }
    if (dish) { restoreDishFields(); }
    function invalid(control, message) {
      error.textContent = message;
      error.hidden = false;
      control.setAttribute('aria-invalid', 'true');
      control.focus();
    }
    function setSaving(busy) {
      save.disabled = busy;
      if (cancel) { cancel.disabled = busy; }
    }
    var save = button(dish ? '保存' : '新增菜品', 'btn--primary', function () {
      if (save.disabled) { return; }
      clearValidation();
      var amount = price.input.value.trim();
      if (!name.input.value.trim()) { invalid(name.input, '请输入菜品名称'); return; }
      if (!/^\d+$/.test(amount) || !Number.isSafeInteger(Number(amount))) { invalid(price.input, '请输入合法价格（分，非负整数）'); return; }
      if (!category.input.value) { invalid(category.input, '请选择启用中的分类'); return; }
      var payload = {name: name.input.value.trim(), price: Number(amount), category_id: Number(category.input.value), description: description.input.value.trim(), spec: specification.input.value.trim() || 'standard'};
      if (!dish) { payload.on_sale = 1; }
      setSaving(true);
      var request = dish ? apiPatch('/merchant/dishes/' + dish.id, payload) : apiPost('/merchant/dishes', payload);
      request.then(function () {
        if (!form.isConnected) { return; }
        showToast(dish ? '菜品已更新' : '菜品已新增', 'info');
        render();
      }).catch(function (err) {
        if (!form.isConnected || err.obsolete) { return; }
        setSaving(false);
        error.hidden = false;
        error.textContent = err.message || '保存失败，请重试';
      });
    });
    appendNodes(form, name.field, price.field, category.field, specification.field, description.field, error, save);
    if (dish) {
      cancel = button('取消编辑', 'btn--secondary', function () {
        if (save.disabled) { return; }
        restoreDishFields();
        clearValidation();
        form.hidden = true;
        var edit = $('#edit-dish-' + dish.id);
        if (edit) { edit.focus(); }
      });
      form.appendChild(cancel);
    }
    return form;
  }

  function merchantDishCard(dish, categories) {
    var card = el('article', 'card dish-card');
    var category = categories.find(function (item) { return item.id === dish.category_id; });
    var tag = category ? category.name : dish.category_name || '分类已停用';
    appendNodes(card, coverBanner(tag + ' ' + dish.name, dish.on_sale ? '在售中' : '已下架', true), el('h2', 'card__title', dish.name), el('p', 'card__desc', tag + ' · ' + specLabel(dish.spec)), el('p', 'card__desc', dish.description || '暂无描述'), el('p', 'price-text', '¥' + formatMoney(dish.price)), el('span', 'badge ' + (dish.on_sale ? 'badge--ok' : 'badge--muted'), dish.on_sale ? '在售中' : '已下架'));
    var editor = dishEditor(dish, categories);
    editor.hidden = true;
    var actions = el('div', 'action-bar');
    var edit = button('编辑', 'btn--secondary', function () {
      editor.hidden = false;
      $('input', editor).focus();
    });
    edit.id = 'edit-dish-' + dish.id;
    var toggle = button(dish.on_sale ? '下架' : '上架', 'btn--secondary', function () {
      runAction(function () { return apiPatch('/merchant/dishes/' + dish.id, {on_sale: dish.on_sale ? 0 : 1}); }, '菜品状态已更新', toggle);
    });
    var remove = button('删除', 'btn--secondary', function () {
      openDialog({title: '删除菜品', message: '确认删除该菜品吗？', confirmText: '确认删除',
        submit: async function () {
          await apiRequest('DELETE', '/merchant/dishes/' + dish.id);
          return function () { showToast('菜品已删除', 'info'); render(); };
        }
      });
    });
    appendNodes(actions, edit, toggle, remove);
    appendNodes(card, actions, editor);
    return card;
  }

  function openAddMerchantDialog(refreshMerchants) {
    closeDialog(true);
    var overlay = $('#modal-root');
    if (!overlay) {
      return;
    }
    clear(overlay);
    overlay.hidden = false;
    dialogState.lastFocus = document.activeElement;

    var dialog = el('div', 'dialog');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'dialog-title');
    var title = el('h2', 'dialog__title', '添加店铺');
    title.id = 'dialog-title';
    dialog.appendChild(title);

    var form = el('div', 'form');

    function addField(id, name, labelText, type) {
      var wrap = el('div', 'field');
      var lab = el('label', 'field__label', labelText);
      lab.setAttribute('for', id);
      var input = el('input', 'field__input');
      input.id = id;
      input.name = name;
      input.type = type || 'text';
      var err = el('p', 'field__error');
      err.id = id + '-error';
      err.hidden = true;
      input.setAttribute('aria-describedby', id + '-error');
      wrap.appendChild(lab);
      wrap.appendChild(input);
      wrap.appendChild(err);
      form.appendChild(wrap);
      return {input: input, error: err};
    }

    function addSelect(id, name, labelText, options, defaultValue) {
      var wrap = el('div', 'field');
      var lab = el('label', 'field__label', labelText);
      lab.setAttribute('for', id);
      var select = el('select', 'field__input');
      select.id = id;
      select.name = name;
      options.forEach(function (opt) {
        var option = el('option', '', opt.label);
        option.value = opt.value;
        if (opt.value === defaultValue) {
          option.selected = true;
        }
        select.appendChild(option);
      });
      var err = el('p', 'field__error');
      err.id = id + '-error';
      err.hidden = true;
      select.setAttribute('aria-describedby', id + '-error');
      wrap.appendChild(lab);
      wrap.appendChild(select);
      wrap.appendChild(err);
      form.appendChild(wrap);
      return {input: select, error: err};
    }

    var storeName = addField('merchant-store-name', 'store_name', '店铺名称', 'text');
    storeName.input.required = true;
    var description = addField('merchant-description', 'description', '店铺描述（选填）', 'text');
    var username = addField('merchant-username', 'username', '登录账号', 'text');
    username.input.required = true;
    username.input.addEventListener('input', function () { setError(username, ''); });
    var password = addField('merchant-password', 'password', '登录密码（至少 6 位）', 'password');
    password.input.required = true;
    var businessStatus = addSelect('merchant-business-status', 'business_status', '营业状态', [
      {value: 'open', label: '营业中（open）'},
      {value: 'closed', label: '已打烊（closed）'}
    ], 'open');
    var reviewStatus = addSelect('merchant-review-status', 'review_status', '审核状态', [
      {value: 'approved', label: '直接通过（approved）'},
      {value: 'pending', label: '待审核（pending）'}
    ], 'approved');

    var formError = el('p', 'field__error');
    formError.id = 'merchant-form-error';
    formError.setAttribute('role', 'alert');
    formError.hidden = true;
    form.appendChild(formError);

    function setError(fieldObj, message) {
      if (message) {
        fieldObj.error.textContent = message;
        fieldObj.error.hidden = false;
        fieldObj.input.classList.add('field__input--invalid');
        fieldObj.input.setAttribute('aria-invalid', 'true');
      } else {
        fieldObj.error.textContent = '';
        fieldObj.error.hidden = true;
        fieldObj.input.classList.remove('field__input--invalid');
        fieldObj.input.removeAttribute('aria-invalid');
      }
    }

    function validate() {
      setError(storeName, '');
      setError(username, '');
      setError(password, '');
      formError.hidden = true;
      formError.textContent = '';
      if (!storeName.input.value.trim()) {
        setError(storeName, '请输入店铺名称');
        storeName.input.focus();
        return false;
      }
      if (!username.input.value.trim()) {
        setError(username, '请输入登录账号');
        username.input.focus();
        return false;
      }
      if (Array.from(password.input.value).length < 6) {
        setError(password, '密码至少 6 位');
        password.input.focus();
        return false;
      }
      return true;
    }

    var actions = el('div', 'dialog__actions');
    var owner = sessionId;
    var page = viewId;
    function currentDialog() {
      return owner === sessionId && page === viewId && dialog.isConnected && !overlay.hidden && overlay.firstElementChild === dialog;
    }
    var cancelBtn = button('取消', 'btn--secondary', function () {
      if (currentDialog()) { closeDialog(); }
    });
    var confirmBtn = button('确认添加', 'btn--primary', function () {
      if (!currentDialog() || confirmBtn.disabled || !validate()) { return; }
      var payload = {
        store_name: storeName.input.value.trim(),
        description: description.input.value.trim(),
        username: username.input.value.trim(),
        password: password.input.value,
        business_status: businessStatus.input.value,
        review_status: reviewStatus.input.value
      };
      confirmBtn.disabled = true;
      var controls = $all('input, select', form);
      controls.forEach(function (control) { control.disabled = true; });
      cancelBtn.focus();
      apiPost('/admin/merchants', payload).then(function () {
        if (owner !== sessionId || page !== viewId) { return; }
        if (currentDialog()) { closeDialog(); }
        refreshMerchants();
        if (overlay.hidden) { showToast('店铺已添加', 'info'); }
      }).catch(function (error) {
        if (!currentDialog() || (error && error.obsolete)) { return; }
        controls.forEach(function (control) { control.disabled = false; });
        confirmBtn.disabled = false;
        if (error && error.status === 409) {
          if (username.input.value.trim() !== payload.username) { return; }
          setError(username, '该登录账号已存在，请更换');
          username.input.focus();
          return;
        }
        var message = (error && error.message) || '添加店铺失败，请稍后重试';
        formError.textContent = message;
        formError.hidden = false;
        showToast(message, 'error');
      });
    });
    appendNodes(actions, cancelBtn, confirmBtn);
    appendNodes(dialog, form, actions);
    dialog.tabIndex = -1;
    overlay.appendChild(dialog);

    overlay.onkeydown = function (event) {
      if (!currentDialog()) { return; }
      if (event.key === 'Escape') {
        event.preventDefault();
        closeDialog();
        return;
      }
      if (event.key === 'Tab') {
        event.preventDefault();
        var focusables = $all('button, input, select, textarea, [href], [tabindex]', dialog).filter(function (node) {
          return node.tabIndex >= 0 && !node.matches(':disabled') && !node.closest('[hidden], [inert]') &&
            node.getClientRects().length > 0 && global.getComputedStyle(node).visibility === 'visible';
        });
        if (!focusables.length) { dialog.focus(); return; }
        var index = focusables.indexOf(document.activeElement);
        if (index < 0) { index = event.shiftKey ? 0 : -1; }
        var direction = event.shiftKey ? -1 : 1;
        focusables[(index + direction + focusables.length) % focusables.length].focus();
      }
    };
    overlay.onclick = function (event) {
      if (event.target === overlay && currentDialog()) { closeDialog(); }
    };
    storeName.input.focus();
  }

  function renderAdminMerchants(main) {
    var head = el('div', 'workspace-head row-between');
    var copy = appendNodes(el('div'), el('span', 'workspace-kicker', '平台运营总览'), el('h1', 'page__title', '商家审核与启停'));
    appendNodes(head, copy, button('+ 添加店铺', 'btn--primary', function () { openAddMerchantDialog(refreshMerchants); }));
    var stats = el('section', 'stack admin-stats');
    stats.id = 'admin-stats';
    stats.setAttribute('aria-label', '平台关键指标');
    var wrap = el('div', 'stack');
    wrap.id = 'admin-merchant-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载商家…'));
    appendNodes(main, head, stats, wrap);
    follow(stats, function () { return apiGet('/admin/stats'); }, function (host, data) {
      var ranking = Array.isArray(data.store_ranking) ? data.store_ranking.slice() : [];
      ranking.sort(function (a, b) { return b.sales_amount - a.sales_amount || b.completed_count - a.completed_count; });
      var completed = ranking.reduce(function (sum, row) { return sum + row.completed_count; }, 0);
      var revenue = ranking.reduce(function (sum, row) { return sum + row.sales_amount; }, 0);
      var metrics = [
        ['已完成订单', data.completed_count !== undefined ? data.completed_count : completed, 'check'],
        ['已完成订单额', '¥' + formatMoney(data.sales_amount !== undefined ? data.sales_amount : revenue), 'orders', 'price']
      ];
      if (data.total_orders !== undefined) { metrics.unshift(['平台订单', data.total_orders, 'orders']); }
      host.appendChild(kpiGrid(metrics));
      var panels = el('div', 'admin-panels');
      var ranks = el('section', 'card ranking-panel');
      ranks.appendChild(sectionTitle('店铺销售额排行'));
      if (!ranking.length) { ranks.appendChild(emptyState('暂无已完成订单数据。')); }
      var maximum = ranking.length ? Math.max(1, ranking[0].sales_amount) : 1;
      ranking.forEach(function (row, index) {
        var line = el('div', 'ranking-row');
        var name = appendNodes(el('div', 'ranking-name'), el('span', 'ranking-index', index + 1), el('strong', '', row.store_name));
        var progress = el('progress', 'ranking-progress');
        progress.max = maximum;
        progress.value = row.sales_amount;
        progress.setAttribute('aria-label', row.store_name + '已完成订单额占榜首比例');
        appendNodes(line, name, el('span', 'card__desc', row.completed_count + ' 单'), el('strong', 'ranking-amount', '¥' + formatMoney(row.sales_amount)), progress);
        ranks.appendChild(line);
      });
      var exceptions = el('section', 'card exception-panel');
      exceptions.appendChild(sectionTitle('异常订单概览'));
      [['取消数量', data.cancelled_count, 'danger'], ['积压待接单', data.pending_count, 'warn']].forEach(function (entry) {
        var line = el('div', 'exception-row');
        appendNodes(line, el('span', 'badge badge--' + entry[2], entry[0]), el('strong', '', entry[1] === undefined ? '—' : entry[1] + ' 单'));
        exceptions.appendChild(line);
      });
      exceptions.appendChild(el('p', 'card__desc', '统计已取消及已支付待接单订单，金额仅计入已完成订单。'));
      appendNodes(panels, ranks, exceptions);
      host.appendChild(panels);
    }, 12000);
    var owner = sessionId;
    var page = viewId;
    var revision = 0;
    var merchantJobs = new Map();

    function active() {
      return owner === sessionId && page === viewId && wrap.isConnected;
    }

    function syncMerchantActions() {
      $all('[data-merchant-id]', wrap).forEach(function (card) {
        var busy = merchantJobs.has(card.dataset.merchantId);
        $all('button', card).forEach(function (control) { control.disabled = busy; });
      });
    }

    async function readMerchants() {
      var data = await apiGet('/admin/merchants');
      if (!Array.isArray(data) && !(data && Array.isArray(data.items))) {
        throw new Error('商家列表响应无效，请刷新重试');
      }
      return normalizeList(data);
    }

    function merchantEnabled(merchant) {
      if (!merchant || [0, 1, false, true].indexOf(merchant.enabled) < 0) {
        throw new Error('无法核对商家启停状态，请刷新后重试');
      }
      return Number(merchant.enabled);
    }

    async function changeMerchant(merchant, payload, message) {
      var key = String(merchant.id);
      if (!active() || merchantJobs.has(key)) { return; }
      var job = {toggle: payload.target_enabled !== undefined, message: message};
      job.target = job.toggle ? payload.target_enabled : (payload.action === 'approve' ? 'approved' : 'rejected');
      merchantJobs.set(key, job);
      syncMerchantActions();
      var sent = false;
      var verified;
      try {
        if (job.toggle) {
          var checkedAt = revision;
          var list = await readMerchants();
          if (!active()) { return; }
          var latest = list.find(function (item) { return String(item.id) === key; });
          if (merchantEnabled(latest) === job.target) {
            if (checkedAt === revision) { verified = list; }
          } else {
            sent = true;
            await apiPost('/admin/merchants/' + merchant.id + '/toggle', {target_enabled: job.target});
          }
        } else {
          sent = true;
          await apiPost('/admin/merchants/' + merchant.id + '/review', payload);
        }
      } catch (error) {
        if (!active() || error.obsolete) { return; }
        if (!sent || (error.status >= 400 && error.status < 500 && error.status !== 408)) {
          merchantJobs.delete(key);
          syncMerchantActions();
          handleApiError(error, refreshMerchants);
          return;
        }
        job.error = error;
      }
      if (!active()) { return; }
      /* 仅允许操作结束后发起的列表读取解除锁定，读取失败时保留锁定供刷新重试。 */
      job.after = revision;
      refreshMerchants(verified);
    }

    function refreshMerchants(verified) {
      if (!active()) { return; }
      var request = ++revision;
      function current() { return active() && request === revision; }
      var loadingList = Array.isArray(verified) ? Promise.resolve(verified) : readMerchants();
      loadingList.then(function (merchants) {
        if (!current()) { return; }
        merchantJobs.forEach(function (job, key) {
          if (job.after === undefined || request <= job.after) { return; }
          var latest = merchants.find(function (item) { return String(item.id) === key; });
          var reached = latest && (job.toggle ? merchantEnabled(latest) : latest.review_status) === job.target;
          merchantJobs.delete(key);
          if (reached) { showToast(job.message, 'info'); }
          else { handleApiError(job.error || new Error('商家状态已变化，请核对后重试'), refreshMerchants); }
        });
        var pending = merchants.filter(function (merchant) { return merchant.review_status === 'pending'; }).length;
        var enabled = merchants.filter(function (merchant) { return Boolean(merchant.enabled); }).length;
        var fragment = document.createDocumentFragment();
        fragment.appendChild(kpiGrid([['商家总数', merchants.length, 'store'], ['待审核', pending, 'clock', 'accent'], ['已启用门店', enabled, 'check']]));
        if (!merchants.length) { fragment.appendChild(emptyState('暂无商家记录。')); }
        merchants.forEach(function (merchant) { fragment.appendChild(adminMerchantCard(merchant, changeMerchant)); });
        var opener = dialogState.lastFocus;
        var openerId = opener && wrap.contains(opener) && opener.id;
        wrap.replaceChildren(fragment);
        syncMerchantActions();
        if (openerId) { dialogState.lastFocus = document.getElementById(openerId) || $('button', head); }
      }).catch(function (error) {
        if (!current() || error.obsolete) { return; }
        var previousError = $('.error-state', wrap);
        if (previousError) { previousError.remove(); }
        var loading = $('.loading-text', wrap);
        if (loading) { loading.remove(); }
        wrap.prepend(errorState(error.message || '商家列表加载失败', refreshMerchants));
      });
    }
    refreshMerchants();
  }

  function adminMerchantCard(merchant, changeMerchant) {
    var card = el('article', 'card');
    card.dataset.merchantId = String(merchant.id);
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
      var approve = button('审核通过', 'btn--primary', function () {
        if (!card.isConnected || approve.disabled) { return; }
        openDialog({
          title: '确认审核通过',
          message: '确认通过商家「' + storeName + '」的入驻审核吗？',
          confirmText: '确认通过',
          onConfirm: function () {
            changeMerchant(merchant, {action: 'approve'}, '审核通过');
          }
        });
      });
      approve.id = 'admin-merchant-approve-' + merchant.id;
      var reject = button('驳回', 'btn--secondary', function () {
        if (!card.isConnected || reject.disabled) { return; }
        openDialog({
          title: '驳回商家',
          message: '驳回须填写理由。',
          inputLabel: '驳回原因',
          confirmText: '提交驳回',
          inputErrorText: '驳回原因不能为空',
          onConfirm: function (reason) {
            changeMerchant(merchant, {action: 'reject', reject_reason: reason}, '已驳回');
          }
        });
      });
      reject.id = 'admin-merchant-reject-' + merchant.id;
      appendNodes(actions, approve, reject);
    }
    var targetEnabled = merchant.enabled ? 0 : 1;
    var toggleLabel = targetEnabled ? '启用' : '停用';
    var toggle = button(toggleLabel, 'btn--secondary', function () {
      if (!card.isConnected || toggle.disabled) { return; }
      openDialog({
        title: '确认' + toggleLabel + '商家',
        message: '确认' + toggleLabel + '商家「' + storeName + '」吗？',
        confirmText: '确认' + toggleLabel,
        onConfirm: function () {
          changeMerchant(merchant, {target_enabled: targetEnabled}, '启停状态已更新');
        }
      });
    });
    toggle.id = 'admin-merchant-toggle-' + merchant.id;
    actions.appendChild(toggle);
    card.appendChild(actions);
    return card;
  }

  function renderAdminCategories(main) {
    main.appendChild(el('h1', 'page__title', '分类维护'));
    var form = el('section', 'card form-card');
    form.appendChild(sectionTitle('新增分类'));
    var nameInput = textInput('category-name', '分类名称');
    form.appendChild(nameInput.field);
    var owner = sessionId;
    var page = viewId;
    var revision = 0;
    /* null 表示正在写入，写入成功后记录当时的列表请求序号。 */
    var pending = new Map();
    var add = button('新增分类', 'btn--primary', function () {
      if (!current() || add.disabled) { return; }
      var submitted = nameInput.input.value;
      var name = submitted.trim();
      if (!name) {
        showToast('分类名称不能为空', 'error');
        return;
      }
      saveCategory(null, {name: name, sort: 0}, '分类已新增', submitted);
    });
    form.appendChild(add);
    var wrap = el('div', 'stack');
    wrap.id = 'admin-category-list';
    wrap.appendChild(el('p', 'loading-text', '正在加载分类…'));
    appendNodes(main, form, wrap);

    function current() {
      return owner === sessionId && page === viewId && wrap.isConnected;
    }

    function syncActions() {
      add.disabled = pending.has(null);
      $all('[data-category-id]', wrap).forEach(function (card) {
        var busy = pending.has(card.dataset.categoryId);
        $all('button', card).forEach(function (control) { control.disabled = busy; });
      });
    }

    async function saveCategory(id, payload, message, submitted) {
      var key = id === null ? null : String(id);
      if (!current() || pending.has(key)) { return; }
      pending.set(key, null);
      syncActions();
      try {
        if (id === null) { await apiPost('/admin/categories', payload); }
        else { await apiPatch('/admin/categories/' + id, payload); }
      } catch (error) {
        pending.delete(key);
        if (!current() || error.obsolete) { return; }
        syncActions();
        handleApiError(error, refreshCategories);
        return;
      }
      if (!current()) { return; }
      pending.set(key, revision);
      if (id === null && nameInput.input.value === submitted) { nameInput.input.value = ''; }
      if (id !== null && payload.enabled === 0) {
        var status = document.getElementById('category-status-' + key);
        var disable = document.getElementById('disable-category-' + key);
        if (status) { status.textContent = '已停用（软停用）'; }
        if (disable) { disable.remove(); }
      }
      showToast(message, 'info');
      await refreshCategories();
    }

    async function refreshCategories() {
      if (!current()) { return; }
      var request = ++revision;
      try {
        var data = await apiGet('/admin/categories');
        if (!current() || request !== revision) { return; }
        if (!Array.isArray(data) && !(data && Array.isArray(data.items))) {
          throw new Error('分类列表响应无效，请刷新重试');
        }
        var categories = normalizeList(data);
        var fragment = document.createDocumentFragment();
        if (!categories.length) { fragment.appendChild(emptyState('暂无分类。')); }
        categories.forEach(function (category) {
          fragment.appendChild(adminCategoryCard(category, saveCategory));
        });
        var opener = dialogState.lastFocus;
        var openerId = opener && wrap.contains(opener) && opener.id;
        wrap.replaceChildren(fragment);
        /* 仅写入成功后发起且已应用的列表读取可以解除对应操作锁。 */
        pending.forEach(function (after, key) {
          if (after !== null && request > after) { pending.delete(key); }
        });
        syncActions();
        if (openerId) { dialogState.lastFocus = document.getElementById(openerId) || nameInput.input; }
      } catch (error) {
        if (!current() || request !== revision || error.obsolete) { return; }
        var previous = $('.error-state, .loading-text', wrap);
        if (previous) { previous.remove(); }
        wrap.prepend(errorState(error.message || '分类加载失败', refreshCategories));
      }
    }
    refreshCategories();
  }

  function adminCategoryCard(category, saveCategory) {
    var card = el('article', 'card');
    card.dataset.categoryId = String(category.id);
    card.appendChild(el('h2', 'card__title', category.name));
    card.appendChild(el('p', 'card__desc', '排序：' + (category.sort || 0)));
    var enabled = Number(category.enabled) === 1 && category.status !== 'disabled';
    var status = el('p', 'card__desc', enabled ? '已启用' : '已停用（软停用）');
    status.id = 'category-status-' + category.id;
    card.appendChild(status);
    var actions = el('div', 'action-bar');
    var edit = button('编辑', 'btn--secondary', function () {
      if (!card.isConnected || edit.disabled) { return; }
      openDialog({
        title: '编辑分类',
        message: '修改分类名称。',
        inputLabel: '分类名称',
        confirmText: '保存',
        inputErrorText: '分类名称不能为空',
        setup: function (dialog, input) {
          input.value = category.name || '';
          input.select();
        },
        onConfirm: function (name) {
          saveCategory(category.id, {name: name}, '分类已更新');
        }
      });
    });
    edit.id = 'edit-category-' + category.id;
    actions.appendChild(edit);
    if (enabled) {
      var disable = button('软停用', 'btn--secondary', function () {
        if (!card.isConnected || disable.disabled) { return; }
        saveCategory(category.id, {enabled: 0}, '分类状态已更新');
      });
      disable.id = 'disable-category-' + category.id;
      actions.appendChild(disable);
    }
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
    stopPolling();
    var page = ++viewId;
    cartPainter = null;
    cartRevision += 1;
    closeDialog(true);
    state.route = parseHash();
    var route = state.route;
    var merchant = route.name.indexOf('merchant-') === 0;
    var admin = route.name.indexOf('admin-') === 0;
    var customer = ['cart', 'orders', 'order'].indexOf(route.name) >= 0;
    var required = merchant ? 'merchant' : admin ? 'admin' : customer ? 'customer' : null;
    var main = $('#main-content');
    clear(main);
    main.className = 'page';
    document.body.dataset.workspace = 'customer';
    renderNav();
    renderAccount();
    if (state.token && !state.user) {
      main.appendChild(el('p', 'loading-text', '正在验证登录状态…'));
      apiGet('/auth/me').then(function (user) {
        if (page !== viewId) { return; }
        if (!user || !user.id || ['customer', 'merchant', 'admin'].indexOf(user.role) < 0) {
          writeSession(null, null);
        } else { state.user = user; }
        render();
      }).catch(function (error) {
        if (page !== viewId || error.obsolete) { return; }
        clear(main);
        main.appendChild(errorState('登录状态验证失败，请重试', render));
        main.appendChild(button('退出登录', 'btn--secondary', function () { writeSession(null, null); navigate('#/stores'); }));
      });
      return;
    }
    if (required && (!state.user || state.user.role !== required)) {
      var denied = el('section', 'card access-message');
      if (!state.user) {
        appendNodes(denied, sectionTitle('请先登录'), el('p', 'card__desc', route.name === 'cart' ? '登录后可查看购物车。' : route.name === 'orders' ? '登录后可查看订单。' : route.name === 'order' ? '登录后可查看订单详情。' : '请登录对应角色的账号。'), button('登录', 'btn--primary', openLoginDialog));
      } else {
        appendNodes(denied, sectionTitle('无权访问此工作区'), el('p', 'card__desc', '当前账号没有访问权限。'));
      }
      denied.appendChild(button('去选店铺', 'btn--secondary', function () { navigate('#/stores'); }));
      main.appendChild(denied);
      return;
    }
    if ((route.name === 'store' && !/^[1-9]\d*$/.test(route.params.storeId || '')) || (route.name === 'order' && !/^[1-9]\d*$/.test(route.params.orderId || ''))) {
      main.appendChild(errorState('页面参数无效', function () { navigate('#/stores'); }));
      return;
    }
    document.body.dataset.workspace = merchant ? 'merchant' : admin ? 'admin' : 'customer';
    main.dataset.page = route.name;
    if (route.name === 'stores') { renderStores(main); }
    else if (route.name === 'store') { renderStore(main, route.params.storeId); }
    else if (route.name === 'cart') { renderCart(main); }
    else if (route.name === 'orders') { renderOrders(main); }
    else if (route.name === 'order') { renderOrderDetail(main, route.params.orderId); }
    else if (route.name === 'merchant-orders') { renderMerchantOrders(main); }
    else if (route.name === 'merchant-dishes') { renderMerchantDishes(main); }
    else if (route.name === 'admin-merchants') { renderAdminMerchants(main); }
    else if (route.name === 'admin-categories') { renderAdminCategories(main); }
    else if (route.name === 'admin-audit') { renderAdminAudit(main); }
    else { renderStores(main); }
  }

  function init() {
    readStorage();
    var logo = $('#brand-link .brand-logo');
    if (logo && !$('svg', logo)) { logo.appendChild(icon('lunchbox', 20)); }
    var topbar = $('#topbar');
    if (topbar && typeof global.ResizeObserver === 'function') {
      var topbarObserver = new global.ResizeObserver(measureTopbar);
      topbarObserver.observe(topbar);
    } else {
      global.addEventListener('resize', measureTopbar);
    }
    var skip = $('.skip-link');
    if (skip) {
      skip.addEventListener('click', function (event) {
        event.preventDefault();
        $('#main-content').focus();
      });
    }
    global.addEventListener('hashchange', function () {
      render();
      global.scrollTo(0, 0);
    });
    global.addEventListener('storage', function (event) {
      if ((event.key === TOKEN_KEY && event.oldValue === state.token && event.newValue !== state.token) || event.key === null) {
        resetSession(null, null);
        render();
      }
    });
    global.addEventListener('pagehide', function () {
      stopPolling();
      viewId += 1;
      cartPainter = null;
      cartRevision += 1;
      closeDialog(true);
    });
    global.addEventListener('pageshow', function (event) {
      if (event.persisted) {
        resetSession(null, null);
        readStorage();
        render();
      }
    });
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
    icon: icon,
    detectFoodTheme: detectFoodTheme,
    buildCoverSvg: buildCoverSvg,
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
