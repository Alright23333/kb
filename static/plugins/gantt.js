/* ══════════════════════════════════════════════════════════════════════
   插件：gantt —— 任务甘特图
   ─────────────────────────────────────────────────────────────────────
   这是 lazygit 模式的直接对应物：外部工具（frappe-gantt）负责渲染，
   宿主（KB）负责喂数据并给它一块显示区域。

   和 lazygit 的区别：nvim 里那块区域只能是终端，这里可以是真 DOM，
   所以外加了「任务表本身可点跳转、日期区间可调、导出 mermaid 代码」。

   数据来源：任务页的 parseTasks（每行格式见 app.js 的 parseTaskLine）
     p1 2026-11-20 做某事 due:2026-11-25
   → start = 行首日期，end = due，没有 due 的当期任务按 1 天画
   ══════════════════════════════════════════════════════════════════════ */
KB.define('gantt', (api, opts) => {
  const MODE = (opts && opts.mode) || 'Month';
  let viewEl = null;
  let gantt = null;

  /* 只在 lazily 加载 frappe-gantt 的 css/js，不挂在首屏 */
  function ensureLib() {
    if (window.Gantt) return Promise.resolve();
    return new Promise((resolve, reject) => {
      api.css('vendor/frappe-gantt/frappe-gantt.css');
      const s = document.createElement('script');
      s.src = api.BASE + '/static/vendor/frappe-gantt/frappe-gantt.min.js';
      s.onload = resolve;
      s.onerror = () => reject(new Error('frappe-gantt 加载失败'));
      document.head.appendChild(s);
    });
  }

  /* 任务行 → frappe-gantt 的 task 结构 */
  function toGanttTasks(tasks, pageName) {
    const out = [];
    const today = new Date();
    tasks.forEach((t, i) => {
      const start = t.start || '2026-01-01';
      let end = t.due;
      if (!end) {
        // 无截止 → 起点 + 1 天，视觉上是一条短条
        const d = new Date(start + 'T00:00:00');
        d.setDate(d.getDate() + 1);
        end = d.toISOString().slice(0, 10);
      }
      if (end < start) end = start;
      const pct = t.done ? 100 : (t.due && t.due < today.toISOString().slice(0, 10) ? 0 : 30);
      out.push({
        id: 't' + i,
        name: t.title.slice(0, 60),
        start, end,
        progress: pct,
        pri: t.pri,
        done: t.done,
        sourcePage: pageName,
        /* 拖拽写回要靠这两个字段定位原始行：raw 是原文（用来确认「还是那一行」），
         * lineIndex 是行号（用来定位要改的位置）。只记行号不够 —— 用户拖拽期间
         * 如果页面被别处改过，行号会漂；只记 raw 也不够 —— 两行可能一模一样。 */
        raw: t.raw,
        lineIndex: t.lineIndex,
        hadDue: !!t.due,
        custom_class: 'gantt-' + t.pri + (t.done ? ' gantt-done' : ''),
      });
    });
    return out;
  }

  /* ─────────────────────────────────────────────────────────────
     拖拽写回
     ─────────────────────────────────────────────────────────────
     frappe-gantt 拖完只会改内存里的 task._start/_end，然后调
     options.on_date_change(task, newStart, newEndInclusive)。
     以前这里**没有**接这个回调：用户拖了半天，一刷新条子回到原处，
     磁盘上什么都没变 —— 又是「用户以为存了、其实没存」，和
     guardDirtyNav 只存当前窗口是同一类错误。

     写回策略（必须无损，宁可拒绝也不能写坏）：
       · 先在重新取回的正文里**按原文内容**找到那一行（不是只信行号）
       · 找不到 / 找到多行 / 原文已变 → 报错并放弃，绝不猜
       · 原来有 due:  → 改写起始日期 + due:
       · 原来没 due:  → 只改起始日期；只有当用户把长度撑到超过默认 1 天
                        （= 真的在调时长）时才补一个 due:
     写成功才重画；写失败重画回去（条子不许留在骗人的位置上）。
   */
  /* vendor 给的是 **Date 对象**（不是 'YYYY-MM-DD' 字符串）。
   * 一开始这里按字符串处理，DATE_RE 直接判否 → 每次拖拽都走到
   * 「日期没变，不用保存」，什么都不写。探针 probe_gd3 抓到的就是这个。
   *
   * 注意不能用 toISOString()：那是 UTC，东八区早上 8 点前会退回前一天，
   * 拖一格结果日期少一天。日期在甘特里是「日历日」，必须取本地分量。 */
  function fmtDate(d) {
    if (!d) return null;
    if (typeof d === 'string') return DATE_RE.test(d) ? d : null;
    const y = d.getFullYear(), m = d.getMonth() + 1, day = d.getDate();
    const pad = (n) => (n < 10 ? '0' + n : '' + n);
    return y + '-' + pad(m) + '-' + pad(day);
  }

  function datePlusDays(ymd, n) {
    const d = new Date(ymd + 'T00:00:00');
    d.setDate(d.getDate() + n);
    return d.toISOString().slice(0, 10);
  }
  const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

  /* 把一行任务文本的日期改成 newStart / newDue（newDue == null = 不写 due） */
  function rewriteTaskLine(raw, newStart, newDue) {
    if (!DATE_RE.test(newStart)) return null;
    /* 起始日期 = 行首 p1/p2/1..4 之后的那个日期 */
    const m = raw.match(/^(\s*(?:p[1-4]|\d)\s+)(\d{4}-\d{2}-\d{2})/i);
    if (!m) return null;
    let rest = raw.slice(m[0].length);
    const head = m[1] + newStart;

    const dueNow = rest.match(/^(.*?)(\s+due:(\d{4}-\d{2}-\d{2}))?(\s+rec:\S+)?(\s+done:\d{4}-\d{2}-\d{2})?\s*$/);
    if (!dueNow) return null;
    let body = dueNow[1];
    const rec = dueNow[4] || '';
    const done = dueNow[5] || '';

    if (newDue && DATE_RE.test(newDue)) {
      if (dueNow[2]) {
        /* 原来就有 due: → 原地替换即可（位置不动，diff 最小） */
        return head + body + ' due:' + newDue + rec + done;
      }
      return head + body + ' due:' + newDue + rec + done;
    }
    /* 不写 due：原来有就删掉？—— 不删。删 due 是「取消截止日期」这个独立
     * 动作，拖拽没表达这个意思。这里只可能出现在原本就没有 due 的行上。 */
    if (dueNow[2]) return head + body + dueNow[2] + rec + done;
    return head + body + rec + done;
  }

  async function writeBackDate(task, newStart, newEndInclusive, list, pageName) {
    const hit = list.find(x => String(x.id) === String(task.id));
    if (!hit || !hit.raw) { api.ui.toast('拖拽写回：找不到对应的任务行', 'error'); return false; }

    /* 重新取一次页面：拖拽期间正文可能被别处改过（另一个标签页、MCP、同步） */
    let page;
    try {
      page = await api.data.jfetch(api.API + '/pages/' + encodeURIComponent(pageName));
    } catch (e) {
      api.ui.toast('拖拽写回失败（读不到页面）：' + e.message, 'error');
      return false;
    }
    const lines = String(page.content || '').split('\n');
    let idx = -1;
    if (lines[hit.lineIndex] !== undefined && lines[hit.lineIndex].trim() === hit.raw.trim()) {
      idx = hit.lineIndex;
    } else {
      /* 行号漂了 → 按内容找。**必须唯一**：两行一模一样的时候猜哪一行都是
       * 一半概率写错别人，宁可拒绝。 */
      const same = [];
      for (let i = 0; i < lines.length; i++) if (lines[i].trim() === hit.raw.trim()) same.push(i);
      if (same.length === 1) idx = same[0];
    }
    if (idx < 0 || lines[idx].trim() !== hit.raw.trim()) {
      api.ui.toast('拖拽写回：那一行已经被改动过，这次拖拽没有保存', 'error');
      return false;
    }

    /* 原来没有 due: 的任务，甘特是拿「起点 + 1 天」画的；只有拖长到真的
     * 超过 1 天，才算用户在设定时长，这时才补 due:。否则会把「没有截止
     * 日期」这个事实偷偷改掉。 */
    const startYmd = fmtDate(newStart);
    const endYmd = fmtDate(newEndInclusive);
    if (!startYmd) { api.ui.toast('拖拽写回：拿不到新日期', 'error'); return false; }
    let newDue = endYmd;
    if (!hit.hadDue) {
      newDue = (endYmd && endYmd !== datePlusDays(startYmd, 1)) ? endYmd : null;
    }
    const newLine = rewriteTaskLine(hit.raw, startYmd, newDue);
    if (!newLine) { api.ui.toast('拖拽写回：这一行格式不认识，没有保存', 'error'); return false; }
    if (newLine === hit.raw) { api.ui.toast('日期没变，没有需要保存的改动'); return false; }

    lines[idx] = newLine;
    const content = lines.join('\n');
    try {
      await api.data.jfetch(api.API + '/pages/' + encodeURIComponent(pageName), {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content }),
      });
    } catch (e) {
      api.ui.toast('拖拽写回失败：' + e.message, 'error');
      return false;
    }
    api.data.invalidate();
    /* 写回之后把内存里的 task 也同步成新值，免得同一张图里点一下又跳回去 */
    hit.raw = newLine;
    hit.start = startYmd;
    hit.end = newDue || startYmd;
    api.ui.toast('已写回 ' + pageName + '：' + startYmd + (newDue ? ' → ' + newDue : '（无截止）'));
    return true;
  }

  async function render(arg, token) {
    const view = api.ui.view();
    if (!view) return;
    view.className = '';
    view.innerHTML = `<div class="list-wrap">
      <div class="list-head"><h1>甘特图</h1>
        <span class="count" id="gantt-src"></span>
        <span class="spacer"></span>
        <select id="gantt-mode" class="btn btn-sm">
          <option value="Day">日</option><option value="Week">周</option>
          <option value="Month" selected>月</option>
        </select>
        <button class="btn btn-sm" id="gantt-mermaid">复制 mermaid</button>
      </div>
      <div id="gantt-host" style="padding:1em .8em 3em"></div>
    </div>`;

    const host = document.getElementById('gantt-host');
    host.innerHTML = '<div class="empty">加载中…</div>';

    try {
      const page = await api.data.jfetch(api.API + '/pages/' + encodeURIComponent(api.data.tasks.current()));
      if (!document.getElementById('gantt-host')) return;   // 已经离开这个视图
      const tasks = api.data.tasks.parse(page.content).filter(t => !t.done);
      document.getElementById('gantt-src').textContent = page.name + ' · ' + tasks.length + ' 条未完成';

      if (!tasks.length) {
        host.innerHTML = '<div class="empty">这个任务页里没有可画的任务<br><span class="sl-hint">格式：p1 2026-11-20 做某事 due:2026-11-25</span></div>';
        return;
      }

      await ensureLib();
      host.innerHTML = '';
      const svgWrap = document.createElement('div');
      svgWrap.className = 'gantt-wrap';
      host.appendChild(svgWrap);

      const list = toGanttTasks(tasks, page.name);
      gantt = new window.Gantt(svgWrap, list, {
        view_mode: MODE,
        date_format: 'YYYY-MM-DD',
        language: 'zh',
        bar_height: 24,
        padding: 16,
        on_click: (task) => {
          const name = list.find(x => String(x.id) === String(task.id));
          if (name) api.ui.toast(name.name);
        },
        /* 拖完（松手）才会调到这里 —— vendor 里是 mouseup 时
         * bar.finaldx 非 0 才 date_changed() → trigger_event('date_change')。
         * 第三个参数已经是**含当天的最后一天**（vendor 内部减了 1 秒）。 */
        on_date_change: async (task, newStart, newEnd) => {
          const ok = await writeBackDate(task, newStart, newEnd, list, page.name);
          /* 无论成功失败都重画：成功 → 条子在磁盘上的真实位置；
           * 失败 → 回到磁盘上的位置，不许停在骗人的地方。 */
          /* 重画 = 从磁盘重新读一遍，条子就落在真实位置上。
           * 用户可能已经切走了（视图没了）→ 那时不用重画。 */
          if (document.getElementById('gantt-host')) render(arg, token);
          return ok;
        },
      });

      /* 探针/测试要能拿到实例（只读用途，不影响产品行为） */
      window.__kbGantt = gantt;
      document.getElementById('gantt-mode').addEventListener('change', (e) => {
        if (gantt && gantt.change_view_mode) gantt.change_view_mode(e.target.value);
      });
      document.getElementById('gantt-mermaid').addEventListener('click', () => {
        copyMermaid(list, page.name);
      });
    } catch (e) {
      host.innerHTML = '<div class="empty">读取失败：' + api.ui.escapeHtml(e.message) + '</div>';
    }
  }

  /* 把当前甘特导出成 mermaid gantt 代码块，可直接粘贴到页面里 */
  function copyMermaid(list, pageName) {
    const lines = ['```mermaid', 'gantt', '  dateFormat  YYYY-MM-DD', '  title ' + pageName.replace(/"/g, '') , '  axisFormat  %m-%d'];
    list.forEach((t, i) => {
      const tag = 'task' + i;
      lines.push(`  ${t.name.replace(/[:\n]/g, ' ')} :${tag}, ${t.start}, ${t.end}`);
    });
    lines.push('```');
    const text = lines.join('\n');
    const done = () => api.ui.toast('mermaid 代码已复制到剪贴板');
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallback());
    } else fallback();
    function fallback() {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); done(); } catch (e) { api.ui.toast('复制失败', 'error'); }
      ta.remove();
    }
  }

  api.css('plugins/gantt.css');
  api.view('gantt', render, { desc: '任务甘特图' });
  api.command('gantt', '任务甘特图', () => api.ui.navigate('gantt'));
});
