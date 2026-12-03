/* ══════════════════════════════════════════════════════════════════════
   插件：palette —— 命令面板（`Ctrl+K`）
   ─────────────────────────────────────────────────────────────────────
   kb-issue 里那条：「命令面板 Ctrl+K | 想做「模糊匹配页名 + 命令」的一个
   浮层。现在只能用 `gf` 和 ex 命令」。

   nvim 那边的对应物是 telescope / fzf-lua：一个键弹出、边打边筛、
   回车执行。这里的候选来自两处：
   · **页面**（`/api/pages/names`）→ 选中后 `navigate('/page/<name>')`
   · **命令**（`:w`、`:wa`、`:bd`…）→ 选中后跑 `runCommand`

   与 Ctrl+K 冲突检查：编辑器里 `Ctrl-K` 在 vim 里是 `<C-k>`（插入模式的
   补全上一项），但那只在 insert 模式有效；我们在**全局** capture 阶段
   拦截，且仅在非文本输入焦点时生效 —— 文本输入框里的 Ctrl+K
   （比如浏览器地址栏习惯）不受影响。

   键盘：↑↓ 移动、Enter 执行、Esc 关闭、Tab 切换「页面/命令」分组。
   ══════════════════════════════════════════════════════════════════════ */
KB.define('palette', (api, opts) => {
  const MAX = (opts && opts.max) || 60;
  let box = null;      // 浮层根
  let input = null;
  let listEl = null;
  let items = [];      // 当前展示的候选项
  let sel = 0;
  let mode = 'all';    // all | page | cmd

  function el(tag, cls, txt) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt !== undefined) e.textContent = txt;
    return e;
  }

  /* 模糊匹配：子串命中优先，其次按顺序分散命中。与 hint 插件同一套打分，
   * 不引入 fzf 那种复杂算法 —— 页面名/命令名都很短，够用了。 */
  function score(q, text) {
    if (!q) return 1;
    const ql = q.toLowerCase(), t = text.toLowerCase();
    const idx = t.indexOf(ql);
    if (idx >= 0) return 1000 - idx;
    let qi = 0, s = 0, streak = 0;
    for (let ti = 0; ti < t.length && qi < ql.length; ti++) {
      if (t[ti] === ql[qi]) { qi++; streak++; s += streak; }
      else streak = 0;
    }
    return qi === ql.length ? s : -1;
  }

  /* 页面名表是**异步**的（`api.data.getNames()` 返回 Promise，内部走
   * `/api/pages/names`）。这里先缓存一份，`open()` 时刷新 —— 否则每次按键
   * 都发一个请求，而且首次打不开候选（Promise 还没落地）。
   *
   * ex 命令表没有公开的访问口，直接用 app.js 里的 `COMMANDS`（`:w`/`:bd`
   * 这些用户最想找的就是它）。拿不到就跳过，不让它把整个面板弄挂。 */
  let nameCache = [];
  let namesLoaded = false;

  async function loadNames() {
    try {
      const fn = (api.data && api.data.getNames) || (window.KB && window.KB.data && window.KB.data.getNames);
      const names = await fn();
      nameCache = Array.isArray(names) ? names : (names && names.names) || [];
      namesLoaded = true;
    } catch (e) { nameCache = []; }
  }

  function collect(q) {
    const out = [];
    if (mode === 'all' || mode === 'page') {
      for (const n of nameCache) {
        const sc = score(q, n);
        if (sc > 0) out.push({ kind: 'page', text: n, desc: '页面', score: sc });
      }
    }
    if (mode === 'all' || mode === 'cmd') {
      const cmds = (window.KB && typeof window.KB.cmds === 'function') ? window.KB.cmds() : [];
      const seen = new Set();
      for (const c of cmds) {
        if (!c || !c.name || seen.has(c.name)) continue;
        seen.add(c.name);
        const sc = Math.max(score(q, c.name), score(q, c.desc || ''));
        if (sc > 0) out.push({ kind: 'cmd', text: c.name, desc: c.desc || '', score: sc });
      }
      const ex = (typeof COMMANDS !== 'undefined' && COMMANDS) ? COMMANDS : [];
      for (const e of ex) {
        const nm = Array.isArray(e) ? e[0] : (e && e.name);
        const ds = Array.isArray(e) ? e[1] : (e && e.desc);
        if (!nm || seen.has(nm)) continue;
        seen.add(nm);
        const sc = score(q, nm);
        if (sc > 0) out.push({ kind: 'ex', text: ':' + nm, desc: ds || '', score: sc });
      }
    }
    out.sort((a, b) => {
      /* 页面与命令混排时，先按分数、再按类别顺序（页面优先 —— 用户按
       * Ctrl+K 多是找页面） */
      if (b.score !== a.score) return b.score - a.score;
      const order = { page: 0, cmd: 1, ex: 2 };
      return order[a.kind] - order[b.kind];
    });
    return out.slice(0, MAX);
  }

  function render(q) {
    items = collect(q);
    sel = 0;
    listEl.textContent = '';
    if (!items.length) {
      listEl.appendChild(el('div', 'kbp-empty', '没有匹配项'));
      return;
    }
    const frag = document.createDocumentFragment();
    items.forEach((it, i) => {
      const row = el('div', 'kbp-row' + (i === 0 ? ' kbp-sel' : ''));
      row.dataset.i = String(i);
      row.appendChild(el('span', 'kbp-kind kbp-kind-' + it.kind, it.kind === 'page' ? '页' : (it.kind === 'cmd' ? '命' : 'ex')));
      row.appendChild(el('span', 'kbp-name', it.text));
      if (it.desc) row.appendChild(el('span', 'kbp-desc', it.desc));
      frag.appendChild(row);
    });
    listEl.appendChild(frag);
  }

  function paintSel() {
    const rows = listEl.querySelectorAll('.kbp-row');
    rows.forEach((r, i) => r.classList.toggle('kbp-sel', i === sel));
    if (rows[sel]) rows[sel].scrollIntoView({ block: 'nearest' });
  }

  function close() {
    if (!box) return;
    box.remove();
    box = null;
    input = null;
    listEl = null;
    /* 恢复背景滚动 —— 浮层打开时锁掉了 */
    document.body.style.overflow = close.prevOverflow || '';
    if (close.prevFocus && close.prevFocus.focus) {
      try { close.prevFocus.focus(); } catch (e) {}
    }
  }

  function run(item) {
    close();
    if (!item) return;
    if (item.kind === 'page') {
      /* 走 navigate —— 任何改变位置的 UI 动作都必须走它，
       * 否则前进/后退与 URL 不同步。
       *
       * ⚠️ `navigate()` 的签名是 `(target, arg)`，**第一个参数是 target 类型**
       * （'page' / 'edit' / 'graph' …），不是完整路径。早先传了
       * `navigate('/page/xxx')`，于是 target 变成 '/page/xxx'，一路掉到
       * `default` 分支当页面名去查 —— 面板关了、页面没跳，用户看到的就是
       * 「按回车什么都没发生」。 */
      if (typeof window.navigate === 'function') window.navigate('page', item.text);
      else location.href = (window.BASE || '') + '/page/' + encodeURIComponent(item.text);
      return;
    }
    if (item.kind === 'ex') {
      if (typeof window.runCommand === 'function') window.runCommand(item.text.slice(1), []);
      return;
    }
    if (typeof window.runCommand === 'function') window.runCommand(item.text, []);
  }

  function open() {
    if (box) { close(); return; }
    /* 在文本输入框里按 Ctrl+K 不下手 —— 那是别人家的快捷键 */
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable)) return;

    close.prevOverflow = document.body.style.overflow;
    close.prevFocus = ae;

    box = el('div', 'kb-palette');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-label', '命令面板');
    const panel = el('div', 'kbp-panel');
    input = el('input', 'kbp-input');
    input.type = 'text';
    input.placeholder = '搜索页面或命令…（Tab 切换分组，Esc 关闭）';
    input.setAttribute('aria-label', '搜索页面或命令');
    panel.appendChild(input);
    const tabs = el('div', 'kbp-tabs');
    [['all', '全部'], ['page', '页面'], ['cmd', '命令']].forEach(([m, label]) => {
      const b = el('button', 'kbp-tab' + (mode === m ? ' kbp-tab-on' : ''), label);
      b.type = 'button';
      b.dataset.mode = m;
      b.addEventListener('click', () => { mode = m; syncTabs(); render(input.value.trim()); });
      tabs.appendChild(b);
    });
    panel.appendChild(tabs);
    listEl = el('div', 'kbp-list');
    panel.appendChild(listEl);
    const foot = el('div', 'kbp-foot', '↑↓ 选择 · Enter 执行 · Tab 切分组 · Esc 关闭');
    panel.appendChild(foot);
    box.appendChild(panel);
    document.body.appendChild(box);
    /* 锁背景滚动 —— 触屏上尤其重要，否则浮层下面的页面会跟着滚 */
    document.body.style.overflow = 'hidden';

    input.addEventListener('input', () => render(input.value.trim()));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (!items.length) return;
        sel = Math.max(0, Math.min(items.length - 1, sel + (e.key === 'ArrowDown' ? 1 : -1)));
        paintSel();
      } else if (e.key === 'Enter') {
        e.preventDefault();
        run(items[sel]);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        close();
      } else if (e.key === 'Tab') {
        e.preventDefault();
        const next = { all: 'page', page: 'cmd', cmd: 'all' }[mode];
        mode = next;
        syncTabs();
        render(input.value.trim());
      }
    });
    /* 点浮层外面关闭 —— 触屏没有 Esc，必须有非键盘出口 */
    box.addEventListener('mousedown', (e) => { if (e.target === box) close(); });
    listEl.addEventListener('click', (e) => {
      const row = e.target.closest('.kbp-row');
      if (!row) return;
      run(items[Number(row.dataset.i)]);
    });

    render('');
    /* 页面名要先拉一次（第一次打开时缓存还是空的）。拿到后重绘 ——
     * 用户此时多半已经开始打字了，所以只在输入框还空着时重绘，
     * 免得把已经筛过的结果冲掉。 */
    loadNames().then(() => {
      if (input && !input.value.trim()) render('');
    });
    setTimeout(() => input && input.focus(), 20);
  }

  function syncTabs() {
    if (!box) return;
    box.querySelectorAll('.kbp-tab').forEach(b => {
      b.classList.toggle('kbp-tab-on', b.dataset.mode === mode);
    });
  }

  api.css('plugins/palette.css');
  api.command('palette', '命令面板（Ctrl+K）', open);
  api.command('Palette', '命令面板（Ctrl+K）', open);

  /* 全局 capture 阶段拦 Ctrl+K：任何地方都能开，但只在非输入框里。
   * （编辑器自己的 keydown 也会经过这里，所以 vim 的 <C-k> 在 insert
   * 模式下要先放行 —— 否则用户想「补全上一项」会弹出一个浮层。） */
  document.addEventListener('keydown', (e) => {
    if (!(e.ctrlKey || e.metaKey)) return;
    if (e.key !== 'k' && e.key !== 'K') return;
    const ae = document.activeElement;
    const inEditor = ae && ae.classList && ae.classList.contains('CodeMirror-input')
      || (ae && ae.closest && ae.closest('.CodeMirror'));
    /* 编辑器里 insert 模式的 <C-k> 是 vim 的补全上翻，放行 */
    const cm = window.cm;
    if (cm && cm.state && cm.state.vim && cm.state.vim.insertMode) return;
    e.preventDefault();
    e.stopPropagation();
    open();
  }, true);

  api.keys([{ lhs: 'uK', desc: '命令面板' }]);
  return { open, close };
});
