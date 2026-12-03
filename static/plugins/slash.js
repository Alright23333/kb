/* ══════════════════════════════════════════════════════════════════════
   插件：slash —— Markdown 斜杠菜单（`/h1` `/list` `/code` …）
   ─────────────────────────────────────────────────────────────────────
   kb-issue 里挂的那条：「Markdown 编辑时敲 `/h1` 想出标题。
   现在**原样插入字面 `/h1`**」。

   做法与 hint 插件同源（都用 CodeMirror 的 show-hint addon）：
   插件只算候选、只做替换，不碰编辑器自己的按键处理。

   触发条件比 `[[` 苛刻，因为 `/` 在正文里太常见（路径、除法、日期）：
   · 光标前的 `/` 必须是**行首或前一个字符是空白**
   · 斜杠后面只能是裸词（a-z0-9-），不能有空格
   · 不在围栏代码块里、不在行内反引号里

   全角 `/`（`／` U+FF0F，中文输入法常出）同样认 —— 与 `[[` 的全角处理一致。
   ══════════════════════════════════════════════════════════════════════ */
KB.define('slash', (api, opts) => {
  let cm = null;

  /* text 是插进正文的 Markdown 前缀；caretBack 是插完之后光标往回退几格
   * （`****` 退 2 → 光标在中间，直接打字就是粗体内容）。 */
  const COMMANDS = [
    { cmd: 'h1',    aliases: ['1', 'title'],    label: 'H1 标题',      text: '# ' },
    { cmd: 'h2',    aliases: ['2'],             label: 'H2 标题',      text: '## ' },
    { cmd: 'h3',    aliases: ['3'],             label: 'H3 标题',      text: '### ' },
    { cmd: 'h4',    aliases: ['4'],             label: 'H4 标题',      text: '#### ' },
    { cmd: 'h5',    aliases: ['5'],             label: 'H5 标题',      text: '##### ' },
    { cmd: 'h6',    aliases: ['6'],             label: 'H6 标题',      text: '###### ' },
    { cmd: 'list',  aliases: ['ul', 'bul'],     label: '无序列表',     text: '- ' },
    { cmd: 'num',   aliases: ['ol'],            label: '有序列表',     text: '1. ' },
    { cmd: 'todo',  aliases: ['task'],          label: '待办项',       text: '- [ ] ' },
    { cmd: 'done',  aliases: ['check'],         label: '已完成项',     text: '- [x] ' },
    { cmd: 'quote', aliases: ['q'],             label: '引用块',       text: '> ' },
    { cmd: 'code',  aliases: ['c'],             label: '代码块',       text: '```\n\n```', caretBack: 4 },
    { cmd: 'inline',aliases: ['ic'],            label: '行内代码',     text: '``',   caretBack: 1 },
    { cmd: 'bold',  aliases: ['b'],             label: '加粗',         text: '****', caretBack: 2 },
    { cmd: 'italic',aliases: ['i'],             label: '斜体',         text: '**',   caretBack: 1 },
    { cmd: 'strike',aliases: ['s', 'del'],      label: '删除线',       text: '~~~~', caretBack: 2 },
    { cmd: 'link',  aliases: ['l'],             label: '链接',         text: '[](url)', caretBack: 6 },
    { cmd: 'wiki',  aliases: ['w', 'wl'],       label: '页面引用',     text: '[[]]', caretBack: 2 },
    { cmd: 'table', aliases: ['t'],             label: '表格',         text: '| a | b |\n| --- | --- |\n|  |  |' },
    { cmd: 'hr',    aliases: [],                label: '分隔线',       text: '---' },
    { cmd: 'date',  aliases: ['d'],             label: '今天日期页',   text: null, dynamic: 'date' },
    { cmd: 'math',  aliases: ['m'],             label: '公式块',       text: '$$\n\n$$', caretBack: 3 },
  ];

  function matchFuzzy(q, text) {
    if (!q) return 1;
    const ql = q.toLowerCase(), t = text.toLowerCase();
    const idx = t.indexOf(ql);
    if (idx >= 0) return 1000 - idx;
    let qi = 0, score = 0;
    for (let ti = 0; ti < t.length && qi < ql.length; ti++) {
      if (t[ti] === ql[qi]) { qi++; score++; }
    }
    return qi === ql.length ? score : -1;
  }

  function today() {
    const d = new Date();
    const p = n => (n < 10 ? '0' + n : String(n));
    /* 绝不能用 toISOString() —— UTC 在 UTC+8 的早上 8 点前会把日期退一天。 */
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  }

  /* 光标前是不是「行首或空白 + / + 裸词」。返回 { start, line, q } 或 null。 */
  function contextOf(editor) {
    const c = editor.getCursor();
    if (editor.somethingSelected && editor.somethingSelected()) return null;
    const line = editor.getLine(c.line) || '';
    const before = line.slice(0, c.ch);
    const m = /(^|[ \t])([\/／])([A-Za-z0-9-]*)$/.exec(before);
    if (!m) return null;
    /* 围栏块里不弹 —— 那里 `/h1` 是真的字面内容。 */
    if (/^\s*(```|~~~)/.test(line)) return null;
    /* 行内反引号：数个数，奇数说明在代码里。 */
    if (((before.match(/`/g) || []).length % 2) === 1) return null;
    return { line: c.line, start: c.ch - m[2].length - m[3].length, q: m[3] };
  }

  function buildList(ctx) {
    const scored = [];
    for (const cd of COMMANDS) {
      let best = -1;
      for (const k of [cd.cmd].concat(cd.aliases || [])) {
        const s = matchFuzzy(ctx.q, k);
        if (s > best) best = s;
      }
      if (best >= 0) scored.push({ cd, score: best });
    }
    scored.sort((a, b) => b.score - a.score);
    const from = { line: ctx.line, ch: ctx.start };
    return scored.map(({ cd }) => {
      const text = cd.dynamic === 'date' ? '[[' + today() + ']]' : cd.text;
      return {
        text,
        displayText: cd.cmd + '  —  ' + cd.label,
        /* 自己接管插入：整段替换 `/h1`，再按 caretBack 把光标挪进去。
         * 这一步必须自己做 —— 默认的 replaceRange 会把光标留在末尾，
         * `****` 就变成「光标在右星号后面」，接着打字落到粗体外。 */
        hint(editor, data) {
          editor.replaceRange(text, data.from, data.to, 'complete');
          const back = cd.caretBack || 0;
          if (!back) return;
          /* 多行模板（代码块 / 公式）：光标落在**中间那个空行**的行首 ——
           * 那里正是「开始写内容」的位置。按行算，别按字符往回数：
           * 字符数在带换行的模板上毫无意义（`\`\`\`\n\n\`\`\`` 往回 4 格
           * 会落到最后一行的行首，用户以为光标跑到块外面了）。 */
          const nl = text.indexOf('\n');
          if (nl >= 0) {
            editor.setCursor({ line: data.from.line + text.slice(0, nl).split('\n').length, ch: 0 });
            return;
          }
          const end = { line: data.from.line, ch: data.from.ch + text.length };
          editor.setCursor({ line: end.line, ch: Math.max(data.from.ch, end.ch - back) });
        },
      };
    });
  }

  function closeHints() {
    const el = document.querySelector('.CodeMirror-hints');
    if (el) el.remove();
  }

  function maybeComplete(editor, change) {
    /* 退格也是 `+delete`：删回 `/` 之后菜单必须能重开
     * （`[[` 那条 bug 就是只认 `+input` 造成的）。 */
    if (!change || !/^(?:\+input|\+delete|\+undo|\+redo)$/.test(change.origin)) return;
    if (editor.state.vim && editor.state.vim.insertMode === false) { closeHints(); return; }
    const ctx = contextOf(editor);
    if (!ctx) { closeHints(); return; }
    const list = buildList(ctx);
    if (!list.length) { closeHints(); return; }
    const from = { line: ctx.line, ch: ctx.start };
    const to = editor.getCursor();
    editor.showHint({
      hint: () => ({ from, to, list, closeOnUnfocus: true }),
      completeSingle: false,
    });
  }

  /* 编辑器实例从哪来 —— 这个钩子收到的是 **payload 对象** `{cm}`，
   * 不是 cm 本身（`KB.trigger('editor', { cm: c })`）。
   * 早期版本直接把入参当 cm 用，`editor.on is not a function` 直接把
   * 整个补挂流程打断（控制台里是 `[plugin catch-up] slash editor`）——
   * 表现出来就是「插件装了但不起作用」。 */
  function pickCm(payload) {
    if (!payload) return null;
    if (payload.cm) return payload.cm;
    /* 也容忍直接传 cm 的调用方 */
    if (typeof payload.getCursor === 'function' && typeof payload.on === 'function') return payload;
    return null;
  }

  function wire(editor) {
    if (!editor || typeof editor.on !== 'function') return;
    if (editor.__kbSlashWired) return;
    editor.__kbSlashWired = true;
    editor.on('change', maybeComplete);
  }

  api.on('editor', (payload) => {
    const editor = pickCm(payload);
    if (!editor) return;
    cm = editor;
    wire(editor);
  });

  api.command('slash', 'Markdown 斜杠菜单（/h1 /list /code …）', () => {
    const editor = api.cm || cm;
    if (editor) wire(editor);
    if (!editor) return api.ui.toast('编辑器未打开');
    const ctx = contextOf(editor);
    if (!ctx) return api.ui.toast('光标前要有 /命令（行首或空白之后）');
    const list = buildList(ctx);
    if (!list.length) return api.ui.toast('没有匹配的命令');
    const from = { line: ctx.line, ch: ctx.start };
    editor.showHint({ hint: () => ({ from, to: editor.getCursor(), list }), completeSingle: false });
  });

  /* 懒加载插件是在第一次 `editor` 事件里被拉起来的，而那时 `wire` 还没挂上，
   * 所以必须自己补一次「catch-up」：现在就取当前编辑器挂上。 */
  const live = api.cm;
  if (live) { cm = live; wire(live); }

  return { commands: COMMANDS, complete: (e) => maybeComplete(e, { origin: '+input' }) };
});
