/* 登录模块：Supabase Auth（邮箱+密码），会话存 localStorage。
 * 兼容模式：未登录时不带令牌，store.js 仍用 anon key —— RLS 开启前站点照常读写，
 * RLS 开启后 anon 被服务端拒绝，用户登录后本模块提供 access_token 恢复读写。
 * 不依赖 supabase-js，直接用官方 Auth REST 端点，避免引入外部库。 */
(function () {
  var SB = window.SUPABASE_CONFIG || {};
  var url = String(SB.url || '').replace(/\/+$/, '');
  var anon = SB.key || '';
  var K = 'wealth3.auth.session';

  var sess = null;
  try { sess = JSON.parse(window.localStorage.getItem(K) || 'null'); } catch (e) { sess = null; }

  function persist() {
    try {
      if (sess) window.localStorage.setItem(K, JSON.stringify(sess));
      else window.localStorage.removeItem(K);
    } catch (e) { /* 隐私模式忽略 */ }
  }

  /* 会话里的 expires_at 为绝对秒；旧会话可能是 expires_in，兼容换算一次 */
  function normalize(d) {
    if (!d || !d.access_token) return null;
    if (!d.expires_at && d.expires_in) d.expires_at = Math.floor(Date.now() / 1000) + Number(d.expires_in);
    return d;
  }
  sess = normalize(sess);
  if (sess) persist();

  /* 历史遗留：旧版本退出登录时没清交易缓存。这里在初始化阶段补一刀——
     未登录（含会话已过期）就删掉本机残留的真实交易缓存，避免隐私数据长期滞留。 */
  function hasSession() { return !!(sess && token()); }
  if (!hasSession()) {
    try { window.localStorage.removeItem('wealth3.trades.cache'); } catch (e) {}
  }

  function expired(d) {
    return !!(d && d.expires_at && Date.now() / 1000 >= Number(d.expires_at) - 60);
  }

  /* 2026-11-27 E87：页面开着超过令牌有效期（Supabase 默认 1 小时）后，
     旧的 token() 直接返回空串，store.js 会退回 anon key 写表并被 RLS 拒绝（401）。
     写入前统一走这里：有效令牌直接复用，过期则先用 refresh_token 续期；
     force=true 用于服务端仍判 401 时再强刷一次。并发调用共用一个请求，避免重复续期。 */
  var refreshing = null;
  function refreshSession(force) {
    if (!force && token()) return Promise.resolve(true);
    if (!sess || !sess.refresh_token) return Promise.resolve(false);
    if (refreshing) return refreshing;
    refreshing = postToken({
      grant_type: 'refresh_token',
      refresh_token: sess.refresh_token
    }).then(function (d) {
      sess = d;
      persist();
      return true;
    }).catch(function () {
      signOut();
      return false;
    }).then(function (ok) {
      refreshing = null;
      return ok;
    });
    return refreshing;
  }

  function token() {
    if (!sess || !sess.access_token || expired(sess)) return '';
    return sess.access_token;
  }

  function email() {
    return (sess && sess.user && sess.user.email) || (sess && sess.email) || '';
  }

  function isLogin() { return !!token(); }

  function parseErr(r, d) {
    var code = d && (d.error_code || d.code);
    if (code === 'invalid_credentials') return new Error('邮箱或密码不正确');
    if (code === 'email_not_confirmed') return new Error('邮箱尚未验证，请先在邮箱中完成验证');
    var m = (d && (d.msg || d.message || d.error_description || d.error)) || ('HTTP ' + r.status);
    return new Error(String(m));
  }

  /* E267：移动网络 / 微信内置浏览器里 supabase.co 可能长时间无响应，原先 fetch 无超时，
     点「登录」会一直卡在「登录中…」不出结果。这里加 12s 超时并在网络类错误上重试一次，
     超时/断网给出可操作的中文提示，避免无限转圈。 */
  var TIMEOUT_MS = 12000;

  function fetchTimeout(u, opts, ms) {
    var o = { method: opts.method, headers: opts.headers, body: opts.body };
    var ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    if (ctrl) {
      o.signal = ctrl.signal;
      var p = fetch(u, o);
      var t = setTimeout(function () { ctrl.abort(); }, ms);
      return p.then(function (r) { clearTimeout(t); return r; },
        function (e) { clearTimeout(t); throw e; });
    }
    /* 无 AbortController（旧 webview）：用计时竞速兜底，保证不会无限等待 */
    return Promise.race([fetch(u, o), new Promise(function (_, rej) {
      setTimeout(function () { var e = new Error('timeout'); e.name = 'AbortError'; rej(e); }, ms);
    })]);
  }

  function isNetErr(e) {
    return !!e && (e.name === 'AbortError' || e.name === 'TypeError' ||
      /Failed to fetch|NetworkError|timeout/i.test(e.message || ''));
  }

  function friendlyNetErr() {
    return new Error('无法连接云端服务：当前网络可能受限或超时，请切换网络（WiFi / 移动数据）后重试');
  }

  function postTokenOnce(body) {
    return fetchTimeout(url + '/auth/v1/token?grant_type=' + body.grant_type, {
      method: 'POST',
      headers: { apikey: anon, 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }, TIMEOUT_MS).then(function (r) {
      return r.json().then(function (d) {
        if (!r.ok) throw parseErr(r, d);
        return normalize(d);
      });
    });
  }

  function postToken(body) {
    return postTokenOnce(body).catch(function (e) {
      if (!isNetErr(e)) throw e;
      /* 网络类错误（超时/断连）重试一次；仍失败则换成可操作的中文提示 */
      return postTokenOnce(body).catch(function (e2) { throw isNetErr(e2) ? friendlyNetErr() : e2; });
    });
  }

  function signIn(mail, pw) {
    mail = String(mail || '').trim();
    pw = String(pw || '');
    if (!mail || !pw) return Promise.reject(new Error('请填写邮箱和密码'));
    return postToken({ grant_type: 'password', email: mail, password: pw }).then(function (d) {
      sess = d;
      persist();
      return d;
    });
  }

  function signOut() {
    sess = null;
    persist();
    /* 退出即清除交易数据本地缓存：登录期从 Supabase 拉到的真实明细会写入
       wealth3.trades.cache，若不清，重载后 store.load() 又把缓存渲染出来，
       等于绕过 RLS —— 表现为「按钮已显示登录，却仍看得到全部金额」。 */
    try { window.localStorage.removeItem('wealth3.trades.cache'); } catch (e) {}
  }

  /* 刷新令牌：access 过期但有 refresh_token 时续期，成功后重载页面让 store 用新令牌取数 */
  function tryRefresh() {
    if (!sess || !sess.refresh_token || !expired(sess)) return;
    refreshSession(true).then(function (ok) {
      if (ok) try { window.location.reload(); } catch (e) {}
    });
  }
  tryRefresh();

  window.AUTH = {
    token: token,
    email: email,
    isLogin: isLogin,
    signIn: signIn,
    signOut: signOut,
    refresh: refreshSession,
    forceRefresh: function () { return refreshSession(true); }
  };
  window.dispatchEvent(new Event('auth:ready'));
})();
