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

  function renderNav() {
    var nav = $('#role-nav');
    clear(nav);
    var links = [];
    links.push({label: '店铺', hash: '#/stores', icon: 'store'});
    if (state.user) {
      links.push({label: '我的订单', hash: '#/orders', icon: 'orders'});
      links.push({label: '购物车', hash: '#/cart', icon: 'cart'});
      if (state.user.role === 'merchant') {
        links.push({label: '商家订单看板', hash: '#/merchant/orders', icon: 'truck'});
        links.push({label: '菜品管理', hash: '#/merchant/dishes', icon: 'dish'});
      }
      if (state.user.role === 'admin') {
        links.push({label: '商家审核', hash: '#/admin/merchants', icon: 'admin'});
        links.push({label: '分类维护', hash: '#/admin/categories', icon: 'category'});
        links.push({label: '审计日志', hash: '#/admin/audit-logs', icon: 'audit'});
      }
    }
    links.forEach(function (item) {
      var a = el('a', 'nav__link');
      a.href = item.hash;
      a.appendChild(icon(item.icon, 16));
      a.appendChild(el('span', '', item.label));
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
      {key: 'all', label: '全部门店', icon: 'store'},
      {key: 'hot-spicy', label: '川湘热辣', icon: 'flame'},
      {key: 'canton', label: '粤式鲜味', icon: 'fish'},
      {key: 'jp-noodle', label: '日料面食', icon: 'bowl'},
      {key: 'light-bakery', label: '轻食烘焙', icon: 'leaf'},
      {key: 'drink-dessert', label: '饮品甜品', icon: 'cup'},
      {key: 'open', label: '营业中', icon: 'clock'}
    ];
    var STORE_CATEGORY_PATTERNS = {
      'hot-spicy': /川|湘|辣|麻|火锅|串/,
      'canton': /粤|广式|港式|潮汕|海鲜|清蒸|烧腊|点心|白切|虾饺/,
      'jp-noodle': /日料|日式|定食|寿司|刺身|面|拉面|粉/,
      'light-bakery': /轻食|沙拉|健康|烘焙|面包|吐司|可颂|麦香/,
      'drink-dessert': /饮品|茶|咖啡|奶茶|甜品|糖水|蛋糕|烘焙|橙光/
    };

    var listWrap = el('div', 'store-list');
    listWrap.id = 'store-list';
    listWrap.appendChild(el('p', 'loading-text', '正在加载店铺…'));

    var allStores = [];
    function renderQuickPills() {
      clear(categoryPills);
      quickCats.forEach(function (cat) {
        var active = activeStoreCategory === cat.key;
        var pill = el('button', 'category-bar__tab' + (active ? ' category-bar__tab--active is-active' : ''));
        pill.type = 'button';
        pill.setAttribute('aria-pressed', active ? 'true' : 'false');
        pill.appendChild(icon(cat.icon, 15));
        pill.appendChild(el('span', '', cat.label));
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
        var haystack = name + ' ' + desc;
        var matchCat = true;
        if (activeStoreCategory === 'open') {
          matchCat = store && store.business_status === 'open';
        } else if (activeStoreCategory !== 'all') {
          var pattern = STORE_CATEGORY_PATTERNS[activeStoreCategory];
          matchCat = pattern ? pattern.test(haystack) : haystack.indexOf(activeStoreCategory) !== -1;
        }
        var matchQ = !q || haystack.toLowerCase().indexOf(q) !== -1;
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
    var searchIcon = icon('search', 18);
    searchIcon.setAttribute('class', 'icon search-bar__icon');
    searchWrap.appendChild(searchIcon);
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
    if (/湘|剁椒|小炒|口味虾|臭豆腐/.test(s)) {
      return { kind: 'hunan', pill: '湘辣鲜香' };
    }
    if (/川|辣|宫保|麻婆|毛血旺|水煮|麻辣|火锅|串串/.test(s)) {
      return { kind: 'spicy', pill: '川香招牌' };
    }
    if (/日料|日式|寿司|刺身|鳗鱼|天妇罗|定食|照烧|樱花|味噌|丼/.test(s)) {
      return { kind: 'japanese', pill: '和风日料' };
    }
    if (/面|粉|拉面|拌面|手工面|馄饨|水饺|饺子/.test(s)) {
      return { kind: 'noodle', pill: '手作面食' };
    }
    if (/轻食|沙拉|藜麦|鸡胸|牛油果|全麦|低卡|青禾|三明治/.test(s)) {
      return { kind: 'light', pill: '轻食健康' };
    }
    if (/烘焙|面包|吐司|可颂|贝果|曲奇|蛋挞|麦香/.test(s)) {
      return { kind: 'bakery', pill: '现烤烘焙' };
    }
    if (/甜品|蛋糕|布丁|提拉米苏|慕斯|双皮奶|杨枝甘露|糖水/.test(s)) {
      return { kind: 'dessert', pill: '甜蜜甜品' };
    }
    if (/饮|茶|汁|水|奶|咖啡|果|豆浆|柠檬|酸梅/.test(s)) {
      return { kind: 'drink', pill: '冰爽饮品' };
    }
    if (/粤|清蒸|老火汤|靓汤|汤|粥|白切|虾饺|点心|烧鹅|叉烧|排骨|豉汁/.test(s)) {
      return { kind: 'canton', pill: '粤式鲜味' };
    }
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
      } else if (status === 'completed' || idx < current) {
        li.classList.add('is-done');
      } else if (idx === current) {
        li.classList.add('is-current');
        li.setAttribute('aria-current', 'step');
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
        {label: '待接单', value: String(grouped.pending_accept.length), cls: 'kpi-card__value--accent', icon: 'clock'},
        {label: '制作 / 配送中', value: String(grouped.accepted.length + grouped.delivering.length), cls: '', icon: 'truck'},
        {label: '已完成', value: String(grouped.completed.length), cls: '', icon: 'check'},
        {label: '完成总额', value: '¥' + formatMoney(revenueCents), cls: 'kpi-card__value--price', icon: 'flame'}
      ].forEach(function (item) {
        var box = el('div', 'kpi-card');
        var kpiIcon = icon(item.icon, 20);
        kpiIcon.setAttribute('class', 'icon kpi-card__icon');
        box.appendChild(kpiIcon);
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

  function openAddMerchantDialog() {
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
      if (password.input.value.length < 6) {
        setError(password, '密码至少 6 位');
        password.input.focus();
        return false;
      }
      return true;
    }

    var actions = el('div', 'dialog__actions');
    actions.appendChild(button('取消', 'btn--secondary', function () {
      closeDialog();
    }));
    var confirmBtn = button('确认添加', 'btn--primary', function () {
      if (!validate()) {
        return;
      }
      var payload = {
        store_name: storeName.input.value.trim(),
        description: description.input.value.trim(),
        username: username.input.value.trim(),
        password: password.input.value,
        business_status: businessStatus.input.value,
        review_status: reviewStatus.input.value
      };
      confirmBtn.disabled = true;
      apiPost('/admin/merchants', payload).then(function () {
        closeDialog();
        showToast('店铺已添加', 'info');
        render();
      }).catch(function (error) {
        confirmBtn.disabled = false;
        if (error && error.status === 409) {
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
    actions.appendChild(confirmBtn);
    dialog.appendChild(form);
    dialog.appendChild(actions);
    overlay.appendChild(dialog);

    overlay.onkeydown = function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeDialog();
        return;
      }
      if (event.key === 'Tab') {
        var focusables = $all('button, input, select, textarea, [href]', dialog);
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
    storeName.input.focus();
  }

  function renderAdminMerchants(main) {
    var headRow = el('div', 'row-between');
    headRow.appendChild(el('h1', 'page__title', '商家审核与启停'));
    headRow.appendChild(button('+ 添加店铺', 'btn--primary', openAddMerchantDialog));
    main.appendChild(headRow);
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
        {label: '商家总数', value: String(merchants.length), cls: '', icon: 'store'},
        {label: '待审核', value: String(pendingCount), cls: 'kpi-card__value--accent', icon: 'clock'},
        {label: '已启用门店', value: String(enabledCount), cls: '', icon: 'check'}
      ].forEach(function (item) {
        var box = el('div', 'kpi-card');
        var kpiIcon = icon(item.icon, 20);
        kpiIcon.setAttribute('class', 'icon kpi-card__icon');
        box.appendChild(kpiIcon);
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
