/* ══════════════════════════════════════════════════════════════════════
   插件：hint —— [[引用]] / #标签 补全
   ─────────────────────────────────────────────────────────────────────
   这正是你说的「引用补全如果是可以支持的，就一样是一个插件去适配
   CodeMirror 的补全功能」：CodeMirror 5 官方有 show-hint addon，
   插件只负责算候选（从页面名表 / 标签表 fuzzy 匹配），
   完全不碰编辑器本身的按键处理。

   触发：在编辑器里输入 `[[` 后自动弹；`space u H` 手动触发。
   ══════════════════════════════════════════════════════════════════════ */
KB.define('hint', (api, opts) => {
  let cm = null;
  let installing = false;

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

  /* 中文输入法「全角标点」模式下按 `[` 得到的是 `［`(U+FF3B) 或 `【`(U+3010)，
   * 按 `]` 得到 `］`/`】`。用户报的原话是「两个中文【也可以打开页面引用」——
   * 在中文输入法里给 [[开始补全几乎是必须的，否则每次都要先切半角。
   *
   * 归一化只用于**判定**：全角↔半角是 1 字符对应 1 字符，下标不会错位，
   * 所以 start / q 的下标可以直接用在实际文本上；替换时 show-hint 从
   * from 到 to 覆盖的正是用户敲下的那几个全角字符，结果同样是正常的
   * `[[名字]]`（因为我们把右括号也一并写进候选 text）。 */
  const FW_MAP = { '\uFF3B': '[', '\u3010': '[', '\uFF3D': ']', '\u3011': ']' };
  function fwNorm(str) {
    return str.replace(/[\uFF3B\u3010\uFF3D\u3011]/g, ch => FW_MAP[ch] || ch);
  }

  /* 找光标前面是不是 [[ 或 #，决定候选类型和替换范围。
   *
   * 只看**光标之前**这一段：closebrackets 插件在输入 `[` 时就把 `[]` 补好了，
   * 打完第二个 `[` 文档里已经是 `[[]]`（光标停在两个 `]` 之间）。
   * 所以「整行里没有 ]]」这种判定永远失败 —— 原来的补全看起来「有时候能弹、
   * 弹出来也没有候选」就是这个原因。 */
  function contextOf(c) {
    const cur = c.getCursor();
    const raw = c.getLine(cur.line).slice(0, cur.ch);
    const before = fwNorm(raw);              // 仅判定用，下标与 raw 一一对应
    const openBracket = before.lastIndexOf('[[');
    if (openBracket >= 0 && before.slice(openBracket + 2).indexOf(']]') === -1) {
      return { kind: 'page', start: openBracket + 2, text: before.slice(openBracket + 2) };
    }
    // #标签：前面不能是 #（那是标题）或字母数字；# 之后只能是标签字符。
    // 原来的判定是 /\s/.test(...) —— 要求 # 后面有空白，等于永远不匹配。
    const m = /(^|[^\p{L}\p{N}_#])#([\p{L}\p{N}_-]*)$/u.exec(before);
    if (m) return { kind: 'tag', start: cur.ch - m[2].length, text: m[2] };
    return null;
  }

  function complete(c) {
    const ctx = contextOf(c);
    if (!ctx) {
      api.ui.toast('把光标放在 [[ 或 # 之后', 'warn');
      return;
    }

    const finish = (list) => {
      // show-hint 依赖编辑器有焦点（widget 用 focus 事件定位），先确保聚焦
      try { if (!c.hasFocus()) c.focus(); } catch (e) {}
      /* show-hint 的官方契约：hint(editor) 返回
       *   { list: [候选…], from: {line,ch}, to: {line,ch} }
       * 选中后 show-hint 自己用 list[i].text 替换 from..to。
       * 所以我们把「补 [[ 的右括号」写进候选的 text，而不是靠回调。 */
      CodeMirror.showHint(c, function () {
        const cur = c.getCursor();
        const before = fwNorm(c.getLine(cur.line).slice(0, cur.ch));
        const q = before.slice(ctx.start);
        // closebrackets 已经把 ]] 补好了：光标后面若已经是 ]]（全角也认），
        // 候选只放名字，否则会变成 [[名字]]]]。
        const alreadyClosed = ctx.kind === 'page' &&
                              fwNorm(c.getLine(cur.line).slice(cur.ch, cur.ch + 2)) === ']]';
        const items = list
          .map(x => ({ text: x, score: matchFuzzy(q, x) }))
          .filter(x => x.score > 0)
          .sort((a, b) => b.score - a.score)
          .slice(0, 40)
          .map(x => ({
            text: (ctx.kind === 'page' && !alreadyClosed) ? x.text + ']]' : x.text,
            displayText: x.text,
          }));
        return {
          list: items,
          from: { line: cur.line, ch: ctx.start },
          to: cur,
        };
      }, { completeSingle: false, alignWithWord: false });
      preferAbove(c);
    };

    if (ctx.kind === 'page') {
      api.data.getNames().then(names => finish(names)).catch(err => api.ui.toast('页面名读取失败：' + err.message, 'error'));
    } else {
      api.data.getTags().then(tags => finish(tags.map(t => (typeof t === 'string' ? t : (t.name || t.tag))))).catch(() => {});
    }
  }

  /* 弹窗与光标之间的间隙 = **一行中文输入法候选窗的高度**。
   *
   * 28px 是按「一行文字 + 少量呼吸」估的，实测偏小：小狼毫（Weasel）的
   * 单行候选窗含边距约 32~34px，28px 时弹窗上边缘会探进候选窗底部一点，
   * 表现为「候选字和链接提示叠在一起」。取 36px 留出余量。
   *
   * 这个值同时决定「上方要留多少才翻上去」（spaceAbove >= hintH + IME_GAP），
   * 所以不宜盲目加大 —— 加太多会让更多场景放弃翻页、改为向下推。 */
  const IME_GAP = 36;

  /* 求出弹窗该落在哪里。返回 {top, above, height}。
   *
   * 三种情形，**判据都是「躲开光标下方那块 IME 区」**：
   *   ① 上方放得下整个弹窗 → 翻到上方（最理想，下方全留给 IME）
   *   ② 上方放不下（光标贴着视口顶，比如在第一行敲 `[[`）→ **往下推开**
   *      到光标下方 IME_GAP 之外，必要时把高度压到剩余空间
   *   ③ 上下都紧（超小屏）→ 仍然下方，但至少不贴着光标
   *
   * 早先这里只有 ①，情形 ② 直接 `return true` 保持原位 —— 于是弹窗
   * 稳稳贴在光标正下方 6px 处，正是输入法候选窗的位置。用户在第一行
   * 敲 `[[` 时（写日记最常见的位置）必然被挡，等于这个功能废了。
   */
  function desiredTop(coords, hintH, vh) {
    const top = coords.top;
    const curBottom = coords.bottom;
    const spaceAbove = Math.round(top - 2);          // 光标上方可用高度（不含间隙）
    const usableAbove = Math.round(spaceAbove - IME_GAP);
    if (usableAbove >= hintH) {
      /* ① 上方完整放得下 —— 最理想：弹窗在上、IME 在下，互不干扰 */
      return { top: Math.max(0, Math.round(top - hintH - IME_GAP)), above: true, height: 0 };
    }
    if (usableAbove >= 48) {
      /* ② 上方放不下整个，但**够压出 3 行左右** —— 压缩后翻上去。
       * 「可选行少」远好过「被 IME 完全挡住」：少可以选择和滚动，
       * 挡住就是看不见。光标在第一行敲 `[[` 时走这条（写日记的常态位置）。 */
      return { top: Math.max(0, Math.round(top - usableAbove - IME_GAP)), above: true,
               height: usableAbove };
    }
    /* ③ 上方几乎没空间（光标贴着视口顶）—— 只能放下面，但一定推开 IME 的高度 */
    const wantTop = Math.round(curBottom + IME_GAP);
    const remain = Math.round(vh - wantTop - 4);
    return { top: wantTop, above: false, height: remain > 60 ? Math.min(hintH, remain) : hintH };
  }

  /* 把补全弹窗翻到光标上方，给输入法候选框腾出下方空间。
   *
   * show-hint 自己有「下方放不下就翻上去」的逻辑，但触发条件是**放不下**。
   * 弹窗只有 ~200px，而光标通常在中上部，下方永远放得下 ——
   * 于是弹窗稳稳地停在光标正下方，正好是中文输入法候选窗的位置。
   * 用户的原话是「小狼毫的候选字框会把页面链接提示给挡住导致无法使用」。
   *
   * 判据不猜「有没有开输入法」（浏览器在组字结束前根本不知道），
   * 而是直接优先使用上方空间：中文写作场景里上方通常是空的，
   * 而下方要留给 IME。上方真的不够（比如光标贴着顶部）才留在下方。
   */
  function preferAbove(c) {
    let tries = 0;
    const place = () => {
      const hints = document.querySelector('.CodeMirror-hints');
      if (!hints) return false;
      // show-hint 里的位置计算可能还没跑完（它在 setTimeout 里算），
      // 太早改会被它后一次赋值覆盖 —— 等它先落到某个 top 上再动手。
      const box = hints.getBoundingClientRect();
      const coords = c.cursorCoords(c.getCursor(), 'window');
      const vh = window.innerHeight;
      const want = desiredTop(coords, box.height, vh);
      if (Math.abs(box.top - want.top) < 2 &&
          hints.classList.contains(want.above ? 'kb-hint-above' : 'kb-hint-below')) {
        return true;                          // 已经在目标位置
      }
      hints.style.top = want.top + 'px';
      /* 高度也要跟着改：上方空间不够时压矮，否则最后几项被裁掉、
       * 用户翻不到。
       *
       * ⚠️ 必须用 `setProperty(..., 'important')`：`hint.css` 里有
       * `.CodeMirror-hints { max-height: 16em !important }`，而带
       * `!important` 的 CSS 声明会**压过普通的 inline style**。第一版
       * 直接写 `style.maxHeight = ...` 完全无效 —— 弹窗仍按 200px 渲染，
       * 压矮后的 top 就把它自己推到光标上方，覆盖住光标和上下文。
       * 表现是「`[[` 补全弹窗盖住了正在写的那一行」。 */
      if (want.height) hints.style.setProperty('max-height', want.height + 'px', 'important');
      else hints.style.removeProperty('max-height');
      hints.classList.toggle('kb-hint-above', want.above);
      hints.classList.toggle('kb-hint-below', !want.above);
      return true;
    };
    /* 弹窗由 show-hint 在**两次** setTimeout 之后才定位（先 append、
     * 再算 overlap）。只等一个 rAF 会抢在它前面，改动被覆盖回去。
     * 所以轮询几次：一旦某个 tick 之后位置稳定在目标值就停。
     */
    const tick = () => {
      tries++;
      if (place() || tries > 12) return;
      setTimeout(tick, 16);
    };
    setTimeout(tick, 16);
  }

  function attach(c) {
    if (!c || c.__kbHint) return;
    c.__kbHint = true;
    installing = true;

    /* 输入 [[ 自动弹（对应 LazyVim 的 cmp 在 markdown 里给链接补全）
     *
     * 只挂 inputRead 是不够的：inputRead 只在文本经由隐藏 textarea 进来时
     * 才触发（输入法组字、粘贴）。直接键入走的是 CodeMirror 的
     * replaceSelection，只会发 change（origin = '+input'）。
     * 结果就是「有时候能弹（用输入法打中文时）、有时候不弹（直接敲 ASCII）」。
     * 两个事件都挂上，并去重。
     */
    function maybeComplete(instance, change) {
      /* origin 不只 `+input`：退格/删除是 `+delete`。原来只认 `+input`，
       * 于是用户报的场景（打了字 → 又删回 `[[`）菜单再也不弹 ——
       * 删掉的是文字，但「光标已回到 [[ 之后」这个事实没变。
       * 撤销/重做（`+undo`/`+redo`）同理，也该重新判定。 */
      if (!change) return;
      const okOrigin = change.origin === '+input' ||
                       change.origin === '+delete' ||
                       change.origin === '+undo' || change.origin === '+redo';
      if (!okOrigin) return;
      const cur = instance.getCursor();
      /* 全角 `［［` / `【【` 也要自动弹（中文输入法常态）。见上面 fwNorm 的说明。 */
      const before = fwNorm(instance.getLine(cur.line).slice(0, cur.ch));
      const wantPopup = before.slice(-2) === '[[' ||
                        /(^|[^\p{L}\p{N}_#])#[\p{L}\p{N}_-]*$/u.test(before);
      if (!wantPopup) return;
      if (instance.__kbHintTimer) clearTimeout(instance.__kbHintTimer);
      instance.__kbHintTimer = setTimeout(() => {
        instance.__kbHintTimer = null;
        // 候选框已经开着：交给 show-hint 自己更新，别重开一个
        if (document.querySelector('.CodeMirror-hints')) return;
        try { complete(instance); } catch (e) {}
      }, 80);
    }

    c.on('change', maybeComplete);      // 直接键入
    c.on('inputRead', maybeComplete);   // 输入法 / 粘贴

    installing = false;
  }

  api.css('plugins/hint.css');

  /* 编辑器一出现就装上（事件由 app.js 在 initCM 后触发）*/
  api.on('editor', (payload) => {
    cm = (payload && payload.cm) || api.cm;
    if (!cm) return;
    attach(cm);
  });

  api.keys([
    { lhs: 'uH', desc: '手动触发 [[ 补全', run: () => { if (api.cm) complete(api.cm); } },
  ]);

  api.command('hint', '手动触发 [[ 补全', () => { if (api.cm) complete(api.cm); else api.ui.toast('编辑器未打开'); });
});
