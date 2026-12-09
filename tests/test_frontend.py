"""前端 e2e 冒烟测试 —— 跑真实浏览器，测的是「键位真的能按出来」。

后端有 test_parse.py / test_refs.py（纯函数、毫秒级），但前端一直是
「改完手动开浏览器看一眼」。这一轮连续修了 7 个交互 bug，其中好几个
（`/` 的 cmd.prefix、`n` 的命中游标、`q` 的关页语义）都是**只有真按
一次键才暴露**的 —— 纯函数测不出来。所以补这个。

跑法：

  # 默认打 http://127.0.0.1:8080（容器直连，无鉴权）
  python3 -m unittest tests.test_frontend -v

  # 想覆盖 nginx 的部署前缀就改成 8081 —— 但那条路现在有 basic auth，
  # 直接打会 ERR_INVALID_AUTH_CREDENTIALS，得自己配 http_credentials：
  KB_E2E_URL=http://127.0.0.1:8081/kb python3 -m unittest tests.test_frontend -v

  断言里的部署前缀一律走 base_path()（从 KB_E2E_URL 推导），
  不硬编码 —— 否则换环境跑的那一半用例会假红。

  # 没有 chromium / 没装 playwright 时自动 skip，不会让 CI 变红
  python3 -m unittest discover -s tests -v

设计约束：
  * 不引 pytest / 不引 fixtures —— 就是 unittest + playwright sync API
  * 断言尽量落在「用户能观察到的结果」（URL、toast 文案、scrollTop、
    光标行名），不测内部变量名，免得改实现就红一片
  * 每个用例自己开新 page（本地存储、缓冲、镜像互不污染）
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 默认直连容器：经 nginx 的 :8081/kb 现在挂了 basic auth，
# 直接打开会 401（ERR_INVALID_AUTH_CREDENTIALS）。
URL = os.environ.get('KB_E2E_URL', 'http://127.0.0.1:8080')
CHROMIUM = os.environ.get('KB_E2E_CHROMIUM', '/usr/sbin/chromium')

try:
    from playwright.sync_api import sync_playwright
except ImportError:                                   # pragma: no cover
    sync_playwright = None

HAVE_BROWSER = bool(sync_playwright) and (
    os.path.exists(CHROMIUM) or bool(os.environ.get('KB_E2E_ALLOW_DOWNLOAD'))
)


def setUpModule():
    if not HAVE_BROWSER:
        raise unittest.SkipTest(
            'e2e: 需要 playwright + chromium（设 KB_E2E_CHROMIUM 指向二进制）'
        )


class Base(unittest.TestCase):
    """每个用例一个干净的 page（同 context 会被 localStorage 串味）。"""

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=CHROMIUM,
            args=['--no-sandbox', '--disable-dev-shm-usage'],
        )

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def setUp(self):
        self.page = self._browser.new_page(viewport={'width': 1280, 'height': 900})
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.on('console', self._on_console)

    # 断网用例里浏览器必然打出「资源加载失败」，这是我们主动 set_offline
    # 造成的，不是代码 bug。只认真正的 JS 异常与其它 error。
    IGNORE_CONSOLE = (
        'ERR_INTERNET_DISCONNECTED', 'ERR_FAILED', 'ERR_CONNECTION',
        'Failed to load resource',
    )

    def _on_console(self, msg):
        if msg.type != 'error':
            return
        text = msg.text
        if any(sig in text for sig in self.IGNORE_CONSOLE):
            return
        self.errors.append('console: ' + text)

    def tearDown(self):
        try:
            self.page.close()
        finally:
            pass
        self.assertEqual(self.errors, [], '有 JS 错误：%s' % self.errors[:3])

    # ── 小工具 ───────────────────────────────────────────────
    def goto(self, path, wait=2200):
        """打开 BASE 下的一个路由并等到渲染稳定。

        不能用 wait_until='networkidle' 之后就断言 —— 页面是
        「先骨架后 API」两段渲染，networkidle 时第二段可能还没跑。
        """
        self.page.goto(URL + path, wait_until='networkidle')
        self.page.wait_for_timeout(wait)

    def blur(self):
        self.page.evaluate('() => document.activeElement && document.activeElement.blur()')

    def key(self, *keys):
        for k in keys:
            self.page.keyboard.press(k)

    def url_path(self):
        """当前页面的路径（**去掉部署前缀**）。

        别用 split('/kb', 1) —— 页面名里带 `kb-` 的（`/page/kb-issue`）
        会被从中间切断，得到 '-issue'，于是断言 '/page/' 找不到而假红。
        踩过一次：`test_j_k_move_cursor_and_enter_opens` 报
        AssertionError: '/page/' not found in '-issue'。
        """
        from urllib.parse import urlparse
        path = urlparse(self.page.url).path
        base = self.base_path()
        if base and path.startswith(base):
            path = path[len(base):]
        return path

    @staticmethod
    def base_path():
        """部署前缀：从 KB_E2E_URL 推导，别再硬编码 /kb/。

        直连 8080 时前缀是空串，经 nginx 的 8081/kb 时是 '/kb' ——
        硬编码任何一个都会让换环境跑的那一半用例假红（踩过）。
        """
        from urllib.parse import urlparse
        p = urlparse(URL).path.rstrip('/')
        return p

    def toast(self):
        return self.page.evaluate(
            '() => (document.getElementById("toast") || {}).textContent || ""'
        )

    def scroll_top(self):
        return self.page.evaluate(
            '() => document.getElementById("view").scrollTop'
        )

    def cursor_row(self):
        return self.page.evaluate('''() => {
          const rows = [...document.querySelectorAll('#view [data-page]')]
            .filter(e => e.dataset.page && e.offsetParent && !e.matches('a.wikilink'));
          const i = rows.findIndex(r => r.classList.contains('kb-cursor'));
          return i < 0 ? null : { i, name: rows[i].dataset.page };
        }''')

    def wk_rows(self):
        return self.page.evaluate('''() => [...document.querySelectorAll('.wk-row')]
          .map(r => ({ k: r.dataset.k,
                       label: (r.querySelector('.wk-label') || {}).textContent || '' }))''')

    def which_key(self, *keys):
        self.blur()
        self.key(' ')
        for k in keys:
            self.page.wait_for_timeout(320)
            self.key(k)
        self.page.wait_for_timeout(320)
        return self.wk_rows()


# ══════════════════════════════════════════════════════════
# 1. leader / which-key
# ══════════════════════════════════════════════════════════

class TestLeader(Base):
    def test_space_opens_which_key_in_reading_view(self):
        self.goto('/page/KB')
        self.blur()
        self.key(' ')
        self.page.wait_for_timeout(500)
        self.assertTrue(self.wk_rows(), 'space 没打开 which-key')

    def test_space_opens_which_key_in_EDITOR(self):
        """回归陷阱：编辑器里 space 曾「开了立刻关」。

        根因是 <space> 在两处被处理（CodeMirror extraKeys 先开、
        文档冒泡再把它当成「leader 后的下一个键」关掉）。
        只测首页不会发现 —— 必须测编辑器 normal 模式。
        """
        self.goto('/edit/KB', wait=2600)
        self.page.locator('.CodeMirror').first.click()
        self.page.wait_for_timeout(300)
        self.key('Escape')
        self.page.wait_for_timeout(300)
        self.key(' ')
        self.page.wait_for_timeout(500)
        self.assertTrue(self.wk_rows(), '编辑器 normal 模式里 space 没打开 which-key')

    def test_which_key_has_no_duplicate_lhs(self):
        self.goto('/page/KB')
        dup = self.page.evaluate('''() => {
          const m = {};
          LEADER_SPEC.forEach(s => m[s.lhs] = (m[s.lhs] || 0) + 1);
          return Object.keys(m).filter(k => m[k] > 1);
        }''')
        self.assertEqual(dup, [], '同一 lhs 有多条定义：%s（会静默互相覆盖）' % dup)

    def test_every_which_key_leaf_has_a_run(self):
        self.goto('/page/KB')
        dead = self.page.evaluate('''() => LEADER_SPEC
          .filter(s => !(s.children) && !s.group && !s.run)
          .map(s => s.lhs)''')
        self.assertEqual(dead, [], '有 desc 没 run 的假条目：%s' % dead)

    def test_space_b_o_is_close_others_not_jump_back(self):
        """曾经 bo 被跳转键覆盖，缓冲组里「关闭其他缓冲」按不出来。"""
        self.goto('/page/KB')
        rows = self.which_key('b')
        labels = {r['k']: r['label'] for r in rows}
        self.assertIn('o', labels)
        self.assertIn('关闭其他', labels['o'], 'space b o 不是「关闭其他缓冲」')
        self.key('o')
        self.page.wait_for_timeout(900)
        self.assertIn('关闭其他缓冲', self.toast())


# ══════════════════════════════════════════════════════════
# 2. 列表光标（vim 的行光标）
# ══════════════════════════════════════════════════════════

class TestListCursor(Base):
    def test_j_k_move_cursor_and_enter_opens(self):
        self.goto('/all', wait=2600)
        self.blur()
        self.key('j')
        self.page.wait_for_timeout(300)
        self.assertIsNotNone(self.cursor_row(), 'j 没选中任何行')
        self.key('j')
        self.page.wait_for_timeout(300)
        self.assertEqual(self.cursor_row()['i'], 1)
        self.key('k')
        self.page.wait_for_timeout(300)
        self.assertEqual(self.cursor_row()['i'], 0)

        self.key('Enter')
        self.page.wait_for_timeout(1600)
        self.assertIn('/page/', self.url_path(), 'Enter 没打开选中行')

    def test_count_prefix_5j(self):
        """计数语义：没有光标时 5j 落到「第 5 行」（索引 4）——
        和按 1 次 j 落到第 1 行（索引 0）是一致的：
        光标初始在「第一行之前」，按 N 次就是往下走 N 行。"""
        self.goto('/all', wait=2600)
        self.blur()
        self.page.keyboard.type('5j')
        self.page.wait_for_timeout(500)
        self.assertEqual(self.cursor_row()['i'], 4, '5j 应该到第 5 行')

        # 已有光标时 3j 就是「往下 3 行」
        self.key('g')
        self.page.wait_for_timeout(300)
        self.page.keyboard.type('3j')
        self.page.wait_for_timeout(500)
        self.assertEqual(self.cursor_row()['i'], 3, '从首行 3j 应到索引 3')

    def test_G_and_g(self):
        self.goto('/all', wait=2600)
        self.blur()
        self.key('G')
        self.page.wait_for_timeout(500)
        total = self.page.evaluate('() => document.querySelectorAll("#view [data-page]").length')
        self.assertEqual(self.cursor_row()['i'], total - 1)
        self.key('g')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.cursor_row()['i'], 0)

    def test_reading_page_scrolls_instead_of_list_cursor(self):
        """正文页底部有反链（也带 data-page），不能被当成列表 ——
        按数量判会把 j/k 变成「在反链之间跳」，正文读不下去。"""
        self.goto('/page/KB')
        self.blur()
        self.key('j')
        self.page.wait_for_timeout(400)
        self.assertGreater(self.scroll_top(), 0, '正文页 j 没滚动')
        self.assertFalse(self.page.evaluate('() => isListView()'))
        self.assertIsNone(self.cursor_row())


# ══════════════════════════════════════════════════════════
# 3. 跳转历史 Ctrl-o / Ctrl-i
# ══════════════════════════════════════════════════════════

class TestJumplist(Base):
    def _click_first_wikilink(self):
        self.page.evaluate(
            '() => { const a = [...document.querySelectorAll("a.wikilink[data-page]")]'
            '.find(x => x.dataset.page && x.dataset.page !== "KB"); a && a.click(); }'
        )
        self.page.wait_for_timeout(1800)

    def test_ctrl_o_goes_back_after_clicking_a_link(self):
        self.goto('/page/KB')
        before = self.url_path()
        self._click_first_wikilink()
        after = self.url_path()
        self.assertNotEqual(before, after, '链接没跳转，测不了 Ctrl-o')

        self.blur()
        self.key('Control+o')
        self.page.wait_for_timeout(1800)
        self.assertEqual(self.url_path(), before, 'Ctrl-o 没回到上一页')

    def test_ctrl_i_goes_forward_again(self):
        self.goto('/page/KB')
        before = self.url_path()
        self._click_first_wikilink()
        after = self.url_path()
        self.blur()
        self.key('Control+o')
        self.page.wait_for_timeout(1600)
        self.key('Control+i')
        self.page.wait_for_timeout(1600)
        self.assertEqual(self.url_path(), after)

    def test_jumplist_records_first_page(self):
        """首屏走的是 dispatch（不经 navigate）；不记它的话清单一开场是空的，
        Ctrl-o 无处可退 —— 这是第一版「按了完全没反应」的原因。"""
        self.goto('/page/KB')
        n = self.page.evaluate('() => state.jumplist.length')
        self.assertGreaterEqual(n, 1, '首屏没进 jumplist')


# ══════════════════════════════════════════════════════════
# 4. 阅读位置记忆
# ══════════════════════════════════════════════════════════

class TestScrollMemo(Base):
    def test_scroll_position_restored_after_coming_back(self):
        self.goto('/page/KB')
        self.page.evaluate('() => document.getElementById("view").scrollTop = 1200')
        self.page.wait_for_timeout(400)
        self.page.evaluate(
            '() => { const a = [...document.querySelectorAll("a.wikilink[data-page]")]'
            '.find(x => x.dataset.page && x.dataset.page !== "KB"); a && a.click(); }'
        )
        self.page.wait_for_timeout(1800)
        self.blur()
        self.key('Control+o')
        self.page.wait_for_timeout(2600)
        self.assertGreater(self.scroll_top(), 800, 'Ctrl-o 回来后位置丢了')

    def test_new_page_starts_at_top(self):
        """没有记忆时必须显式归零 —— innerHTML 换掉不会重置 scrollTop，
        上一页读到 1200 会让新页从 1200 开始。"""
        self.goto('/all', wait=2600)
        self.page.evaluate('() => document.getElementById("view").scrollTop = 900')
        self.page.wait_for_timeout(300)
        self.blur()
        self.key('j')
        self.page.wait_for_timeout(200)
        self.key('Enter')
        self.page.wait_for_timeout(2600)
        self.assertLess(self.scroll_top(), 60, '新页面继承了上一页的滚动位置')


# ══════════════════════════════════════════════════════════
# 5. 页内搜索 / 阅读动作
# ══════════════════════════════════════════════════════════

class TestPageSearch(Base):
    def test_slash_in_page_view_does_page_search_not_global(self):
        self.goto('/page/KB')
        self.blur()
        self.key('/')
        self.page.wait_for_timeout(500)
        self.page.keyboard.type('知识')
        self.page.wait_for_timeout(300)
        self.key('Enter')
        self.page.wait_for_timeout(1200)
        self.assertIn('页内搜索', self.toast(), '正文页 / 没走页内搜索')
        n = self.page.evaluate(
            '() => CSS.highlights.has("kb-hit") ? CSS.highlights.get("kb-hit").size : 0'
        )
        self.assertGreater(n, 0, '没有高亮命中')

    def test_n_advances_to_next_hit(self):
        """回归：第一版靠「命中在不在视口里」判下一个，命中本来就在
        视口内时永远判成第 1 个 —— n 三次都停在第 1 处。"""
        self.goto('/page/KB')
        self.blur()
        self.key('/')
        self.page.wait_for_timeout(500)
        self.page.keyboard.type('知识')
        self.page.wait_for_timeout(300)
        self.key('Enter')
        self.page.wait_for_timeout(1200)
        seen = []
        for _ in range(3):
            self.key('n')
            self.page.wait_for_timeout(600)
            seen.append(self.toast())
        self.assertEqual(len(set(seen)), len(seen), 'n 没有逐个前进：%s' % seen)
        self.assertIn('第 2/', seen[0])

    def test_no_hit_reports_cleanly(self):
        self.goto('/page/KB')
        self.blur()
        self.key('/')
        self.page.wait_for_timeout(500)
        self.page.keyboard.type('zzzznotfound')
        self.page.wait_for_timeout(300)
        self.key('Enter')
        self.page.wait_for_timeout(1000)
        self.assertIn('找不到', self.toast())

    def test_slash_in_list_view_still_global_search(self):
        self.goto('/all', wait=2600)
        self.blur()
        self.key('/')
        self.page.wait_for_timeout(400)
        self.page.keyboard.type('树莓')
        self.page.wait_for_timeout(300)
        self.key('Enter')
        self.page.wait_for_timeout(1600)
        self.assertIn('/search/', self.url_path())

    def test_ctrl_d_half_page(self):
        self.goto('/page/KB')
        self.blur()
        h = self.page.evaluate('() => document.getElementById("view").clientHeight')
        self.key('Control+d')
        self.page.wait_for_timeout(400)
        self.assertAlmostEqual(
            self.scroll_top(), h * 0.5, delta=h * 0.2, msg='Ctrl-d 不是半屏'
        )


# ══════════════════════════════════════════════════════════
# 6. 缓冲（:bd 语义）
# ══════════════════════════════════════════════════════════

class TestBuffer(Base):
    def test_q_closes_the_page_and_switches_away(self):
        """回归：q 只把名字从数组里删掉，正文还在屏幕上 = 关了个寂寞。"""
        self.goto('/page/KB')
        self.page.evaluate('() => navigate("page", "todo")')
        self.page.wait_for_timeout(2000)
        self.assertIn('/page/todo', self.url_path())
        self.blur()
        self.key('q')
        self.page.wait_for_timeout(1900)
        self.assertNotIn('/page/todo', self.url_path(), 'q 之后还留在被关掉的页面')
        self.assertIn('已关闭', self.toast())

    def test_bd_behaves_like_q(self):
        self.goto('/page/KB')
        self.page.evaluate('() => navigate("page", "todo")')
        self.page.wait_for_timeout(2000)
        self.blur()
        self.key(':')
        self.page.wait_for_timeout(300)
        self.page.keyboard.type('bd')
        self.key('Enter')
        self.page.wait_for_timeout(1900)
        self.assertNotIn('/page/todo', self.url_path())


# ══════════════════════════════════════════════════════════
# 7. 编辑器里的 / : ?（dialog.js）
# ══════════════════════════════════════════════════════════

class TestEditorDialog(Base):
    def test_open_dialog_exists(self):
        """模板曾只引 dialog.css 没引 dialog.js → cm.openDialog undefined，
        vim 退化成原生 prompt，pushInput 读 null.length 抛 TypeError。"""
        self.goto('/edit/KB', wait=2600)
        kind = self.page.evaluate('() => typeof window.cm.openDialog')
        self.assertEqual(kind, 'function', 'dialog.js 没加载')

    def test_slash_in_editor_opens_codemirror_dialog(self):
        self.goto('/edit/KB', wait=2600)
        self.page.locator('.CodeMirror').first.click()
        self.page.wait_for_timeout(300)
        self.key('Escape', '/')
        self.page.wait_for_timeout(400)
        visible = self.page.evaluate('''() => {
          const d = document.querySelector('.CodeMirror-dialog');
          return !!d && d.getBoundingClientRect().height > 0;
        }''')
        self.assertTrue(visible, '编辑器里 / 没弹出 CM dialog')
        self.key('Escape')


# ══════════════════════════════════════════════════════════
# 8. 离线（API 数据本地镜像）
# ══════════════════════════════════════════════════════════

class TestOffline(Base):
    def test_cached_page_readable_offline(self):
        self.goto('/page/KB', wait=3000)
        self.page.context.set_offline(True)
        try:
            self.goto('/page/KB', wait=3400)
            text = self.page.evaluate(
                '() => document.getElementById("view").innerText'
            )
            self.assertGreater(len(text), 500, '离线后正文没了')
            self.assertNotIn('读取失败', text)
        finally:
            self.page.context.set_offline(False)

    def test_uncached_page_reads_as_offline_not_as_failure(self):
        self.goto('/page/KB', wait=3000)
        self.page.context.set_offline(True)
        try:
            self.goto('/page/zzz-not-cached-xyz', wait=3400)
            text = self.page.evaluate(
                '() => document.getElementById("view").innerText'
            )
            self.assertIn('离线', text)
        finally:
            self.page.context.set_offline(False)

# ══════════════════════════════════════════════════════════
# 9. 路由表 —— 部署前缀 / 深链接 / vim text object
#
# 这一节的三个 bug 都是「只有在某个具体 URL 或某个具体字符位置上
# 才会出现」的那一类，纯函数测不到：
#
#   ① 访问 /kb/theme 时模板把整段路径当部署前缀，manifest 与 sw.js
#      请求到 /kb/theme/… 被后端回落成 HTML（unsupported MIME type）
#   ② /kb/trash 没有 parseRoute 分支，深链接掉成首页，回收站看不到
#   ③ 编辑器里在空行按 ciw：expandWordUnderCursor 返回 null，
#      vim.js 直接读 null.start 抛 TypeError 把整个 keydown 打断
# ══════════════════════════════════════════════════════════

class TestRoutes(Base):
    def test_base_matches_deployment_prefix(self):
        """theme / health / searches / trash / gantt 都必须算出**正确的** base。

        断言的是 __KB_BASE__ 这个「后端注入的前缀」而不是页面内容 ——
        base 错了会牵连 manifest/sw.js/API 三条路径，但页面本身看起来
        完全正常（静默失效）。原先的模板正则只认识 9 个内置词，
        上面五个全部算错。

        期望值不能写死 '/kb'：直连 8080 时前缀是空串，经 nginx 的
        8081/kb 时才是 '/kb'。写死任何一边都会让另一半环境假红。
        """
        want = self.base_path()
        for path in ('/theme', '/health', '/searches', '/trash', '/gantt'):
            self.page.goto(URL + path, wait_until='domcontentloaded')
            self.page.wait_for_timeout(1800)
            base = self.page.evaluate('() => window.__KB_BASE__')
            self.assertEqual(base, want, '%s 的部署前缀算错：%r' % (path, base))

    def test_deep_link_health_opens_panel(self):
        """/kb/health 直接打开体检面板，不是一张空白首页。"""
        self.goto('/health', 3000)
        visible = self.page.evaluate(
            '() => {'
            '  const el = document.getElementById("kb-health");'
            '  if (!el) return false;'
            '  const cs = getComputedStyle(el);'
            '  const r = el.getBoundingClientRect();'
            '  return cs.display !== "none" && r.width > 0;'
            '}'
        )
        self.assertTrue(visible, '/kb/health 没打开体检面板')

    def test_deep_link_searches_opens_panel(self):
        """/kb/searches 直接打开常用搜索面板。"""
        self.goto('/searches', 3000)
        visible = self.page.evaluate(
            '() => {'
            '  const el = document.getElementById("kb-saved-search");'
            '  if (!el) return false;'
            '  const cs = getComputedStyle(el);'
            '  const r = el.getBoundingClientRect();'
            '  return cs.display !== "none" && r.width > 0;'
            '}'
        )
        self.assertTrue(visible, '/kb/searches 没打开常用搜索面板')

    def test_deep_link_trash_opens_overlay(self):
        """/kb/trash 要真的弹出回收站（之前没有 parseRoute 分支，掉成首页）。"""
        self.goto('/trash', 3000)
        opened = self.page.evaluate(
            '() => !!document.querySelector("#ov-trash.overlay.open")'
        )
        self.assertTrue(opened, '/kb/trash 没有打开回收站')

    def test_theme_route_does_not_flip_scheme(self):
        """/kb/theme 只是旧链接兜底，不能每次打开都翻转配色。

        原先 dispatch 里写的是 `case 'theme': toggleTheme()`，而 base 修好
        之后这个分支真的会被走到 —— 同一个 URL 刷两次颜色不一样。
        """
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1800)
        first = self.page.evaluate(
            '() => document.documentElement.getAttribute("data-scheme")'
        )
        for _ in range(2):
            self.page.goto(URL + '/theme', wait_until='domcontentloaded')
            self.page.wait_for_timeout(1600)
        after = self.page.evaluate(
            '() => document.documentElement.getAttribute("data-scheme")'
        )
        self.assertEqual(first, after, '/kb/theme 把配色翻掉了')


class TestVimTextObjects(Base):
    """编辑器里在「找不到文本对象」的位置按 text object 不该抛异常。"""

    def _editor(self, wait=2600):
        self.page.goto(URL + '/edit/KB', wait_until='networkidle')
        self.page.wait_for_timeout(wait)
        self.page.click('.CodeMirror')
        self.page.wait_for_timeout(300)

    def test_ciw_on_empty_line_is_noop(self):
        """空行上按 ciw：vim 里什么也不做；这里必须不抛异常且按键流还活着。

        原先 vim.js 在没有文本对象可选的字符上直接 return null，
        但末尾两行无条件读 tmp.start → TypeError，整个 keydown 被打断，
        之后所有按键都进不了编辑器。
        """
        self._editor()
        self.page.evaluate(
            '() => {'
            '  const c = document.querySelector(".CodeMirror").CodeMirror;'
            '  let empty = -1;'
            '  for (let i = 0; i < c.lineCount(); i++) {'
            '    if (c.getLine(i).trim() === "") { empty = i; break; }'
            '  }'
            '  c.focus(); c.setCursor({line: empty < 0 ? 0 : empty, ch: 0});'
            '}'
        )
        self.page.wait_for_timeout(200)
        for k in ('c', 'i', 'w'):
            self.page.keyboard.type(k)
            self.page.wait_for_timeout(120)
        self.page.wait_for_timeout(300)
        line_before = self.page.evaluate(
            '() => document.querySelector(".CodeMirror").CodeMirror.getCursor().line'
        )
        self.page.keyboard.type('j')
        self.page.wait_for_timeout(300)
        line_after = self.page.evaluate(
            '() => document.querySelector(".CodeMirror").CodeMirror.getCursor().line'
        )
        self.assertNotEqual(line_before, line_after, '空行 ciw 之后按键流断了')
        self.assertEqual(self.errors, [], 'ciw 在空行抛了异常：%s' % self.errors[:2])

    def test_ciw_on_word_still_works(self):
        """修完空行 bug，正常位置上的 ciw 必须仍然生效（别过度修）。"""
        self._editor()
        self.page.evaluate(
            '() => {'
            '  const c = document.querySelector(".CodeMirror").CodeMirror;'
            '  let line = 0;'
            '  for (let i = 0; i < c.lineCount(); i++) {'
            '    if (c.getLine(i).trim().length > 3) { line = i; break; }'
            '  }'
            '  c.focus(); c.setCursor({line: line, ch: 1});'
            '}'
        )
        self.page.wait_for_timeout(200)
        before = self.page.evaluate(
            '() => document.querySelector(".CodeMirror").CodeMirror.getValue()'
        )
        for k in ('c', 'i', 'w'):
            self.page.keyboard.type(k)
            self.page.wait_for_timeout(120)
        self.page.keyboard.type('ZZ')
        self.page.wait_for_timeout(150)
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        after = self.page.evaluate(
            '() => document.querySelector(".CodeMirror").CodeMirror.getValue()'
        )
        self.assertNotEqual(before, after, '正常位置上 ciw 失效了')


# ══════════════════════════════════════════════════════════
# 10. 编辑器 ex 命令 —— vim 的逃生出口
#
# `:q!` 是最常用的「改坏了想退出」的动作。原先 :q 与 :q! 行为完全一样
# （都只弹一句「有未保存改动」），用户根本退不出去。
#
# 注意：这一节的用例会**真的写库**（:wa 就是保存），所以每条都用
# 自己的临时页（__e2e-excmd-*），跑完立刻 DELETE 掉，
# 绝不碰任何真实笔记 —— 早前版本的用例直接改了 KB 页，写脏了生产数据。
# ══════════════════════════════════════════════════════════

class TestEditorExCommands(Base):
    """编辑器里 :q / :q! / :wa / :bd 的语义必须与 vim 一致。"""

    PAGE = '__e2e-excmd-scratch'

    def setUp(self):
        super().setUp()
        # 必须先落到应用里，页面才有 __KB_BASE__ 与同源 origin
        # （about:blank 上 fetch('/api/...') 会拼成 undefined/api/...）。
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        self.api('POST', '/pages', {'name': self.PAGE, 'content': 'line one\n'})

    def tearDown(self):
        # 页面和**版本快照**都要删 —— 只删页面的话，page_versions 里会留下
        # 一条「没有对应页面的孤儿页名」，它会出现在回收站里（每跑一次 e2e
        # 就多 10 条）。这是本条用例自己抓到的残留（跑完 3 轮后回收站里
        # 出现 __e2e-excmd-scratch 10 条版本）。
        try:
            self.api('DELETE', '/pages/' + self.PAGE)
            self.api('DELETE', '/pages/' + self.PAGE + '/versions')
        except Exception:
            pass
        super().tearDown()

    def api(self, method, path, body=None):
        """直接用页面自己的 fetch 打 API，省得再引 requests。"""
        js = """async ([method, path, body]) => {
          const opts = {method, headers: {'Content-Type': 'application/json'}};
          if (body) opts.body = JSON.stringify(body);
          const r = await fetch(window.__KB_BASE__ + '/api' + path, opts);
          return {status: r.status, text: (await r.text()).slice(0, 120)};
        }"""
        return self.page.evaluate(js, [method, path, body])

    def _dirty_editor(self, wait=2600):
        """打开临时页并制造一处未保存改动。"""
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(wait)
        self.page.evaluate(
            '() => { const c = document.querySelector(".CodeMirror").CodeMirror;'
            ' c.focus(); c.setCursor({line: 0, ch: 0}); }'
        )
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.wait_for_timeout(180)
        self.page.keyboard.type('QQ')
        self.page.wait_for_timeout(180)
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)

    def _ex(self, cmd):
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(300)
        self.page.keyboard.type(cmd)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(900)

    def _state(self):
        return self.page.evaluate(
            '() => ({ editing: !!window.state.editing,'
            '  toast: (document.getElementById("toast").innerText || "").trim(),'
            '  msg: ((document.querySelector(".cm-vim-message") || {}).innerText || "").trim() })'
        )

    def test_q_refuses_with_dirty_buffer(self):
        """:q 有改动时拒绝退出并提示 :q! —— 这是 vim 的 E37。"""
        self._dirty_editor()
        self._ex('q')
        st = self._state()
        self.assertTrue(st['editing'], ':q 在脏缓冲上不该退出')
        self.assertIn('未保存', st['toast'])

    def test_q_bang_discards_and_exits(self):
        """:q! 必须真的丢弃并退出（原先与 :q 无差别，是个死路）。"""
        self._dirty_editor()
        self._ex('q!')
        st = self._state()
        self.assertFalse(st['editing'], ':q! 没有退出编辑器')

    def test_wa_saves_without_exiting(self):
        """:wa（单缓冲时 == :w）保存但不退出。原先报 Not an editor command。"""
        self._dirty_editor()
        self._ex('wa')
        st = self._state()
        self.assertTrue(st['editing'], ':wa 不该退出编辑器')
        self.assertNotIn('Not an editor command', st['msg'])
        # 真落盘了没有
        saved = self.page.evaluate(
            """async (name) => {
              const r = await fetch(window.__KB_BASE__ + '/api/pages/' + name);
              const j = await r.json();
              return j.content || '';
            }""", self.PAGE
        )
        self.assertTrue(saved.startswith('QQ'), ':wa 没有真的保存：%r' % saved[:20])

    def test_bd_is_known_command(self):
        """:bd 必须被识别（原先报 Not an editor command）。"""
        self._dirty_editor()
        self._ex('bd')
        st = self._state()
        self.assertNotIn('Not an editor command', st['msg'])

# ══════════════════════════════════════════════════════════
# 11. 编辑器 gf 与行操作（:t / :m）—— nvim 的日常动作
#
# 两组都不落盘（gf 是导航，:t/:m 只改内存缓冲），
# 但为了不碰真实笔记，仍然用临时页 + 跑完删。
#
# 注意：这里所有 JS 都是**不含换行的单行字符串**。早先把带真实换行的
# Python 三引号字符串直接塞进 page.evaluate，JS 侧拿到的是一个字面里
# 带 U+000A 的字符串 —— 报 "Invalid or unexpected token"，7 条全挂。
# 换行一律用 String.fromCharCode(10) 或传参拼，别写 "\n"。
# ══════════════════════════════════════════════════════════

class TestEditorGfAndLineOps(Base):
    PAGE = '__e2e-lines-scratch'

    # 建临时页：内容在 Python 侧用 chr(10) 拼好，JS 只负责发请求
    CREATE_JS = (
        'async ([name, content]) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )

    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )

    OPEN_JS = (
        '(line) => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  c.focus(); c.setCursor({line: line, ch: 0}); }'
    )

    CM_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  return {len: c.getValue().length, n: c.lineCount(),'
        '          cur: c.getCursor().line,'
        '          lines: c.getValue().split(String.fromCharCode(10))}; }'
    )

    CURSOR_ON_LINK_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  const t = c.getLine(2);'
        '  c.setCursor({line: 2, ch: t.indexOf("[[")}); }'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        body = 'L0 first\nL1 second\nL2 third [[KB]]\nL3 fourth\n'
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, body])
        if st not in (200, 201):
            raise RuntimeError('建临时页失败: %s' % st)

    def tearDown(self):
        try:
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        except Exception:
            pass
        super().tearDown()

    def _open(self, line=1):
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2600)
        self.page.evaluate(self.OPEN_JS, line)
        self.page.wait_for_timeout(250)

    def _cm(self):
        return self.page.evaluate(self.CM_JS)

    def _ex(self, cmd):
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(280)
        self.page.keyboard.type(cmd)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(800)

    def _msg(self):
        return self.page.evaluate(
            '() => ((document.querySelector(".cm-vim-message") || {}).innerText || "").trim()'
        )

    def _gf(self):
        """g 与 f 必须分两次按：press('gf') 在 CodeMirror 的 vim 里算一个键。"""
        self.page.keyboard.type('g')
        self.page.wait_for_timeout(180)
        self.page.keyboard.type('f')

    # ── gf ──────────────────────────────────────────────
    def test_gf_opens_wikilink_under_cursor(self):
        """nvim 的 gf = 打开光标下的文件；这里「文件」就是 [[页面名]]。"""
        self._open(2)
        self.page.evaluate(self.CURSOR_ON_LINK_JS)
        self.page.wait_for_timeout(200)
        self._gf()
        self.page.wait_for_timeout(1200)
        st = self.page.evaluate('() => ({path: location.pathname, editing: !!window.state.editing})')
        self.assertTrue(st['path'].endswith('/page/KB'), 'gf 没跳到链接目标，停在 %s' % st['path'])
        self.assertFalse(st['editing'], 'gf 之后仍停在编辑态')

    def test_gf_without_link_reports(self):
        """光标不在链接上时要给提示，不能静默。"""
        self._open(0)
        self.page.evaluate('() => { const c = document.querySelector(".CodeMirror").CodeMirror; c.setCursor({line:0,ch:0}); }')
        self.page.wait_for_timeout(200)
        self._gf()
        self.page.wait_for_timeout(700)
        toast = self.page.evaluate('() => (document.getElementById("toast").innerText || "").trim()')
        self.assertIn('链接', toast)

    # ── :t（复制行）─────────────────────────────────────
    def test_t_dot_duplicates_current_line(self):
        """:t. 复制当前行到下一行 —— 行数 +1、原行内容重复一次。"""
        self._open(1)
        pre = self._cm()
        self._ex('t.')
        post = self._cm()
        self.assertEqual(post['n'], pre['n'] + 1, ':t. 行数没变')
        self.assertEqual(post['lines'][1], pre['lines'][1])
        self.assertEqual(post['lines'][2], pre['lines'][1], ':t. 没把 L1 复制到下一行')

    def test_t_zero_copies_to_top(self):
        """:t0 复制到文首。此前被 vim 的 ex 命令名正则吞成 "t0" 报未识别。"""
        self._open(2)
        pre = self._cm()
        self._ex('t0')
        post = self._cm()
        self.assertEqual(post['n'], pre['n'] + 1)
        self.assertEqual(post['lines'][0], pre['lines'][2], ':t0 没复制到第一行')
        self.assertEqual(post['cur'], 0, ':t0 之后光标不在第一行')
        self.assertNotIn('Not an editor command', self._msg())

    def test_t_dollar_copies_to_end(self):
        """:t$ 复制到文末，且**不能多出一个空行**（越界插入的老坑）。"""
        self._open(2)
        pre = self._cm()
        self._ex('t$')
        post = self._cm()
        self.assertEqual(post['n'], pre['n'] + 1)
        self.assertEqual(post['lines'][-1], pre['lines'][2], ':t$ 末行内容不对')
        self.assertEqual(post['lines'][-2], pre['lines'][-1], ':t$ 末尾多了空行')

    # ── :m（移动行）─────────────────────────────────────
    def test_m_plus_one_swaps_with_next_line(self):
        """:m+1 与下一行互换 —— 行数不变、内容互换。"""
        self._open(1)
        pre = self._cm()
        self._ex('m+1')
        post = self._cm()
        self.assertEqual(post['n'], pre['n'], ':m+1 行数变了')
        self.assertEqual(post['lines'][1], pre['lines'][2], ':m+1 没把 L1 下移')
        self.assertEqual(post['lines'][2], pre['lines'][1], ':m+1 没把 L2 上移')

    def test_m_zero_moves_to_top(self):
        """:m0 移到文首，行数不变。"""
        self._open(2)
        pre = self._cm()
        self._ex('m0')
        post = self._cm()
        self.assertEqual(post['n'], pre['n'])
        self.assertEqual(post['lines'][0], pre['lines'][2], ':m0 没移到第一行')
        self.assertEqual(post['cur'], 0)
        self.assertNotIn('Not an editor command', self._msg())

# ══════════════════════════════════════════════════════════
# 12. `:e!` 与缓冲/撤销一族 ex 别名
#
# `:e!` 曾经把 `!` 当成文件名，去打开一个叫「!」的页面 —— 404 之后
# openEditor 拿到空内容，**缓冲区被清空**，2172 字的正文变 0 字。
# 这是在探测「哪些 ex 命令没实现」时发现的：探测脚本以为是「未知命令」，
# 实际是**静默清空编辑器**，比未实现危险得多。
#
# 一组是 :e! 的两条路径（干净重读 / 脏缓冲丢弃改动重读），
# 一组是「runCommand 里早有实现、只是没在 ex 层注册名字」的别名。
# 都不落盘。
# ══════════════════════════════════════════════════════════

class TestEditorEditAndAliases(Base):
    PAGE = '__e2e-exalias-scratch'
    BODY = 'A first\nB second\nC third\n'

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )
    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )
    CM_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  return {len: c.getValue().length, n: c.lineCount(),'
        '          head: c.getValue().slice(0, 8),'
        '          msg: ((document.querySelector(".cm-vim-message") || {}).innerText || "").trim(),'
        '          toast: (document.getElementById("toast").innerText || "").trim()}; }'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, self.BODY])
        if st not in (200, 201):
            raise RuntimeError('建临时页失败: %s' % st)

    def tearDown(self):
        try:
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        except Exception:
            pass
        super().tearDown()

    def _open(self):
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2600)
        self.page.evaluate('() => { const c = document.querySelector(".CodeMirror").CodeMirror; c.focus(); c.setCursor({line:0,ch:0}); }')
        self.page.wait_for_timeout(200)

    def _ex(self, cmd):
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(260)
        self.page.keyboard.type(cmd)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(900)

    def _st(self):
        return self.page.evaluate(self.CM_JS)

    # ── :e! ─────────────────────────────────────────
    def test_e_bang_reloads_without_clearing_buffer(self):
        """:e! 必须重读当前文件，**不能把缓冲清成 0 字**（曾经的静默清空）。"""
        self._open()
        pre = self._st()
        self.assertTrue(pre['len'] > 0, '打开就先失败了')
        self._ex('e!')
        post = self._st()
        self.assertEqual(post['len'], pre['len'], ':e! 之后长度变了：%d → %d' % (pre['len'], post['len']))
        self.assertEqual(post['n'], pre['n'], ':e! 之后行数变了')
        self.assertEqual(post['head'], self.BODY[:8], ':e! 之后内容不是原文件')
        self.assertNotIn('Not an editor command', post['msg'])

    def test_e_bang_discards_dirty_and_rereads(self):
        """:e! 在脏缓冲上 = 丢弃改动 + 重读（nvim 语义）。"""
        self._open()
        base = self._st()
        self.page.keyboard.type('i')
        self.page.wait_for_timeout(150)
        self.page.keyboard.type('ZZZ')
        self.page.wait_for_timeout(150)
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        dirty = self._st()
        self.assertEqual(dirty['len'], base['len'] + 3, '没打进去')
        self._ex('e!')
        post = self._st()
        self.assertEqual(post['len'], base['len'], ':e! 没丢掉那 3 个字符')
        self.assertEqual(post['head'], self.BODY[:8], ':e! 没重读原文件')

    # ── 别名 ────────────────────────────────────────
    def test_buffer_aliases_recognized(self):
        """:bn/:bp/:ls/:only 都已在 runCommand 里实现，缺的只是 ex 层的名字。"""
        self._open()
        for cmd, must_in_toast in [('ls', '缓冲'), ('only', '缓冲'), ('bn', ''), ('bp', '')]:
            self._ex(cmd)
            st = self._st()
            self.assertNotIn('Not an editor command', st['msg'], ':%s 仍报未知命令' % cmd)
            if must_in_toast:
                self.assertIn(must_in_toast, st['toast'], ':%s 没有真正执行' % cmd)

    def test_update_semantics(self):
        """:up / :update = 有改动才写，没改动时明确说「没有改动」。"""
        self._open()
        self._ex('up')
        st = self._st()
        self.assertNotIn('Not an editor command', st['msg'])
        self.assertIn('没有改动', st['toast'])

    def test_undo_redo_aliases(self):
        """:undo / :earlier 与 :redo / :later —— 网页里最近的等价物。"""
        self._open()
        self.page.keyboard.type('i')
        self.page.wait_for_timeout(150)
        self.page.keyboard.type('Q')
        self.page.wait_for_timeout(150)
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        after_edit = self._st()
        self._ex('undo')
        undone = self._st()
        self.assertLess(undone['len'], after_edit['len'], ':undo 没生效')
        self.assertNotIn('Not an editor command', undone['msg'])
        self._ex('redo')
        redone = self._st()
        self.assertEqual(redone['len'], after_edit['len'], ':redo 没生效')

# ══════════════════════════════════════════════════════════
# 13. gcc/gc 注释、编辑器内 Ctrl-o/Ctrl-i
#
# 两处都是「动作到了但被别的东西吃掉」：
#   · gcc —— CodeMirror 的 vim 没有 gc 系列（`gc` 只是个没人实现的 operator 名）
#   · Ctrl-o/Ctrl-i —— 应用级 capture 处理器无条件 preventDefault，抢走了
#     CodeMirror 自己的 jumpListWalk（阅读态这两个键是路由跳转，
#     编辑器里应当是**缓冲内**跳转，两套语义必须分开）
#
# gcc 的第二轮 bug 也是「参数没接」这一类：action 回调签名是
# (cm, actionArgs, vim)，`2gcc` 的行数在 actionArgs.repeat 里，
# 第一版写 `() =>` 把它丢掉了 —— 与 :q! 丢 `!`、:e! 丢 `!` 同源。
# ══════════════════════════════════════════════════════════

class TestEditorCommentAndJumplist(Base):
    PAGE = '__e2e-gcc-scratch'
    BODY = 'line one\nline two\nline three\nline four\n'

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )
    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )
    LINES_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  return c.getValue().split(String.fromCharCode(10)); }'
    )
    CUR_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  return {line: c.getCursor().line,'
        '          visual: !!c.state.vim.visualMode,'
        '          toast: (document.getElementById("toast").innerText || "").trim()}; }'
    )
    VISUAL_JS = (
        '() => !!document.querySelector(".CodeMirror").CodeMirror.state.vim.visualMode'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, self.BODY])
        if st not in (200, 201):
            raise RuntimeError('建临时页失败: %s' % st)

    def tearDown(self):
        try:
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        except Exception:
            pass
        super().tearDown()

    def _open(self, line=0):
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2400)
        self.page.evaluate(
            '(l) => { const c = document.querySelector(".CodeMirror").CodeMirror;'
            ' c.focus(); c.setCursor({line: l, ch: 0}); }', line
        )
        self.page.wait_for_timeout(250)

    def _type_seq(self, seq, gap=200):
        """逐字按 —— press('gcc') 会被 CodeMirror 当成一个键。"""
        for chx in seq:
            self.page.keyboard.type(chx)
            self.page.wait_for_timeout(gap)
        self.page.wait_for_timeout(400)

    def _lines(self):
        return self.page.evaluate(self.LINES_JS)

    def _cur(self):
        return self.page.evaluate(self.CUR_JS)

    # ── gcc ─────────────────────────────────────────
    def test_gcc_comments_and_uncomments_line(self):
        """gcc 注释当前行（Markdown 用 <!-- -->），再按一次取消。"""
        self._open(0)
        pre = self._lines()
        self._type_seq('gcc')
        post = self._lines()
        self.assertTrue(post[0].startswith('<!--'), 'gcc 没注释：%r' % post[0])
        self.assertTrue(post[0].rstrip().endswith('-->'), 'gcc 没闭合注释：%r' % post[0])
        self.assertEqual(post[1], pre[1], 'gcc 改到了别的行')
        self._type_seq('gcc')
        back = self._lines()
        self.assertEqual(back[0], pre[0], '再按 gcc 没取消注释')

    def test_gcc_count_comments_multiple_lines(self):
        """`2gcc` 注释两行 —— count 在 actionArgs.repeat 里，回调签名必须接。"""
        self._open(0)
        self.page.keyboard.type('2')
        self.page.wait_for_timeout(300)
        self._type_seq('gcc')
        post = self._lines()
        self.assertTrue(post[0].startswith('<!--'), '2gcc 第 1 行没注释')
        self.assertTrue(post[1].startswith('<!--'), '2gcc 第 2 行没注释（count 被丢掉了）')
        self.assertFalse(post[2].startswith('<!--'), '2gcc 多注释了第 3 行')

    def test_visual_gc_comments_selection(self):
        """visual 里 V j gc 注释选区并退出 visual。"""
        self._open(0)
        self._type_seq('V', gap=250)
        self._type_seq('j', gap=250)
        self._type_seq('gc')
        post = self._lines()
        self.assertTrue(post[0].startswith('<!--'), 'V gc 第 1 行没注释')
        self.assertTrue(post[1].startswith('<!--'), 'V gc 第 2 行没注释')
        self.assertFalse(post[2].startswith('<!--'), 'V gc 多注释了第 3 行')
        self.assertFalse(self.page.evaluate(self.VISUAL_JS), 'gc 之后还在 visual 模式')

    # ── Ctrl-o / Ctrl-i ─────────────────────────────
    def test_editor_ctrl_o_ctrl_i_walks_jumplist(self):
        """编辑器里 Ctrl-o / Ctrl-i 必须归 CodeMirror 的 jumpListWalk ——
        应用级 capture 处理器曾经无条件抢走它们，于是按了光标不动。"""
        self._open(0)
        a = self._cur()['line']
        self.page.keyboard.type('G')
        self.page.wait_for_timeout(600)
        g = self._cur()['line']
        self.assertNotEqual(g, a, 'G 没跳到最后一行')
        self.page.keyboard.press('Control+o')
        self.page.wait_for_timeout(700)
        back = self._cur()['line']
        self.assertEqual(back, a, 'Ctrl-o 没回到原位（被应用级 jumplist 抢走了）')
        self.page.keyboard.press('Control+i')
        self.page.wait_for_timeout(700)
        fwd = self._cur()['line']
        self.assertEqual(fwd, g, 'Ctrl-i 没回到 G 的位置')

# ══════════════════════════════════════════════════════════
# 14. 折叠 za/zo/zc/zR/zM + :fold
#
# CodeMirror 的 vim 只有 zz/zt/zb（滚动定位），整个 za 系列都没有；
# 而 foldcode.js + markdown-fold.js 这两个 addon **一个都没引** ——
# 所以即便手动调 cm.foldCode 也不存在（`typeof cm.foldCode === 'undefined'`）。
#
# 另一处 bug 值得记：`cm.foldCode` 在「这一行没有可折的 block」时
# **静默返回、不抛异常**，所以「循环跑了多少行」不等于「折上了多少处」。
# 第一版 zM 在 71 行的文档上报「已折叠 71 处」，实际只折了 10 处。
# 现在按 `__isFold` 标记数变化来判定。
# ══════════════════════════════════════════════════════════

class TestEditorFolding(Base):
    PAGE = '__e2e-fold-scratch'
    BODY = '# H1 top\nbody one\nbody two\n## H2 sub\nsub body\nbody three\n## H2 sub2\nmore\n'
    HEAD_LINE = 0

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )
    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )
    FOLD_JS = (
        '() => {'
        '  const c = document.querySelector(".CodeMirror").CodeMirror;'
        '  return {folds: (c.getAllMarks() || []).filter(m => m.__isFold).length,'
        '          lineCount: c.lineCount(),'
        '          hasFoldCode: typeof c.foldCode,'
        '          toast: (document.getElementById("toast").innerText || "").trim(),'
        '          msg: ((document.querySelector(".cm-vim-message") || {}).innerText || "").trim()}; }'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, self.BODY])
        if st not in (200, 201):
            raise RuntimeError('建临时页失败: %s' % st)

    def tearDown(self):
        try:
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        except Exception:
            pass
        super().tearDown()

    def _open(self, line=HEAD_LINE):
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2400)
        self.page.evaluate(
            '(l) => { const c = document.querySelector(".CodeMirror").CodeMirror;'
            ' c.focus(); c.setCursor({line: l, ch: 0}); }', line
        )
        self.page.wait_for_timeout(250)

    def _seq(self, keys, gap=230):
        for chx in keys:
            self.page.keyboard.type(chx)
            self.page.wait_for_timeout(gap)
        self.page.wait_for_timeout(500)

    def _fold_state(self):
        return self.page.evaluate(self.FOLD_JS)

    def test_fold_addon_is_loaded(self):
        """foldcode.js 必须在模板里加载，否则 cm.foldCode 是 undefined。"""
        self._open()
        st = self._fold_state()
        self.assertEqual(st['hasFoldCode'], 'function', 'cm.foldCode 不存在：foldcode.js 没加载')

    def test_za_toggles_fold(self):
        """za 折叠当前标题块，再按一次展开。"""
        self._open(0)
        self.assertEqual(self._fold_state()['folds'], 0)
        self._seq('za')
        self.assertEqual(self._fold_state()['folds'], 1, 'za 没折上')
        self._seq('za')
        self.assertEqual(self._fold_state()['folds'], 0, '再按 za 没展开')

    def test_zc_zo_and_zM_zR(self):
        """zc 关闭 / zo 打开 / zM 全折 / zR 全展开，计数必须是真的。"""
        self._open(0)
        self._seq('zc')
        self.assertEqual(self._fold_state()['folds'], 1)
        self._seq('zo')
        self.assertEqual(self._fold_state()['folds'], 0)

        self._seq('zM', gap=250)
        st = self._fold_state()
        # 本页有 3 个标题（# H1 / ## H2 / ## H2 sub2），每个至少折出 1 处
        self.assertGreaterEqual(st['folds'], 2, 'zM 没有折叠出多处：%r' % st)
        # 计数不能谎报（曾报「已折叠 71 处」而实际只有 10）
        self.assertNotIn('已折叠 71', st['toast'], 'zM 计数用行数冒充处数')

        self._seq('zR', gap=250)
        self.assertEqual(self._fold_state()['folds'], 0, 'zR 没全部展开')

    def test_ex_fold_and_unfold(self):
        """:fold / :unfold 与 za 同一套实现（ex 层也要认得）。"""
        self._open(0)
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(280)
        self.page.keyboard.type('fold')
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(800)
        st = self._fold_state()
        self.assertEqual(st['folds'], 1, ':fold 没生效')
        self.assertNotIn('Not an editor command', st['msg'])
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(280)
        self.page.keyboard.type('unfold')
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(800)
        self.assertEqual(self._fold_state()['folds'], 0, ':unfold 没生效')

# ══════════════════════════════════════════════════════════
# 15. 触屏动作坞的可达性 + 目录面板的会话记忆
#
# 两个都是「只有真的用手指点一次才会暴露」的问题：
#
# ① #fxdock 的 z-index 是 55，而 KBPanel 的 overlay 是 90、scrim 是 89。
#    390×844 上打开 /page/KB，目录面板（240×506）正好压在动作坞展开区，
#    12 个按钮里 8 个的 elementFromPoint 命中的是 .toc-item —— 真实 tap
#    直接超时。触屏上动作坞是**唯一**命令入口，被盖住等于入口没了。
#
# ② TOC 关掉后每次 `api.on('page')` 又把它弹出来，没有会话记忆。
#    用户在不想要目录的页面上得反复关同一个东西。
#
# 注意：`locator.tap()` 需要 hasTouch context。基类的 page 是
# `new_page()` 建的无 touch 页面，直接 tap 会报
# "The page does not support tap" —— 与 bug 本身无关的错误，
# 所以这里统一用自建的 touch context。
# ══════════════════════════════════════════════════════════

MOBILE_UA = ('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 '
             '(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36')


class TestTouchDockReachable(Base):
    """触屏：动作坞必须点得动，且不被任何面板盖住。"""

    def _touch_page(self):
        ctx = self._browser.new_context(**{
            'viewport': {'width': 390, 'height': 844},
            'has_touch': True, 'is_mobile': True,
            'user_agent': MOBILE_UA,
        })
        pg = ctx.new_page()
        pg.goto(URL + '/page/KB', wait_until='domcontentloaded')
        pg.wait_for_timeout(3200)
        return ctx, pg

    def test_dock_zindex_above_overlay_panels(self):
        """动作坞的 z-index 必须高于 KBPanel 的 overlay(90)。"""
        ctx, pg = self._touch_page()
        try:
            z = pg.evaluate(
                '() => ({dock: getComputedStyle(document.getElementById("fxdock")).zIndex,'
                '        toc: (document.getElementById("kb-toc")'
                '              ? getComputedStyle(document.getElementById("kb-toc")).zIndex : null)})'
            )
            self.assertEqual(z['dock'], '96', '动作坞 z-index 不是 96: %r' % z)
            if z['toc'] is not None:
                self.assertGreater(int(z['dock']), int(z['toc']),
                                   '动作坞被目录面板盖住: %r' % z)
        finally:
            ctx.close()

    def test_dock_buttons_all_clickable(self):
        """12 个按钮的 elementFromPoint 必须命中按钮本身（TOC 开着的前提下）。"""
        ctx, pg = self._touch_page()
        try:
            pg.locator('#fx-toggle').first.tap()
            pg.wait_for_timeout(800)
            r = pg.evaluate(
                '() => {'
                '  const p = document.getElementById("fx-panel");'
                '  const out = [];'
                '  for (const t of Array.from(p.querySelectorAll(".fx-btn"))) {'
                '    const rc = t.getBoundingClientRect();'
                '    const el = document.elementFromPoint(rc.left + rc.width / 2, rc.top + rc.height / 2);'
                '    out.push({fx: t.dataset.fx, ok: !!(el && el.closest(".fx-btn"))});'
                '  }'
                '  return {blocked: out.filter(o => !o.ok), total: out.length}; }'
            )
            self.assertEqual(r['blocked'], [], '这些按钮被别的元素盖住了: %r' % (r['blocked'],))
            self.assertEqual(r['total'], 12)
        finally:
            ctx.close()

    def test_real_tap_on_dock_opens_picker(self):
        """真实 tap 点「跳转页面」必须真的打开 #ov-pick。"""
        ctx, pg = self._touch_page()
        try:
            pg.locator('#fx-toggle').first.tap()
            pg.wait_for_timeout(800)
            pg.locator('#fx-panel .fx-btn').first.tap(timeout=6000)
            pg.wait_for_timeout(1300)
            vis = pg.evaluate(
                '() => { const o = document.querySelector("#ov-pick");'
                ' return !!o && getComputedStyle(o).display !== "none"; }'
            )
            self.assertTrue(vis, 'tap 了「跳转页面」但 #ov-pick 没出现')
        finally:
            ctx.close()


class TestTocRemembersClose(Base):
    """关掉目录后不该在每次切页时又弹回来。"""

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/page/KB', wait_until='domcontentloaded')
        self.page.wait_for_timeout(3000)
        self.page.evaluate('() => { try { localStorage.removeItem("kb-toc-off"); } catch (e) {} }')

    def _toc_display(self):
        return self.page.evaluate(
            '() => { const e = document.getElementById("kb-toc");'
            ' return e ? getComputedStyle(e).display : "MISSING"; }'
        )

    def _close_toc(self):
        self.page.evaluate('() => { const x = document.querySelector("#kb-toc .kbp-x"); if (x) x.click(); }')
        self.page.wait_for_timeout(600)

    def test_closing_toc_persists_across_navigation(self):
        """点 × 关掉后切三页都不能自己回来，且 localStorage 记下了。"""
        self._close_toc()
        self.assertEqual(self.page.evaluate('() => localStorage.getItem("kb-toc-off")'), '1',
                         '关闭后没记住')
        for tgt in ['kb-issue', 'KB', 'kb-docker']:
            self.page.evaluate('(n) => navigate("page", n)', tgt)
            self.page.wait_for_timeout(2000)
            self.assertEqual(self._toc_display(), 'none', '切到 %s 后目录又弹回来了' % tgt)

    def test_toc_command_clears_memory(self):
        """:toc 重新打开时清掉记忆，之后切页照常出现。"""
        self._close_toc()
        self.assertEqual(self._toc_display(), 'none')
        self.page.evaluate('() => runCommand("toc", [])')
        self.page.wait_for_timeout(1200)
        self.assertNotEqual(self._toc_display(), 'none', ':toc 没能重新打开')
        self.assertIsNone(self.page.evaluate('() => localStorage.getItem("kb-toc-off")'),
                          ':toc 没清掉关闭记忆')
        self.page.evaluate('() => navigate("page", "kb-issue")')
        self.page.wait_for_timeout(2000)
        self.assertNotEqual(self._toc_display(), 'none', '重新打开后切页应继续显示')

    def test_toc_still_clickable_on_desktop(self):
        """z-index 调整不能反过来盖住目录面板自己的条目。"""
        self.page.set_viewport_size({'width': 1280, 'height': 900})
        self.page.goto(URL + '/page/KB', wait_until='domcontentloaded')
        self.page.wait_for_timeout(3000)
        r = self.page.evaluate(
            '() => {'
            '  const el = document.getElementById("kb-toc");'
            '  if (!el) return {missing: true};'
            '  const items = el.querySelectorAll(".toc-item");'
            '  if (!items.length) return {items: 0};'
            '  const rc = items[0].getBoundingClientRect();'
            '  const hit = document.elementFromPoint(rc.left + rc.width / 2, rc.top + rc.height / 2);'
            '  return {items: items.length, ok: !!(hit && hit.closest(".toc-item"))}; }'
        )
        self.assertFalse(r.get('missing'), '桌面上目录面板不见了')
        self.assertTrue(r['ok'], '目录项被别的东西盖住了: %r' % (r,))

# ══════════════════════════════════════════════════════════
# 16. 数字盘（#numgrid）—— 触屏的主跳转入口
#
# 动作坞里「数字跳转」打开的那个九宫格，是触屏上替代 `gg` / 数字前缀的
# 唯一办法（没有键盘）。三处问题：
#
# ① z-index 70 < TOC 90 —— 目录开着时它被压住
# ② 遮罩区点不动关不掉（触屏没有 Esc，唯一出口是右上角的小 ×）
# ③ 打开时背景没锁，在遮罩上滑动会滚到下面的正文
#
# 顺带锁住「阅读态横滑切缓冲」这条已有的触屏手势 —— 它只有用真实
# touch 事件序列才测得出来（keyboard 按不出来）。
# ══════════════════════════════════════════════════════════

MOBILE_UA2 = ('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36')


class TestTouchNumGrid(Base):
    """触屏数字盘：层级、关闭方式、背景锁。"""

    def _touch_page(self, path='/page/KB'):
        ctx = self._browser.new_context(**{
            'viewport': {'width': 390, 'height': 844},
            'has_touch': True, 'is_mobile': True,
            'user_agent': MOBILE_UA2,
        })
        pg = ctx.new_page()
        pg.goto(URL + path, wait_until='domcontentloaded')
        pg.wait_for_timeout(3200)
        return ctx, pg

    OPEN_JS = (
        '() => {'
        '  const t = Array.from(document.querySelectorAll("#fx-panel .fx-btn"))'
        '        .find(x => x.dataset.fx === "1-9");'
        '  if (t) t.dispatchEvent(new MouseEvent("click", {bubbles: true}));'
        '  return !!t; }'
    )

    def _open_grid(self, pg):
        pg.locator('#fx-toggle').first.tap()
        pg.wait_for_timeout(600)
        ok = pg.evaluate(self.OPEN_JS)
        pg.wait_for_timeout(900)
        return ok

    def test_numgrid_zindex_above_toc(self):
        """数字盘层级必须高于目录面板，否则被压住就点不动。"""
        ctx, pg = self._touch_page()
        try:
            self._open_grid(pg)
            z = pg.evaluate(
                '() => ({grid: getComputedStyle(document.getElementById("numgrid")).zIndex,'
                '        toc: (document.getElementById("kb-toc")'
                '              ? getComputedStyle(document.getElementById("kb-toc")).zIndex : null)})'
            )
            self.assertEqual(z['grid'], '97', '数字盘 z-index 不是 97: %r' % z)
            if z['toc'] is not None:
                self.assertGreater(int(z['grid']), int(z['toc']))
        finally:
            ctx.close()

    def test_all_nine_cells_clickable_and_run(self):
        """9 个格子都可点，且 tap 第 5 格真的跳过去。"""
        ctx, pg = self._touch_page()
        try:
            self._open_grid(pg)
            r = pg.evaluate(
                '() => {'
                '  const cells = Array.from(document.querySelectorAll("#numgrid .ng-key"));'
                '  const blocked = cells.filter(c => {'
                '    const rc = c.getBoundingClientRect();'
                '    const el = document.elementFromPoint(rc.left + rc.width / 2, rc.top + rc.height / 2);'
                '    return !(el && el.closest(".ng-key") === c);'
                '  }).map(c => c.dataset.n);'
                '  return {total: cells.length, blocked: blocked,'
                '          names: cells.map(c => c.dataset.n)}; }'
            )
            self.assertEqual(r['total'], 9, '数字盘不是 9 格: %r' % r)
            self.assertEqual(r['blocked'], [], '这些格子被盖住了: %r' % (r['blocked'],))
            before = pg.evaluate('() => location.pathname')
            pg.locator('#numgrid .ng-key').nth(4).tap(timeout=6000)
            pg.wait_for_timeout(1200)
            self.assertNotEqual(pg.evaluate('() => location.pathname'), before,
                                'tap 第 5 格没跳转')
            self.assertEqual(pg.evaluate('() => document.getElementById("numgrid").className'), '',
                             '跳转后数字盘没关闭')
        finally:
            ctx.close()

    def test_backdrop_tap_closes(self):
        """点遮罩空白处必须关闭 —— 触屏没有 Esc 键。"""
        ctx, pg = self._touch_page()
        try:
            self._open_grid(pg)
            geo = pg.evaluate(
                '() => { const sh = document.querySelector("#numgrid .ng-sheet");'
                ' return {top: Math.round(sh.getBoundingClientRect().top)}; }'
            )
            self.assertGreater(geo['top'], 60, 'sheet 位置异常: %r' % geo)
            pg.touchscreen.tap(195, max(20, geo['top'] - 100))
            pg.wait_for_timeout(700)
            self.assertEqual(pg.evaluate('() => document.getElementById("numgrid").className'), '',
                             '点遮罩空白处没关闭数字盘')
        finally:
            ctx.close()

    def test_background_scroll_locked_while_open(self):
        """数字盘打开时背景滚动被锁（body.ng-open）。"""
        ctx, pg = self._touch_page()
        try:
            self._open_grid(pg)
            locked = pg.evaluate(
                '() => ({cls: document.body.className,'
                '        overflow: getComputedStyle(document.body).overflow})'
            )
            self.assertIn('ng-open', locked['cls'], '打开数字盘时没加 ng-open')
            self.assertEqual(locked['overflow'], 'hidden')
            pg.evaluate('() => closeNumGrid()')
            pg.wait_for_timeout(300)
            self.assertNotIn('ng-open',
                             pg.evaluate('() => document.body.className'), '关闭后没解锁')
        finally:
            ctx.close()


class TestTouchSwipeBuffers(Base):
    """阅读态左右横滑 = 切缓冲；编辑器里不能误切。"""

    def _touch_page(self, path):
        ctx = self._browser.new_context(**{
            'viewport': {'width': 390, 'height': 844},
            'has_touch': True, 'is_mobile': True,
            'user_agent': MOBILE_UA2,
        })
        pg = ctx.new_page()
        cdp = ctx.new_cdp_session(pg)
        pg.goto(URL + path, wait_until='domcontentloaded')
        pg.wait_for_timeout(3000)
        pg.evaluate('() => { const x = document.querySelector("#kb-toc .kbp-x"); if (x) x.click(); }')
        pg.wait_for_timeout(400)
        return ctx, pg, cdp

    @staticmethod
    def _swipe(cdp, x0, y0, x1, y1, steps=10):
        cdp.send('Input.dispatchTouchEvent',
                 {'type': 'touchStart', 'touchPoints': [{'x': x0, 'y': y0}]})
        for i in range(1, steps + 1):
            cdp.send('Input.dispatchTouchEvent',
                     {'type': 'touchMove',
                      'touchPoints': [{'x': int(x0 + (x1 - x0) * i / steps),
                                       'y': int(y0 + (y1 - y0) * i / steps)}]})
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})

    def test_swipe_switches_buffer_in_reader(self):
        """左滑 = 下一个缓冲，右滑 = 上一个（用真实 touch 序列）。"""
        ctx, pg, cdp = self._touch_page('/page/KB')
        try:
            pg.evaluate('() => addBuffer("kb-issue")')
            pg.wait_for_timeout(400)
            base = self.base_path()
            self.assertEqual(pg.evaluate('() => location.pathname'), base + '/page/KB')
            self._swipe(cdp, 300, 400, 120, 400)
            pg.wait_for_timeout(1200)
            self.assertEqual(pg.evaluate('() => location.pathname'),
                             base + '/page/kb-issue',
                             '左滑没切到下一个缓冲')
            self._swipe(cdp, 120, 400, 320, 400)
            pg.wait_for_timeout(1200)
            self.assertEqual(pg.evaluate('() => location.pathname'),
                             base + '/page/KB',
                             '右滑没切回上一个缓冲')
        finally:
            ctx.close()

    def test_swipe_does_not_switch_buffer_in_editor(self):
        """编辑器里横滑不能切缓冲 —— 正在打字时丢内容比手势失效糟糕得多。"""
        ctx, pg, cdp = self._touch_page('/edit/KB')
        try:
            pg.locator('.CodeMirror').first.tap()
            pg.wait_for_timeout(400)
            pg.keyboard.type('QQ')
            pg.wait_for_timeout(500)
            pre_len = pg.evaluate('() => window.cm.getValue().length')
            self._swipe(cdp, 300, 400, 120, 400)
            pg.wait_for_timeout(1200)
            st = pg.evaluate(
                '() => ({path: location.pathname, editing: !!window.state.editing,'
                '        len: window.cm ? window.cm.getValue().length : -1})'
            )
            self.assertEqual(st['path'], self.base_path() + '/edit/KB',
                             '编辑器里横滑被误判成切缓冲')
            self.assertTrue(st['editing'], '横滑把编辑态弄丢了')
            self.assertEqual(st['len'], pre_len, '横滑之后缓冲内容变了')
        finally:
            ctx.close()

# ══════════════════════════════════════════════════════════
# 17. 行操作 ex 命令族（:d / :g / :normal / :j / :y / :pu）
#
# CodeMirror 的 vim 把「行操作」这一族整个漏了：defaultExCommandMap 里
# 没有 delete / normal / join / put。后果最严重的是 `:g/xxx/d` ——
# global 的实现是「对每个匹配行拼一条 `:{行号}{cmd}` 再交给分发器」，
# 于是 `:g/a/d` 会去执行 `:2d`，`d` 没注册 → **一个字符都不删**，
# 只在状态区弹一句 `Not an editor command ":2d"`。
#
# 这一节全部落在真实缓冲区内容 / 页面 API 回读上，不看 toast。
# ══════════════════════════════════════════════════════════

EXLINE_SCRATCH = ('# 测试用' + chr(10) + 'alpha 行' + chr(10) + 'beta 行' + chr(10)
                  + 'alpha 再一行' + chr(10) + 'gamma 行' + chr(10)
                  + 'delta aa 行' + chr(10))


class TestEditorExLineOps(Base):
    """行操作 ex 命令族：删除 / 全局 / normal / 合并 / 复制粘贴。"""

    PAGE = '__e2e-exlineops-scratch'

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  let listed = 200;'
        '  if (r.status !== 200) {'
        '    listed = (await fetch(window.__KB_BASE__ + "/api/pages/" + name)).status;'
        '  }'
        '  return {created: r.status, exists: listed}; }'
    )

    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )

    EXISTS_JS = (
        'async (name) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages/" + name);'
        '  return r.status; }'
    )

    RESET_JS = (
        '([text, cur]) => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  if (!w) return false;'
        '  w.CodeMirror.setValue(text);'
        '  w.CodeMirror.setCursor({line: cur, ch: 0});'
        '  w.CodeMirror.focus();'
        '  return true; }'
    )

    CURSOR_JS = (
        '(line) => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  w.CodeMirror.focus(); w.CodeMirror.setCursor({line: line, ch: 0}); }'
    )

    READ_JS = (
        '() => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  if (!w) return {text: "", lines: -1, msg: "no editor"};'
        '  const m = w.querySelector(".cm-vim-message");'
        '  return {text: w.CodeMirror.getValue(), n: w.CodeMirror.lineCount(),'
        '          msg: m ? m.innerText.trim().slice(0, 80) : null}; }'
    )

    CONFIRM_JS = (
        '() => {'
        '  const o = document.getElementById("ov-pick");'
        '  if (!o) return false;'
        '  const st = getComputedStyle(o);'
        '  return st.display !== "none" && st.visibility !== "hidden"; }'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, EXLINE_SCRATCH])
        self.assertEqual(st['created'], 200, '临时页创建失败: %r' % (st,))
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(3000)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            left = self.page.evaluate(self.EXISTS_JS, self.PAGE)
            self.assertEqual(left, 404, '临时页没清干净（HTTP %r）' % left)
        finally:
            super().tearDown()

    # ── 工具 ──────────────────────────────────────────────
    def _ex(self, cmd, cur=1, wait=1000, reset=True):
        if reset:
            self.page.evaluate(self.RESET_JS, [EXLINE_SCRATCH, cur])
            self.page.wait_for_timeout(300)
        self.page.keyboard.type(':')
        self.page.wait_for_timeout(120)
        self.page.keyboard.type(cmd)
        self.page.wait_for_timeout(120)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(wait)
        return self.page.evaluate(self.READ_JS)

    def _lines(self, r):
        return r['text'].split(chr(10))

    # ── ① 行删除：:d / :delete / :del 三者等价，杀的只是行 ────
    def test_d_deletes_a_line_not_the_page(self):
        """`:d`/`:delete`/`:del` 都删行 —— 页面必须还在。

        `:del` 早先是「删除当前页」的自定义命令；补上 `:d`/`:delete` 之后
        被前缀匹配抢到行删除上（`"delete".indexOf("del") === 0`）。
        按「对齐真实 vim」的取舍：三个名字都删行，删页面改成 `:Delete`。
        """
        for cmd in ('d', 'delete', 'del'):
            r = self._ex(cmd, cur=1)
            self.assertIsNone(r['msg'], ':%s 报错了: %r' % (cmd, r['msg']))
            self.assertEqual(r['n'], 6, ':%s 没删掉 1 行（剩 %d 行）' % (cmd, r['n']))
            self.assertNotIn('alpha 行', r['text'], ':%s 删错了行' % cmd)
            self.assertIn('# 测试用', r['text'], ':%s 把标题行也删了' % cmd)
        st = self.page.evaluate(self.EXISTS_JS, self.PAGE)
        self.assertEqual(st, 200, '临时页被删掉了（:del 又去删页面了）')

    # ── ② 范围删除 ───────────────────────────────────────
    def test_range_delete(self):
        """`:2,4d` 删 3 行；`:2,3delete` 删 2 行。"""
        r = self._ex('2,4d', cur=0)
        self.assertIsNone(r['msg'], '范围删除报错: %r' % r['msg'])
        self.assertEqual(r['n'], 4, '2,4d 应剩 4 行，实际 %d' % r['n'])
        self.assertEqual(r['text'], '# 测试用' + chr(10) + 'gamma 行' + chr(10)
                         + 'delta aa 行' + chr(10),
                         '2,4d 删错行: %r' % r['text'])

        r = self._ex('2,3delete', cur=0)
        self.assertEqual(r['n'], 5, '2,3delete 应剩 5 行，实际 %d' % r['n'])
        self.assertNotIn('alpha 行', r['text'])

    # ── ③ :g/<pat>/d —— 真实 vim 里最常用，原先是死的 ──────
    def test_global_delete_actually_deletes(self):
        """`:g/alpha/d` 必须删掉两行 alpha（曾经一个字符都不删）。"""
        r = self._ex('g/alpha/d', cur=0, wait=1200)
        self.assertIsNone(r['msg'], 'global 仍然是死的: %r' % r['msg'])
        self.assertEqual(r['n'], 5, ':g/alpha/d 应剩 5 行，实际 %d' % r['n'])
        self.assertEqual(r['text'], '# 测试用' + chr(10) + 'beta 行' + chr(10)
                         + 'gamma 行' + chr(10) + 'delta aa 行' + chr(10),
                         ':g/alpha/d 结果不对: %r' % r['text'])

    # ── ④ :v（反向全局）──────────────────────────────────
    def test_inverse_global_deletes_non_matching(self):
        """`:v/alpha/d` 只留匹配 alpha 的行。"""
        r = self._ex('v/alpha/d', cur=0, wait=1200)
        self.assertIsNone(r['msg'], ':v 报错: %r' % r['msg'])
        self.assertEqual(r['n'], 2, ':v/alpha/d 应剩 2 行，实际 %d' % r['n'])
        self.assertEqual(r['text'], 'alpha 行' + chr(10) + 'alpha 再一行',
                         ':v/alpha/d 结果不对: %r' % r['text'])

    # ── ⑤ :g/<pat>/normal dd —— range 必须作用到匹配行 ────
    def test_global_normal_dd_hits_matched_line(self):
        """`:g/beta/normal dd` 删的必须是 beta 行，不是光标那行。

        第一版 :normal 没用 params.line，每次 dd 都作用在当前光标（第一行），
        实测删掉的是 `# 测试用`，beta 行纹丝不动。
        """
        r = self._ex('g/beta/normal dd', cur=0, wait=1400)
        self.assertIsNone(r['msg'], '报错: %r' % r['msg'])
        self.assertNotIn('beta', r['text'], 'beta 行没被删掉: %r' % r['text'])
        self.assertIn('# 测试用', r['text'], ':normal dd 删的是光标行而不是匹配行')
        self.assertEqual(r['n'], 6, '应只删 1 行，实际剩 %d' % r['n'])

    # ── ⑥ :j 合并行 ──────────────────────────────────────
    def test_join_lines(self):
        """`:j` 合并当前行与下一行；带范围一次并多行。"""
        r = self._ex('j', cur=1)
        self.assertIsNone(r['msg'], ':j 报错: %r' % r['msg'])
        self.assertEqual(r['n'], 6, ':j 应少 1 行，实际 %d' % r['n'])
        self.assertIn('alpha 行 beta 行', r['text'], '合并结果不对: %r' % r['text'])

        r = self._ex('2,4j', cur=0)
        self.assertEqual(r['n'], 5, '2,4j 应少 2 行，实际 %d' % r['n'])
        self.assertIn('alpha 行 beta 行 alpha 再一行', r['text'],
                      '2,4j 结果不对: %r' % r['text'])

    # ── ⑦ :y + :pu ───────────────────────────────────────
    def test_yank_and_put(self):
        """`:2,4y` 复制 3 行，`:pu` 贴到指定行**下方**（vim 语义）。"""
        r = self._ex('2,4y', cur=0)
        self.assertIsNone(r['msg'], ':y 报错: %r' % r['msg'])
        self.assertEqual(r['n'], 7, ':y 不该改行数')

        # 光标挪到第 5 行（0 基 4），`:pu` 就插在第 6 行（0 基 5）之前
        self.page.evaluate(self.CURSOR_JS, 4)
        self.page.wait_for_timeout(250)
        r = self._ex('pu', wait=900, reset=False)
        self.assertIsNone(r['msg'], ':pu 报错: %r' % r['msg'])
        self.assertEqual(r['n'], 10, ':pu 应插 3 行（7→10），实际 %d' % r['n'])
        body = self._lines(r)
        self.assertEqual(body[5], 'alpha 行', '粘贴位置不对，第 6 行是 %r' % body[5])
        self.assertEqual(body[6], 'beta 行', '粘贴只贴了一行？第 7 行是 %r' % body[6])
        self.assertEqual(body[7], 'alpha 再一行', '第 8 行是 %r' % body[7])
        self.assertEqual(body[4], 'gamma 行', '原来第 5 行应被顶到第 5 行，实际 %r'
                         % body[4])

    # ── ⑧ :Delete 是删页面，必须走确认框（不静默删）──────────
    def test_capital_Delete_asks_for_confirmation(self):
        """`:Delete` 删的是**页面**，所以必须弹确认框，不能静默删。"""
        r = self._ex('Delete', cur=1, wait=1400)
        self.assertEqual(r['n'], 7, ':Delete 变成了删行（剩 %d 行）' % r['n'])
        self.assertTrue(self.page.evaluate(self.CONFIRM_JS),
                        ':Delete 没有弹确认框（会静默删页面）')
        st = self.page.evaluate(self.EXISTS_JS, self.PAGE)
        self.assertEqual(st, 200, '临时页在确认前就被删了')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)

# ══════════════════════════════════════════════════════════
# 18. iw / aw 文本对象 —— 期望值取自真 nvim 实测
#
# 用 `nvim --headless -u NONE` + `nvim_feedkeys` 对同一段文本、同一光标位置
# 跑同一组按键，把结果抄成本节的断言。网页侧对不上就是 bug。
#
# 本轮修的三处（都在 vendored vim.js）：
#
#  ① expandWordUnderCursor 只会「向前找词」——光标落在空白上时，
#     `diw` 越过空白去删下一个词。vim 里选中的是**那段空白本身**。
#  ② yank operator 无条件 `return oldAnchor`（光标原地不动）。vim 的
#     字符级 y{motion} 把光标留在**区域起点**，`yb`/`y0` 这种向后运动时
#     锚点恰是区域**尾**，只留原地就会错位；偏差一路传到后面的 `P` 粘贴。
#  ③ paste 的 `P` 分支用 `idx + text.length`（最后字符的**下一格**），
#     比 `p` 偏一位。
# ══════════════════════════════════════════════════════════

IWAW_SCRATCH = 'placeholder'


class TestEditorWordTextObjects(Base):
    """iw / aw 在空白、标点、CJK、行首缩进、行尾空白上的选区行为。"""

    PAGE = '__e2e-iwaw-scratch'

    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )

    EXISTS_JS = (
        'async (name) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages/" + name);'
        '  return r.status; }'
    )

    SETUP_JS = (
        '([text, ch]) => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  if (!w) return false;'
        '  w.CodeMirror.setValue(text);'
        '  w.CodeMirror.setCursor({line: 0, ch: ch});'
        '  w.CodeMirror.focus();'
        '  return true; }'
    )

    READ_JS = (
        '() => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  const c = w.CodeMirror;'
        '  return {text: c.getValue(), ch: c.getCursor().ch,'
        '          line: c.getCursor().line}; }'
    )

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        st = self.page.evaluate(self.CREATE_JS, [self.PAGE, 'placeholder'])
        self.assertEqual(st, 200, '临时页创建失败: %r' % st)
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(3000)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            left = self.page.evaluate(self.EXISTS_JS, self.PAGE)
            self.assertEqual(left, 404, '临时页没清干净（HTTP %r）' % left)
        finally:
            super().tearDown()

    def _run(self, text, ch, keys):
        """在临时页里载入 text、把光标放到 ch、喂 keys，返回最终状态。"""
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(150)
        ok = self.page.evaluate(self.SETUP_JS, [text, ch])
        self.assertIsNot(ok, False, '拿不到 CodeMirror 实例')
        self.page.wait_for_timeout(200)
        for k in keys:
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(90)
        self.page.wait_for_timeout(350)
        return self.page.evaluate(self.READ_JS)

    # ── ① 空白当词：diw / daw 在空格上 ────────────────────────
    def test_diw_on_whitespace_deletes_the_space_not_next_word(self):
        """`'foo(bar, baz)'` 光标在 ch=8（空格）上按 diw。

        nvim: (0,8) 'foo(bar,baz)'   ← 删掉那个空格
        修前: (0,9) 'foo(bar, )'     ← 越过空格删掉了 'baz'
        """
        r = self._run('foo(bar, baz)', 8, ['d', 'i', 'w'])
        self.assertEqual(r['text'], 'foo(bar,baz)',
                         'diw 删错了内容: %r' % r['text'])
        self.assertEqual(r['ch'], 8)

        # 两个空格中间：iw = 两个空格
        r = self._run('a  b', 1, ['d', 'i', 'w'])
        self.assertEqual(r['text'], 'ab', 'iw 在双空格上的选区不对: %r' % r['text'])

    def test_diw_on_indent_and_trailing_whitespace(self):
        """行首缩进 / 行尾空白上的 diw。

        nvim: '   abc' ch=1 → '' 之外先吃缩进 → 'abc'
              'foo  '  ch=3 → 'foo'
        """
        r = self._run('   abc', 1, ['d', 'i', 'w'])
        self.assertEqual(r['text'], 'abc', '缩进上的 diw 删错了: %r' % r['text'])

        r = self._run('foo  ', 3, ['d', 'i', 'w'])
        self.assertEqual(r['text'], 'foo', '行尾空白上的 diw 删错了: %r' % r['text'])

    # ── ② aw 只向后吃词 ─────────────────────────────────────
    def test_daw_on_whitespace_takes_space_plus_next_word(self):
        """`'foo(bar, baz)'` ch=8 的 daw = 空格 + 'baz'。

        nvim: (0,8) 'foo(bar,)'；修前 `exitVisualMode` 后跟的选区方向不对。
        """
        r = self._run('foo(bar, baz)', 8, ['d', 'a', 'w'])
        self.assertEqual(r['text'], 'foo(bar,)',
                         'daw 在空格上的选区不对: %r' % r['text'])
        self.assertEqual(r['ch'], 8)

    def test_daw_without_trailing_word_does_nothing_but_moves_cursor(self):
        """后面没有词时 vim 不删东西，但光标会挪到空白结束处。

        nvim 实测：'foo  ' ch=3 daw → 文本不变、光标 (0,4)
                  '   '   ch=1 daw → 文本不变、光标 (0,2)（夹到行长-1）
        """
        for text, ch, want_ch in (('foo  ', 3, 4), ('   ', 1, 2)):
            r = self._run(text, ch, ['d', 'a', 'w'])
            self.assertEqual(r['text'], text,
                             'aw 后面没词时不该改动文本: %r' % r['text'])
            self.assertEqual(r['ch'], want_ch,
                             'aw 后光标应在 %d，实际 %d' % (want_ch, r['ch']))

    # ── ③ yiw / yaw 之后光标在区域起点 ────────────────────────
    def test_yank_moves_cursor_to_region_start(self):
        """字符级 y{motion} 之后光标 = min(锚点, 区域尾)。

        nvim 实测（'foo  bar' 逐列跑 yiw，共 8 列）：
          ch=0,1,2 → 0   （"foo" 起点）
          ch=3,4   → 3   （iw 是空白 [3,5)，起点 3）
          ch=5,6,7 → 5   （"bar" 起点）

        注意别拿 ch=8 去比 —— 'foo  bar' 只有 8 个字符、下标 0..7，
        nvim 对越界列会先夹到 7 再算，跟网页侧「行尾=ch 8」不是同一件事
        （这条第一版就踩了：期望 5、实际 8，以为是 yank bug）。
        """
        expect = {0: 0, 1: 0, 2: 0, 3: 3, 4: 3, 5: 5, 6: 5, 7: 5}
        for ch, want in expect.items():
            r = self._run('foo  bar', ch, ['y', 'i', 'w'])
            self.assertEqual(r['ch'], want,
                             'yiw 在 ch=%d 后光标应在 %d，实际 %d'
                             % (ch, want, r['ch']))

    # ── ④ P 与 p 的光标偏移一致 ──────────────────────────────
    def test_put_P_cursor_lands_on_last_inserted_char(self):
        """`y{l}P` 的光标应与 `p` 一样落在插入文本的最后一字符。

        nvim 实测：'abcdef' ch=2
          ylP  → (0,2) 'abccdef'      （P 插入 1 个字符，光标 = 2）
          y2lP → (0,3) 'abcdcdef'
          y$P  → (0,5) 'abcdefcdef'
        修前 P 走 `idx + text.length`，每次多一位。
        """
        cases = [('abcdef', 2, ['y', 'l', 'P'], 2, 'abccdef'),
                 ('abcdef', 2, ['y', '2', 'l', 'P'], 3, 'abcdcdef'),
                 ('abcdef', 2, ['y', '$', 'P'], 5, 'abcdefcdef')]
        for text, ch, keys, want_ch, want_text in cases:
            r = self._run(text, ch, keys)
            self.assertEqual(r['text'], want_text,
                             '%s 粘贴结果不对: %r' % (''.join(keys), r['text']))
            self.assertEqual(r['ch'], want_ch,
                             '%s 后光标应在 %d，实际 %d'
                             % (''.join(keys), want_ch, r['ch']))

        # p 那一支本来就是对的，别改坏了
        r = self._run('abcdef', 2, ['y', 'l', 'p'])
        self.assertEqual((r['text'], r['ch']), ('abccdef', 3))

# ══════════════════════════════════════════════════════════
# 19. 动作坞（＋ 号菜单）在小屏/横屏上不能被裁掉、必须能滚
#
# 动作坞向下锚定（`bottom: 44px`），面板向上生长，12 条动作约 523px 高。
# 原来 `overflow: visible`，装不下就直接顶到屏幕上方外面：
#
#     320×568   面板 top = -55px   12 条里 1 条点不到（'ff'）
#     844×390   面板 top = -233px  12 条里 5 条点不到（横屏，很常见）
#     740×360   面板 top = -263px  12 条里 6 条点不到
#
# 触屏上动作坞是**唯一**的命令入口（没有键盘、没有 which-key、没有 :ex），
# 少一条就是少一个功能。用户报的就是这个：编辑时找不到某个选项。
#
# 修法是给面板限高 + `overflow-y: auto`，上限算到「面板顶边永远 ≥ 16px」。
# ══════════════════════════════════════════════════════════

FXDOCK_UA = ('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 '
             '(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36')


class TestTouchDockFitsScreen(Base):
    """动作坞的各种「装不下」场景。"""

    def _touch_page(self, w, h):
        ctx = self._browser.new_context(**{
            'viewport': {'width': w, 'height': h},
            'has_touch': True, 'is_mobile': True,
            'user_agent': FXDOCK_UA,
        })
        pg = ctx.new_page()
        pg.goto(URL + '/page/KB', wait_until='domcontentloaded')
        pg.wait_for_timeout(3200)
        # 目录面板会盖住动作坞，先关掉（另一节已单独测过目录记忆）
        pg.evaluate('() => { const x=document.querySelector("#kb-toc .kbp-x");'
                    ' if (x) x.click(); }')
        pg.wait_for_timeout(400)
        pg.locator('#fx-toggle').tap()
        pg.wait_for_timeout(700)
        return ctx, pg

    MEASURE_JS = (
        '() => {'
        '  const p = document.getElementById("fx-panel");'
        '  const dp = getComputedStyle(p);'
        '  const pr = p.getBoundingClientRect();'
        '  const btns = Array.from(p.querySelectorAll(".fx-btn"));'
        '  return {top: Math.round(pr.top), bottom: Math.round(pr.bottom),'
        '          h: Math.round(pr.height), oy: dp.overflowY,'
        '          sh: p.scrollHeight, ch: p.clientHeight, n: btns.length,'
        '          squeezed: btns.filter(b => b.getBoundingClientRect().height < 28).length}; }'
    )

    # 逐条滚到可见处再命中测试 —— 这才是「用户能不能点到」
    REACH_JS = (
        '() => {'
        '  const p = document.getElementById("fx-panel");'
        '  p.scrollTop = 0;'
        '  const bad = [];'
        '  for (const b of p.querySelectorAll(".fx-btn")) {'
        '    if (b.offsetTop < p.scrollTop) p.scrollTop = b.offsetTop;'
        '    else if (b.offsetTop + b.offsetHeight > p.scrollTop + p.clientHeight)'
        '      p.scrollTop = b.offsetTop + b.offsetHeight - p.clientHeight;'
        '    const r = b.getBoundingClientRect();'
        '    const x = r.left + r.width / 2, y = r.top + r.height / 2;'
        '    const el = (x >= 0 && y >= 0 && x <= innerWidth && y <= innerHeight)'
        '      ? document.elementFromPoint(x, y) : null;'
        '    if (!(el && el.closest(".fx-btn") === b)) bad.push(b.dataset.fx);'
        '  }'
        '  p.scrollTop = 0;'
        '  return bad; }'
    )

    def test_dock_never_escapes_top_of_screen(self):
        """5 种尺寸下面板顶边都必须 ≥ 0，且每条动作都点得到。"""
        for label, w, h in (('Pixel8 竖屏', 390, 844), ('小屏竖屏', 360, 640),
                            ('超小竖屏', 320, 568), ('横屏', 844, 390),
                            ('横屏小', 740, 360)):
            ctx, pg = self._touch_page(w, h)
            try:
                m = pg.evaluate(self.MEASURE_JS)
                bad = pg.evaluate(self.REACH_JS)
                self.assertGreaterEqual(
                    m['top'], 0,
                    '%s(%dx%d) 面板顶边跑到屏幕外: top=%d'
                    % (label, w, h, m['top']))
                self.assertEqual(
                    bad, [],
                    '%s(%dx%d) 这些动作点不到: %r' % (label, w, h, bad))
                self.assertEqual(
                    m['squeezed'], 0,
                    '%s(%dx%d) 有 %d 条按钮被压扁'
                    % (label, w, h, m['squeezed']))
            finally:
                ctx.close()

    def test_dock_scrolls_with_real_finger_swipe(self):
        """小屏上装不下时必须能用手指滚到底（不是只有 JS 改 scrollTop 才行）。"""
        ctx, pg = self._touch_page(320, 568)
        try:
            m = pg.evaluate(self.MEASURE_JS)
            self.assertEqual(m['oy'], 'auto', '面板 overflow-y 不是 auto')
            self.assertGreater(m['sh'], m['ch'],
                               '这个尺寸上面板没超高，测不到滚动: %r' % m)

            cdp = ctx.new_cdp_session(pg)
            x = 320 - 60
            y0 = m['bottom'] - 20
            y1 = m['top'] + 20
            cdp.send('Input.dispatchTouchEvent',
                     {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y0}]})
            for i in range(1, 11):
                cdp.send('Input.dispatchTouchEvent',
                         {'type': 'touchMove',
                          'touchPoints': [{'x': x, 'y': int(y0 + (y1 - y0) * i / 10)}]})
            cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
            pg.wait_for_timeout(600)

            st = pg.evaluate(
                '() => { const p=document.getElementById("fx-panel");'
                ' return {st: p.scrollTop, max: p.scrollHeight - p.clientHeight,'
                '         fade: p.classList.contains("fade-top")}; }')
            self.assertGreater(st['st'], 0, '手指上划后面板没滚动')
            self.assertTrue(st['fade'], '滚起来之后没挂 fade-top 提示')

            # 滚到底之后最后一条真的能 tap
            pg.locator('#fx-panel .fx-btn:last-child').tap(timeout=6000)
            pg.wait_for_timeout(400)
            self.assertFalse(
                pg.evaluate('() => document.getElementById("fxdock").classList.contains("open")'),
                'tap 之后面板没关（动作没执行完）')
        finally:
            ctx.close()

    def test_dock_resets_scroll_on_open(self):
        """关闭再打开要回到第一条，不能接着上次滚到一半的位置。"""
        ctx, pg = self._touch_page(320, 568)
        try:
            pg.evaluate('() => { const p=document.getElementById("fx-panel");'
                        ' p.scrollTop = 60; p.classList.add("fade-top"); }')
            pg.wait_for_timeout(150)
            pg.locator('#fx-toggle').tap()          # 关
            pg.wait_for_timeout(250)
            pg.locator('#fx-toggle').tap()          # 再开
            pg.wait_for_timeout(500)
            st = pg.evaluate(
                '() => { const p=document.getElementById("fx-panel");'
                ' return {st: p.scrollTop, fade: p.classList.contains("fade-top")}; }')
            self.assertEqual(st['st'], 0, '重开之后没回到第一条（scrollTop=%d）' % st['st'])
            self.assertFalse(st['fade'], '重开之后还挂着 fade-top')
        finally:
            ctx.close()

    def test_dock_shrinks_when_viewport_shrinks(self):
        """软键盘弹起时可视区变矮 —— 限高必须跟着变（dvh 而不是 vh）。

        这是用户「编辑时找不到选项」的最常见场景：在编辑器里点 ＋，
        键盘还没收，可视区只有一半。
        """
        ctx, pg = self._touch_page(390, 380)
        try:
            m = pg.evaluate(self.MEASURE_JS)
            self.assertGreaterEqual(m['top'], 0,
                                    '矮视口下面板又跑到屏幕外: top=%d' % m['top'])
            self.assertEqual(m['oy'], 'auto')
            bad = pg.evaluate(self.REACH_JS)
            self.assertEqual(bad, [], '矮视口下这些动作点不到: %r' % bad)
            # 限高必须真的按 380 算（而不是按 CSS 里的 100vh 原始值）
            mh = pg.evaluate(
                '() => getComputedStyle(document.getElementById("fx-panel")).maxHeight')
            px = float(mh.replace('px', ''))
            self.assertLess(px, 300, '矮视口没缩短限高（maxHeight=%s）' % mh)
        finally:
            ctx.close()

# ══════════════════════════════════════════════════════════
# 20. which-key 面板同族排查：也是「bottom 锚定、向上生长」，也装不下
#
# 动作坞（#fxdock）已经踩过一次：面板向上长、没有限高、overflow 可见 →
# 装不下就直接顶到屏幕外，装的那些动作等于不存在。which-key 是同一种
# 锚定形状（`bottom: 34px`），顺手量了一遍，同样是坏的：
#
#     900×420    面板 top = -372px  28 条 leader 动作里 13 条点不到
#     800×340    面板 top = -452px  16 条点不到
#     1024×500   面板 top = -292px  10 条点不到
#
# 矮窗口 / 笔记本半屏 / 手机横屏都是常态。修完（限高 + 滚动 + j/k 自动
# 滚进视野）后 4 种尺寸全部 28/28 可达。
# ══════════════════════════════════════════════════════════

class TestWhichKeyFitsScreen(Base):
    """which-key 在各种矮窗口下不能跑到屏幕上方外面。"""

    def _open_wk(self, w, h):
        ctx = self._browser.new_context(viewport={'width': w, 'height': h})
        pg = ctx.new_page()
        pg.goto(URL + '/edit/KB', wait_until='domcontentloaded')
        pg.wait_for_timeout(3200)
        pg.evaluate('() => { const cm = document.querySelector(".CodeMirror");'
                    ' if (cm && cm.CodeMirror) cm.CodeMirror.focus(); }')
        pg.wait_for_timeout(300)
        pg.keyboard.press('Escape')
        pg.wait_for_timeout(200)
        pg.keyboard.press('Space')
        pg.wait_for_timeout(600)
        return ctx, pg

    MEASURE_JS = (
        '() => {'
        '  const wk = document.getElementById("whichkey");'
        '  if (!wk || !wk.classList.contains("open")) return {open: false};'
        '  const dp = getComputedStyle(wk);'
        '  const r = wk.getBoundingClientRect();'
        '  const rows = Array.from(wk.querySelectorAll(".wk-row"));'
        '  return {open: true, top: Math.round(r.top), h: Math.round(r.height),'
        '          oy: dp.overflowY, sh: wk.scrollHeight, ch: wk.clientHeight,'
        '          scrollable: wk.scrollHeight > wk.clientHeight, n: rows.length}; }'
    )

    REACH_JS = (
        '() => {'
        '  const wk = document.getElementById("whichkey");'
        '  const rows = Array.from(wk.querySelectorAll(".wk-row"));'
        '  wk.scrollTop = 0; const bad = [];'
        '  for (const x of rows) {'
        '    if (x.offsetTop < wk.scrollTop) wk.scrollTop = x.offsetTop;'
        '    else if (x.offsetTop + x.offsetHeight > wk.scrollTop + wk.clientHeight)'
        '      wk.scrollTop = x.offsetTop + x.offsetHeight - wk.clientHeight;'
        '    const rr = x.getBoundingClientRect();'
        '    const cx = rr.left + rr.width / 2, cy = rr.top + rr.height / 2;'
        '    const el = (cy >= 0 && cy <= innerHeight)'
        '      ? document.elementFromPoint(cx, cy) : null;'
        '    if (!(el && el.closest(".wk-row") === x))'
        '      bad.push((x.innerText || "").trim().split("\\n")[0]);'
        '  }'
        '  wk.scrollTop = 0; wk.classList.remove("fade-top");'
        '  return bad; }'
    )

    def test_whichkey_never_escapes_top_of_screen(self):
        """4 种窗口高度下面板顶边 ≥ 0，且 28 条 leader 动作每条都点得到。"""
        for label, w, h in (('正常', 1280, 900), ('矮窗口', 900, 420),
                            ('很矮', 800, 340), ('笔记本半屏', 1024, 500)):
            ctx, pg = self._open_wk(w, h)
            try:
                m = pg.evaluate(self.MEASURE_JS)
                self.assertTrue(m['open'], '%s(%dx%d) which-key 没打开' % (label, w, h))
                self.assertGreaterEqual(
                    m['top'], 0,
                    '%s(%dx%d) which-key 顶边跑到屏幕外: top=%d'
                    % (label, w, h, m['top']))
                bad = pg.evaluate(self.REACH_JS)
                self.assertEqual(bad, [],
                                 '%s(%dx%d) 这些动作点不到: %r' % (label, w, h, bad))
                # 矮窗口必须真的能滚（否则限高只是把内容裁掉了）
                if m['sh'] > m['ch']:
                    self.assertEqual(m['oy'], 'auto',
                                     '%s 面板超高但 overflow-y 不是 auto' % label)
            finally:
                ctx.close()

    def test_whichkey_keeps_selection_in_view(self):
        """键盘往下选到看不见的行时，必须自动把选中行滚进视野。"""
        ctx, pg = self._open_wk(800, 340)
        try:
            m = pg.evaluate(self.MEASURE_JS)
            self.assertTrue(m['open'])
            self.assertGreater(m['sh'], m['ch'],
                               '这个高度上没超高，测不到自动滚动: %r' % m)
            # which-key 里 j 是「今日日记」这个动作（按了就直接执行并关闭面板），
            # 移动选中项只有 ArrowDown/ArrowUp。所以这里必须按 ArrowDown。
            for _ in range(24):
                pg.keyboard.press('ArrowDown')
                pg.wait_for_timeout(90)
            r = pg.evaluate(
                '() => { const wk = document.getElementById("whichkey");'
                ' const s = wk.querySelector(".wk-row.sel");'
                ' if (!s) return {sel: null};'
                ' const sr = s.getBoundingClientRect(), wr = wk.getBoundingClientRect();'
                ' return {sel: true, visible: sr.top >= wr.top - 1 && sr.bottom <= wr.bottom + 1,'
                '         st: wk.scrollTop, fade: wk.classList.contains("fade-top")}; }')
            self.assertTrue(r['sel'], '按 ArrowDown 之后没有选中行')
            self.assertTrue(r['visible'],
                            '选中行没被滚进视野（scrollTop=%s）' % r['st'])
            self.assertGreater(r['st'], 0, '选中行往下走了但面板没滚')
            self.assertTrue(r['fade'], '滚起来之后没挂 fade-top')
        finally:
            ctx.close()


# ══════════════════════════════════════════════════════════════════════
#   中文输入法 / 全角标点 / 任务优先级 / 系统剪贴板
# ──────────────────────────────────────────────────────────────────────
#   这一组全来自用户直接在 KB 页面里报的四条：
#     ① 中文冒号 `：` 打不开命令行、两个中文 `【` 不触发引用补全
#     ② 中文输入法下敲字母再回车「完全没有响应」
#     ③ `yy` 之后去别的程序 Ctrl+V 什么都没有
#     ④ 任务页写 `p1 标题`，建出来的还是 p2
#   四条都是「按一次就暴露、看代码看不出来」的类型，必须真浏览器测。
# ══════════════════════════════════════════════════════════════════════

CJK_SCRATCH = 'a' + chr(10) + 'b' + chr(10) + 'c' + chr(10) + 'd'

TASKPAGE_SCRATCH = (
    'p2 2026-01-01 测试基准任务' + chr(10) +
    'p1 2026-01-01 高优先级任务' + chr(10)
)


class TestChineseInput(Base):
    """全角标点归一：`：` 开命令行、`／` 开搜索、`［［` / `【【` 触发补全。"""

    PAGE = '__e2e-cjk-scratch'

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1000)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        # 固定 4 行 ASCII —— 下面 :2d 的断言要对着确定内容比
        self.page.evaluate(self.CREATE_JS, [self.PAGE, CJK_SCRATCH])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2800)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = (
        'async ([name, content]) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages", {'
        '    method: "POST", headers: {"Content-Type": "application/json"},'
        '    body: JSON.stringify({name: name, content: content}), });'
        '  return r.status; }'
    )

    PURGE_JS = (
        'async (name) => {'
        '  const b = window.__KB_BASE__ + "/api/pages/" + name;'
        '  await fetch(b, {method: "DELETE"});'
        '  await fetch(b + "/versions", {method: "DELETE"});'
        '  return true; }'
    )

    EXISTS_JS = (
        'async (name) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages/" + name);'
        '  return r.status; }'
    )

    FOCUS_JS = (
        '() => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  if (!w || !w.CodeMirror) return false;'
        '  w.CodeMirror.focus(); return true; }'
    )

    CMD_STATE_JS = (
        '() => {'
        '  const el = document.getElementById("cmdline");'
        '  const open = el && el.classList.contains("open");'
        '  const p = document.getElementById("cmdline-prompt");'
        '  return {open: !!open, prefix: p ? p.textContent : null}; }'
    )

    # 编辑器里 `:` 走的是 CodeMirror vim 自己的 ex 对话框（ascii-colon-form），
    # 应用层 #cmdline 根本收不到 —— 所以这里要按两种形态分别判定。
    EX_STATE_JS = (
        '() => {'
        '  const cm = document.querySelector(".CodeMirror");'
        '  const dlg = cm && cm.querySelector(".CodeMirror-dialog");'
        '  const inp = dlg && dlg.querySelector("input");'
        '  return {open: !!dlg, text: inp ? inp.value : null}; }'
    )

    HINT_STATE_JS = (
        '() => {'
        '  const h = document.querySelector(".CodeMirror-hints");'
        '  if (!h) return {open: false, list: 0};'
        '  const items = Array.from(h.querySelectorAll("li"));'
        '  return {open: true, list: items.length,'
        '          first: items.length ? (items[0].innerText || "").trim() : null}; }'
    )

    VALUE_JS = (
        '() => document.querySelector(".CodeMirror").CodeMirror.getValue()'
    )

    def _focus(self):
        self.page.evaluate(self.FOCUS_JS)
        self.page.wait_for_timeout(200)

    # Playwright 的 insert_text 只往输入框灌 input 事件、不派发 keydown，
    # 而我们的归一化在 keydown 上 —— 必须显式派发一个真实的 KeyboardEvent。
    # target 选 CodeMirror 的隐藏输入框（真实输入法打字时事件就打在这里）。
    KEY_JS = (
        '([k, where]) => {'
        '  const el = where === "cm"'
        '    ? document.querySelector(".CodeMirror").CodeMirror.getInputField()'
        '    : document.body;'
        '  if (!el) return false;'
        '  el.focus();'
        '  el.dispatchEvent(new KeyboardEvent("keydown",'
        '    {key: k, bubbles: true, cancelable: true}));'
        '  return true; }'
    )

    def test_fullwidth_colon_opens_ex_dialog_like_ascii(self):
        """编辑器里全角 `：` 必须和 ASCII `:` 走同一条：打开 vim 的 ex 对话框。

        这一条是实测出来的语义：ASCII `:` 在编辑器里到不了应用层 ——
        CodeMirror 的 vim 在 textarea 上先吃掉它，打开 `.CodeMirror-dialog`，
        `:w` / `:q!` 都在那边执行。全角冒号如果不喂给 vim，就会变成
        「按了完全没反应」。
        """
        self._focus()
        # 先验 ASCII 的行为（作为 oracle）。这里必须用真实按键：
        # CodeMirror 的 keymap 靠 e.keyCode 查表，JS 里 new KeyboardEvent
        # 的 keyCode 恒为 0，合成事件进不了 vim 的 keymap。
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(700)
        ascii_st = self.page.evaluate(self.EX_STATE_JS)
        self.assertTrue(ascii_st['open'], 'ASCII 冒号没开 ex 对话框: %r' % (ascii_st,))
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(500)

        # 全角冒号必须一模一样（Playwright 的 press 打不出全角字符，
        # 直接派发带 key 的 KeyboardEvent —— 我们的分支只看 e.key）
        self.page.evaluate(self.KEY_JS, [chr(0xFF1A), 'cm'])
        self.page.wait_for_timeout(700)
        st = self.page.evaluate(self.EX_STATE_JS)
        self.assertTrue(st['open'], '全角冒号没开 ex 对话框: %r' % (st,))
        self.assertEqual(st['text'], '',
                         'ex 对话框初始内容该是空的: %r' % (st,))
        # 打进去的字符必须真的落进这个对话框（这是全角冒号唯一的价值：
        # 让中文用户能进入和 ASCII 一模一样的 ex 输入状态）
        self.page.keyboard.type('2d')
        self.page.wait_for_timeout(400)
        typed = self.page.evaluate(self.EX_STATE_JS)
        self.assertTrue(typed['open'], '打字过程中对话框被关掉了')
        self.assertEqual(typed['text'], '2d',
                         '按键没进 ex 对话框: %r' % (typed,))
        # 而且命令真的执行了 —— `:2d` 删掉第 2 行 'b'
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(800)
        content = self.page.evaluate(
            '() => document.querySelector(".CodeMirror").CodeMirror.getValue()')
        self.assertEqual(content, 'a' + chr(10) + 'c' + chr(10) + 'd',
                         '全角冒号进的 ex 没真的执行 :2d: %r' % (content,))

    def test_fullwidth_colon_opens_cmdline_reading_view(self):
        """阅读视图（非编辑器）里全角 `：` 与全角 `／` 都应生效。"""
        self.page.goto(URL + '/all', wait_until='domcontentloaded')
        self.page.wait_for_timeout(2200)
        self.blur()
        self.page.evaluate(self.KEY_JS, [chr(0xFF1A), 'body'])
        self.page.wait_for_timeout(500)
        st = self.page.evaluate(self.CMD_STATE_JS)
        self.assertTrue(st['open'], '阅读视图里全角冒号没开命令行')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(300)
        self.blur()
        self.page.evaluate(self.KEY_JS, [chr(0xFF0F), 'body'])  # 全角斜杠
        self.page.wait_for_timeout(500)
        st = self.page.evaluate(self.CMD_STATE_JS)
        self.assertTrue(st['open'], '阅读视图里全角斜杠没开搜索')
        self.assertEqual(st['prefix'], '/')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(300)

    def test_fullwidth_brackets_trigger_completion(self):
        """中文输入法打 `【【`（或 `［［`）必须弹补全，候选里有真实页面名。"""
        self._focus()
        # 进 insert 模式再敲全角括号（normal 模式敲括号不会插入文本）
        self.page.keyboard.press('i')
        self.page.wait_for_timeout(200)
        self.page.keyboard.insert_text(chr(0x3010) * 2)   # 【【
        self.page.wait_for_timeout(1400)
        st = self.page.evaluate(self.HINT_STATE_JS)
        self.assertTrue(st['open'], '全角 【【 没触发补全: %r' % (st,))
        self.assertGreater(st['list'], 0, '补全弹了但没有候选: %r' % (st,))
        self.assertEqual(st['list'], 40, '候选数不是 40（说明不是 show-hint 的列表）')
        # 候选列表按页面名排序，前 40 条是日期页 —— 继续敲 KB 才筛得出目标页，
        # 这一步同时验证「全角括号之后仍然能按半角继续输入并被过滤」。
        self.page.keyboard.insert_text('KB')
        self.page.wait_for_timeout(900)
        items = self.page.evaluate(
            '() => Array.from(document.querySelectorAll(".CodeMirror-hints li"))'
            '.map(x => x.innerText || "").join("|")'
        )
        self.assertIn('KB', items,
                      '敲了 KB 之后候选里还是没有 KB（说明取的不是真实页面名）')
        self.page.keyboard.press('Escape')       # 关候选框
        self.page.keyboard.press('Escape')       # 回 normal
        self.page.wait_for_timeout(300)


class TestImeNormalModePassthrough(Base):
    """中文输入法开着时在 normal 模式敲字母：要当成 vim 按键，不能插进正文。"""

    PAGE = '__e2e-ime-scratch'
    SCRATCH = ('第一行' + chr(10) + '第二行' + chr(10) + '第三行')

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1000)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, self.SCRATCH])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2800)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    STATE_JS = (
        '() => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  const c = w.CodeMirror;'
        '  return {value: c.getValue(), line: c.getCursor().line,'
        '          insert: !!(c.state.vim && c.state.vim.insertMode)}; }'
    )

    # 用 CDP 直接派发真实的 composition 事件 —— Playwright 的 keyboard
    # 无法模拟 IME 组字（它只发 keydown/keypress）。
    COMPOSE_JS = (
        '([data]) => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  const ta = w.CodeMirror.getInputField();'
        '  if (!ta) return false;'
        '  const ev = (type) => {'
        '    const e = new CompositionEvent(type, {data: data, bubbles: true});'
        '    ta.dispatchEvent(e);'
        '  };'
        '  ev("compositionstart");'
        '  ev("compositionend");'
        '  return true; }'
    )

    def _focus(self):
        self.page.evaluate(
            '() => { const w = document.querySelector(".CodeMirror");'
            ' w.CodeMirror.focus(); }')
        self.page.wait_for_timeout(200)

    def test_ascii_composition_acts_as_normal_keys(self):
        """组字结果 `j` 要当成 vim 的 j（光标下移），且不把 j 写进正文。"""
        self._focus()
        before = self.page.evaluate(self.STATE_JS)
        self.assertEqual(before['value'], self.SCRATCH, '前置状态就不对')
        self.assertFalse(before['insert'], '不该是 insert 模式')

        self.page.evaluate(self.COMPOSE_JS, ['j'])
        self.page.wait_for_timeout(700)
        after = self.page.evaluate(self.STATE_JS)
        self.assertEqual(after['value'], self.SCRATCH,
                         '组字结果被写进了正文: %r' % after['value'])
        self.assertEqual(after['line'], before['line'] + 1,
                         'j 没被当成下移（光标 %d → %d）'
                         % (before['line'], after['line']))

    def test_cjk_composition_does_not_move_cursor(self):
        """真中文（选字了）不能被当成按键 —— 光标不该因为 `中文` 而下移。"""
        self._focus()
        before = self.page.evaluate(self.STATE_JS)
        self.page.evaluate(self.COMPOSE_JS, ['中文'])
        self.page.wait_for_timeout(600)
        after = self.page.evaluate(self.STATE_JS)
        self.assertEqual(after['line'], before['line'],
                         '真中文被当成按键，光标动了')
        self.assertNotIn('中文', after['value'],
                         'normal 模式下的组字不该把中文插进正文')


class TestYySystemClipboard(Base):
    """`yy` 必须同时写进系统剪贴板，否则跨程序粘贴完全失效。"""

    PAGE = '__e2e-yyclip-scratch'
    SCRATCH = '一 第一行' + chr(10) + '二 第二行'

    def setUp(self):
        super().setUp()
        # 剪贴板读取需要授权
        try:
            self.page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
        except Exception:
            pass
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1000)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, self.SCRATCH])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='domcontentloaded')
        self.page.wait_for_timeout(2800)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    CLIP_JS = (
        'async () => {'
        '  try { return await navigator.clipboard.readText(); }'
        '  catch (e) { return "__denied__:" + e.name; } }'
    )

    def _focus(self):
        self.page.evaluate(
            '() => { const w = document.querySelector(".CodeMirror");'
            ' w.CodeMirror.focus(); w.CodeMirror.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(250)

    def test_yy_writes_to_system_clipboard(self):
        """yy 复制第一行 → navigator.clipboard.readText() 能读到那一行。"""
        self._focus()
        # 先写一个哨兵值，确认稍后读到的是 yy 的结果而不是原来的内容
        self.page.evaluate(
            'async () => { await navigator.clipboard.writeText("__sentinel__"); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.press('y')
        self.page.keyboard.press('y')
        self.page.wait_for_timeout(700)
        got = self.page.evaluate(self.CLIP_JS)
        self.assertNotEqual(got, '__sentinel__',
                            'yy 没写剪贴板（还是哨兵值）')
        self.assertIn('第一行', got,
                      '剪贴板内容不是 yy 复制的那行: %r' % (got,))
        # 正文没被改动（yy 不该改文本）
        self.assertEqual(
            self.page.evaluate('() => document.querySelector(".CodeMirror")'
                               '.CodeMirror.getValue()'),
            self.SCRATCH)

    def test_yiw_writes_word_to_system_clipboard(self):
        """yiw 只复制一个词，同样要进系统剪贴板。"""
        self._focus()
        self.page.evaluate(
            'async () => { await navigator.clipboard.writeText("__sentinel__"); }')
        self.page.wait_for_timeout(200)
        # 光标放到第一行第二个词上
        self.page.evaluate(
            '() => { const c = document.querySelector(".CodeMirror").CodeMirror;'
            ' c.setCursor({line: 0, ch: 3}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.press('y')
        self.page.keyboard.press('i')
        self.page.keyboard.press('w')
        self.page.wait_for_timeout(700)
        got = self.page.evaluate(self.CLIP_JS)
        self.assertNotEqual(got, '__sentinel__', 'yiw 没写剪贴板')
        self.assertIn('第一行', got, 'yiw 复制的不是那个词: %r' % (got,))
        self.assertLessEqual(len(got.strip()), 8,
                             'yiw 复制了整行而不只是词: %r' % (got,))


class TestTodoWeekGroups(Base):
    """任务页：按周分组（周一起点）+ 去重（完成状态 + 标题 + 日期）。"""

    PAGE = '__e2e-todoweek'

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(700)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(300)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        finally:
            super().tearDown()

    def _render(self, content):
        name = self.PAGE
        self.page.evaluate(self.PURGE_JS, name)
        self.page.evaluate(self.CREATE_JS, [name, content])
        self.page.goto(URL + '/todo', wait_until='networkidle')
        self.page.wait_for_timeout(2200)
        self.page.evaluate("(n) => localStorage.setItem('kb-task-page-current', n)", name)
        self.page.reload(wait_until='networkidle')
        self.page.wait_for_timeout(2400)
        return self.page.evaluate(
            "() => ({ count: (document.querySelector('#todo-count')||{}).textContent,"
            "  groups: [...document.querySelectorAll('#todo-body .row-group')].map(e => e.textContent.trim()),"
            "  titles: [...document.querySelectorAll('#todo-body .task-title')].map(e => e.textContent.trim()) })")

    def test_week_starts_on_monday(self):
        """每组标题里的日期区间必须以**周一**开头。

        实测踩过：第一版用 (n+4)%7，把周日当成一周的第一天，
        2026-12-13（周日）被分进了「下周」。正确的是 (n+3)%7。
        """
        import datetime
        today = datetime.date.today()
        # 用「明天」：今天会落进「今天」组，明天才进周分组。
        # 周日时的明天是下周一，所以断言里用 <= 而不是相等。
        tomorrow = today + datetime.timedelta(days=1)
        r = self._render('p2 %s 未来的任务\n' % tomorrow.isoformat())
        # 只验带日期区间的分组（本周/下周）；「第 N 周」只有周序号，不比日期
        weeks = [g for g in r['groups'] if '~' in g]
        self.assertTrue(weeks, '应该有周分组，实际 %r' % r['groups'])
        for g in weeks:
            # 标题形如「本周（12-07~12-13） · 1」→ 只取括号里的区间
            rng = g.split('（')[1].split('）')[0]
            lo, hi = rng.split('~')
            lo = datetime.date(today.year, int(lo.split('-')[0]), int(lo.split('-')[1]))
            hi = datetime.date(today.year, int(hi.split('-')[0]), int(hi.split('-')[1]))
            self.assertEqual(lo.weekday(), 0,
                             '周分组起点应该是周一，实际 %s 是 %s' % (lo, lo.strftime('%A')))
            self.assertEqual((hi - lo).days, 6,
                             '周分组应该正好 7 天，实际 %s~%s' % (lo, hi))
            self.assertLessEqual(lo, today, '今天 %s 不该落在还没到的周里（%s）' % (today, lo))

    def test_dedupe_keeps_distinct_dates(self):
        """完全相同的任务去重；同标题不同日期的是不同任务，都保留。"""
        r = self._render(
            'p2 2099-01-05 重复的任务\n'
            'p2 2099-01-05 重复的任务\n'
            'p1 2099-01-05 同名不同日期\n'
            'p1 2099-01-06 同名不同日期\n')
        self.assertIn('去重 1', r['count'], '应该报告去重 1 条，实际 %r' % r['count'])
        dup = [t for t in r['titles'] if t.startswith('重复的任务')]
        same = [t for t in r['titles'] if t.startswith('同名不同日期')]
        self.assertEqual(len(dup), 1, '完全相同的任务应只留一条，实际 %r' % dup)
        self.assertEqual(len(same), 2, '同标题不同日期应都保留，实际 %r' % same)


class TestQuickAddTaskPriority(Base):
    """任务快捷添加：输入框里带优先级必须生效，不能永远 p2。"""

    PAGE = '__e2e-taskpri-scratch'
    BASE_CONTENT = TASKPAGE_SCRATCH

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, self.BASE_CONTENT])
        # 让 /todo 用我们的临时任务页
        self.page.evaluate(
            '(name) => { localStorage.setItem("kb-task-page", name);'
            ' localStorage.setItem("kb-task-page-current", name); }', self.PAGE)
        self.page.goto(URL + '/todo', wait_until='domcontentloaded')
        self.page.wait_for_timeout(2600)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(
                '() => { localStorage.removeItem("kb-task-page");'
                ' localStorage.removeItem("kb-task-page-current"); }')
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    CONTENT_JS = (
        'async (name) => {'
        '  const r = await fetch(window.__KB_BASE__ + "/api/pages/" + name);'
        '  const j = await r.json(); return j.content || ""; }'
    )

    ADD_JS = (
        'async (text) => {'
        "  const btn = document.querySelector('[data-act=\"addtask\"]');"

        '  if (!btn) return "no-button";'
        '  btn.click();'
        '  await new Promise(r => setTimeout(r, 450));'
        '  const inp = document.getElementById("pick-input");'
        '  if (!inp) return "no-input";'
        '  inp.value = text;'
        '  inp.dispatchEvent(new KeyboardEvent("keydown",'
        '    {key: "Enter", bubbles: true}));'
        '  await new Promise(r => setTimeout(r, 1200));'
        '  return "ok"; }'
    )

    def test_explicit_p1_is_honoured(self):
        """输入 `p1 写文档` → 落库的那一行必须以 `p1 ` 开头。"""
        st = self.page.evaluate(self.ADD_JS, 'p1 写文档')
        self.assertEqual(st, 'ok', '添加入口不工作: %r' % st)
        content = self.page.evaluate(self.CONTENT_JS, self.PAGE)
        lines = [l for l in content.split(chr(10)) if '写文档' in l]
        self.assertTrue(lines, '新任务没写进任务页: %r' % content)
        self.assertTrue(lines[-1].startswith('p1 '),
                        '写了 p1 却落成其它优先级: %r' % lines[-1])

    def test_lowercase_and_bare_digit_priority(self):
        """`3 修脚本` 与 `P4 打杂` 也要归一到 p3 / p4。"""
        for text, want in (('3 修脚本', 'p3'), ('P4 打杂', 'p4')):
            st = self.page.evaluate(self.ADD_JS, text)
            self.assertEqual(st, 'ok', '添加入口不工作: %r' % st)
            content = self.page.evaluate(self.CONTENT_JS, self.PAGE)
            title = text.split(' ', 1)[1]
            lines = [l for l in content.split(chr(10)) if title in l]
            self.assertTrue(lines, '任务没写进去: %r' % content)
            self.assertTrue(lines[-1].startswith(want + ' '),
                            '%r 应该落成 %s，实际: %r' % (text, want, lines[-1]))

    def test_no_priority_still_defaults_to_p2(self):
        """没写优先级时仍旧默认 p2（别把默认值一起改坏）。"""
        st = self.page.evaluate(self.ADD_JS, '随手记一条')
        self.assertEqual(st, 'ok', '添加入口不工作: %r' % st)
        content = self.page.evaluate(self.CONTENT_JS, self.PAGE)
        lines = [l for l in content.split(chr(10)) if '随手记一条' in l]
        self.assertTrue(lines, '任务没写进去: %r' % content)
        self.assertTrue(lines[-1].startswith('p2 '),
                        '默认优先级不是 p2: %r' % lines[-1])

class TestTodoPageJumpToEdit(Base):
    """任务页上的「编辑任务页」按钮 —— KB 页 BUG 段原话：
    「要在任务那个页面加一个跳转到编辑的按钮」。

    任务页本质就是一个普通页面（每行一条任务语法），批量改（调优先级、
    补 due/rec、删旧任务）只能进编辑器。原来要从侧边栏找到那个页面再点
    编辑，路径太长。
    """

    PAGE = '__e2e-todoedit-scratch'
    BODY = ('p1 2026-01-01 高优先级' + chr(10) +
            'p2 2026-01-01 普通任务' + chr(10))

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, self.BODY])
        self.page.evaluate(
            '(name) => { localStorage.setItem("kb-task-page", name);'
            ' localStorage.setItem("kb-task-page-current", name); }', self.PAGE)
        self.page.goto(URL + '/todo', wait_until='domcontentloaded')
        self.page.wait_for_timeout(2600)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(500)
            self.page.evaluate(
                '() => { localStorage.removeItem("kb-task-page");'
                ' localStorage.removeItem("kb-task-page-current"); }')
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    STATE_JS = (
        '() => {'
        '  const w = document.querySelector(".CodeMirror");'
        '  return {path: location.pathname,'
        '          editing: !!(window.state && window.state.editing),'
        '          name: document.getElementById("ed-name")'
        '                  ? document.getElementById("ed-name").textContent : null,'
        '          value: w && w.CodeMirror ? w.CodeMirror.getValue() : null}; }'
    )

    def test_button_opens_editor_with_task_page_content(self):
        """点「编辑任务页」→ 进 /edit/<任务页>，且缓冲区就是任务页原文。"""
        base = self.base_path()
        btn = self.page.locator('[data-act="edit-taskpage"]')
        self.assertEqual(btn.count(), 1, '任务页上没有「编辑任务页」按钮')
        btn.click()
        self.page.wait_for_timeout(2500)
        st = self.page.evaluate(self.STATE_JS)
        self.assertEqual(st['path'], base + '/edit/' + self.PAGE,
                         '没进到这个任务页的编辑器: %r' % (st,))
        self.assertTrue(st['editing'], '没进编辑态')
        self.assertEqual(st['name'], self.PAGE, '编辑器标题不是任务页名')
        self.assertEqual(st['value'], self.BODY,
                         '缓冲区不是任务页原文: %r' % (st['value'],))


# ══════════════════════════════════════════════════════════
# 30. 分屏（:vsplit / :split / <C-w>）
#
# 用户原话：「加分屏，不添加按钮而是绑定快捷键，类似文件管理器分屏是 F3」。
# 文件管理器分屏看的是**两个不同的目录**，所以这里必须支持两个不同页面，
# 而不只是「同一页看两处」的假分屏。
# ══════════════════════════════════════════════════════════

class TestEditorSplit(Base):
    PAGE = '__e2e-split-a'
    PAGE2 = '__e2e-split-b'

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        self.api('POST', '/pages', {'name': self.PAGE,
                                    'content': 'alpha one\nbeta two\ngamma three\ndelta four'})
        self.api('POST', '/pages', {'name': self.PAGE2,
                                    'content': 'second A\nsecond B'})

    def tearDown(self):
        try:
            for n in (self.PAGE, self.PAGE2):
                self.api('DELETE', '/pages/' + n)
                self.api('DELETE', '/pages/' + n + '/versions')
        except Exception:
            pass
        super().tearDown()

    # ── 工具 ────────────────────────────────────────────────
    def api(self, method, path, body=None):
        js = """async ([method, path, body]) => {
          const opts = {method, headers: {'Content-Type': 'application/json'}};
          if (body) opts.body = JSON.stringify(body);
          const r = await fetch(window.__KB_BASE__ + '/api' + path, opts);
          return {status: r.status, text: (await r.text()).slice(0, 200)};
        }"""
        return self.page.evaluate(js, [method, path, body])

    def api_json(self, path):
        js = """async (path) => {
          const r = await fetch(window.__KB_BASE__ + '/api' + path);
          return r.ok ? await r.json() : null;
        }"""
        return self.page.evaluate(js, path)

    def open_editor(self, name=None):
        self.page.goto(URL + '/edit/' + (name or self.PAGE), wait_until='networkidle')
        self.page.wait_for_timeout(2600)

    def ex(self, cmd, wait=900):
        self.page.evaluate('() => window.cm && window.cm.focus()')
        self.page.wait_for_timeout(120)
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(280)
        self.page.keyboard.type(cmd)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(wait)

    def split_state(self):
        """分屏的客观状态：窗口数、当前窗口、两栏各自的尺寸与内容。"""
        return self.page.evaluate("""() => {
          const ps = window.panes || [];
          const rect = (cm) => {
            const b = cm.getWrapperElement().getBoundingClientRect();
            return [Math.round(b.width), Math.round(b.height)];
          };
          return {
            n: ps.length,
            act: window.actPane,
            names: ps.map(p => p.name),
            linked: ps.length > 1 ? !!ps[1].linked : null,
            values: ps.map(p => p.cm.getValue()),
            sizes: ps.map(p => rect(p.cm)),
            wrapClass: document.getElementById('ed-wrap').className,
            pane1Hidden: document.getElementById('ed-pane-1').hidden,
            visible: ps.map(p => !!p.cm.getWrapperElement().offsetParent),
            editing: !!window.state.editing,
            toast: (document.getElementById('toast').innerText || '').trim(),
          };
        }""")

    # ── 1. 开窗 ──────────────────────────────────────────────
    def test_vsplit_opens_two_real_windows(self):
        """:vsplit 之后必须是**两块真的编辑器**，不是一条装饰边框。

        判据：两栏都有非零宽高、都在视口里可见、内容一致（同一个文件）。
        """
        self.open_editor()
        before = self.split_state()
        self.assertEqual(before['n'], 1, '起始就应该是单栏')
        self.ex('vsplit')
        st = self.split_state()
        self.assertEqual(st['n'], 2, ':vsplit 没开第二个窗口')
        self.assertTrue(st['editing'], '开分屏后不该退出编辑态')
        self.assertFalse(st['pane1Hidden'], '第二个窗口容器还是 hidden')
        self.assertIn('split-v', st['wrapClass'], '没切成左右分栏布局')
        for i, (w, h) in enumerate(st['sizes']):
            self.assertTrue(w > 200 and h > 200,
                            '第 %d 栏尺寸异常 %s（分屏没真正占位）' % (i, (w, h)))
            self.assertTrue(st['visible'][i], '第 %d 栏不可见' % i)
        self.assertEqual(st['values'][0], st['values'][1],
                         '默认 :vsplit 应该是同一个文件两个窗口')
        self.assertTrue(st['linked'], '同一文件分屏应该走 linkedDoc（共享撤销历史）')
        self.assertIn('分屏', st['toast'])

    def test_vsplit_same_file_shares_edits_and_undo(self):
        """同文件分屏：一栏改，另一栏立刻看到；undo 也能穿过分屏期间的编辑。"""
        self.open_editor()
        self.ex('vsplit')
        # 在 1 号窗口把 beta 那行改掉
        self.page.evaluate('() => { const c = window.panes[1].cm;'
                           ' c.focus(); c.setCursor({line: 1, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('EDITED-')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(500)
        line0 = self.page.evaluate('() => window.panes[0].cm.getLine(1)')
        line1 = self.page.evaluate('() => window.panes[1].cm.getLine(1)')
        self.assertEqual(line0, 'EDITED-beta two',
                         '0 号窗口没跟着变，等于两个窗口不是同一个文件')
        self.assertEqual(line1, 'EDITED-beta two')
        # 在 0 号窗口 undo，1 号也应该回到原文
        self.page.evaluate('() => window.panes[0].cm.undo()')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate('() => window.panes[1].cm.getLine(1)'),
                         'beta two', 'undo 没穿过分屏（撤销历史没共享）')

    def test_vsplit_other_page_shows_its_own_content(self):
        """`:vsplit <另一页>` = 文件管理器式两栏对照，两栏内容各是各的。"""
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        st = self.split_state()
        self.assertEqual(st['n'], 2)
        self.assertEqual([n.lower() for n in st['names']],
                         [self.PAGE.lower(), self.PAGE2.lower()],
                         '两栏的页面名不对: %r' % (st['names'],))
        self.assertFalse(st['linked'], '两个不同页面不该共享文档')
        self.assertEqual(st['values'][0].split('\n')[0], 'alpha one')
        self.assertEqual(st['values'][1].split('\n')[0], 'second A',
                         '第二栏没加载它自己的页面内容')
        # 改第二栏，第一栏不该被带着改
        self.page.evaluate('() => { const c = window.panes[1].cm;'
                           ' c.focus(); c.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('ZZ-')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate('() => window.panes[0].cm.getLine(0)'),
                         'alpha one', '两个不同页面被串改了')

    # ── 2. 切窗口 ────────────────────────────────────────────
    def test_ctrl_w_w_switches_active_window_and_focus(self):
        """<C-w>w 必须**真的**换焦点，不能只换个边框颜色。

        判据：act 变了 + document.activeElement 在另一块编辑器的输入域里。
        """
        self.open_editor()
        self.ex('vsplit')
        self.assertEqual(self.split_state()['act'], 1, '新开的窗口应该是当前窗口')
        self.page.evaluate('() => window.panes[1].cm.focus()')
        self.page.wait_for_timeout(150)
        self.key('Control+w')
        self.page.wait_for_timeout(200)
        self.key('w')
        self.page.wait_for_timeout(500)
        st = self.split_state()
        self.assertEqual(st['act'], 0, '<C-w>w 没切到另一栏')
        focused = self.page.evaluate(
            '() => document.activeElement === window.panes[0].cm.getInputField()')
        self.assertTrue(focused, '<C-w>w 之后焦点还在原来那一栏')

    def test_click_on_other_pane_switches_active(self):
        """鼠标点另一栏也要切窗口（vim 里点窗口就是切窗口）。"""
        self.open_editor()
        self.ex('vsplit')
        self.page.evaluate("""() => window.panes[0].cm.getWrapperElement()
            .dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))""")
        self.page.wait_for_timeout(400)
        st = self.split_state()
        self.assertEqual(st['act'], 0, '点了 0 号窗口但当前窗口没变')
        self.assertEqual(
            self.page.evaluate('() => document.getElementById("sl-name").textContent'),
            self.PAGE, '状态栏名字没跟着切')

    # ── 3. 关窗 ──────────────────────────────────────────────
    def test_close_refuses_when_other_pane_dirty_then_bang_force_closes(self):
        """另一栏有未保存改动时 :close 必须拦（并且告诉用户怎么办），:close! 才丢。"""
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        self.page.evaluate('() => { const c = window.panes[1].cm;'
                           ' c.focus(); c.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('X')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        self.ex('close')
        st = self.split_state()
        self.assertEqual(st['n'], 2, ':close 在有脏改动时也把窗口关了（会静默丢改动）')
        self.assertIn('未保存', st['toast'])
        # :close! 才真的关
        self.ex('close!')
        st = self.split_state()
        self.assertEqual(st['n'], 1, ':close! 没关掉')
        self.assertTrue(st['pane1Hidden'], '关窗后容器还占着位置')
        self.assertNotIn('split', st['wrapClass'], '关窗后布局没退回单栏')

    # ── 4. 保存 ──────────────────────────────────────────────
    def test_wa_saves_both_pages_to_disk(self):
        """:wa 在两个不同页面的分屏里必须**两面都存**，而且是真写到磁盘。"""
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        self.page.evaluate('() => { const c = window.panes[0].cm;'
                           ' c.focus(); c.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('AAA-')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(300)
        self.page.evaluate('() => { const c = window.panes[1].cm;'
                           ' c.focus(); c.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('BBB-')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(300)
        self.ex('wa', wait=2500)
        a = self.api_json('/pages/' + self.PAGE)
        b = self.api_json('/pages/' + self.PAGE2)
        self.assertEqual(a['content'].split('\n')[0], 'AAA-alpha one',
                         ':wa 没存第一栏')
        self.assertEqual(b['content'].split('\n')[0], 'BBB-second A',
                         ':wa 没存第二栏')
        st = self.split_state()
        self.assertEqual(st['n'], 2, ':wa 之后窗口不该消失')

    # ── 5. 布局 ──────────────────────────────────────────────
    def test_split_is_horizontal(self):
        """:split 是上下两栏（高度各占一半），宽度还是满的。"""
        self.open_editor()
        self.ex('split')
        st = self.split_state()
        self.assertEqual(st['n'], 2, ':split 没开窗口')
        self.assertIn('split-h', st['wrapClass'], ':split 没切成上下布局')
        (w0, h0), (w1, h1) = st['sizes']
        self.assertTrue(w0 > 600 and w1 > 600, '上下分屏宽度应该还是整宽: %s' % (st['sizes'],))
        self.assertTrue(h0 > 100 and h1 > 100, '上下两栏高度太小: %s' % (st['sizes'],))

    # ── 6. leader ────────────────────────────────────────────
    def test_leader_w_group_and_opens_split(self):
        """LazyVim 里 space w 是窗口组；这里必须同语义（不是「保存」）。

        「保存」被让到 space W —— 少一个一键保存就等于体验退化，
        所以顺便断言那个键还在。
        """
        self.open_editor()
        self.blur()
        rows = self.which_key('w')
        keys = {r['k']: r['label'] for r in rows}
        self.assertIn('v', keys, 'space w 之后没有 v（竖分屏）')
        self.assertIn('s', keys, 'space w 之后没有 s（横分屏）')
        self.assertIn('w', keys, 'space w 之后没有 w（切窗口）')
        self.assertIn('c', keys, 'space w 之后没有 c（关窗）')
        self.assertIn('分屏', keys['v'], 'space w v 的描述不像分屏: %r' % keys['v'])
        self.key('Escape')
        self.page.wait_for_timeout(300)
        # space w v 真的开分屏
        self.blur()
        self.key(' ')
        self.page.wait_for_timeout(300)
        self.key('w')
        self.page.wait_for_timeout(300)
        self.key('v')
        self.page.wait_for_timeout(900)
        self.assertEqual(self.split_state()['n'], 2, 'space w v 没开分屏')
        # 保存键挪到 space W 之后仍然在
        rows2 = self.which_key()
        top = {r['k']: r['label'] for r in rows2}
        self.assertIn('W', top, 'space W（保存）没了 —— 保存键不该消失')
        self.assertIn('保存', top['W'])

    # ── 7. 退出 ──────────────────────────────────────────────
    def test_qbang_exits_and_drops_split(self):
        """:q! 在分屏 + 两栏都脏时应该直接退出编辑态并收掉分屏。"""
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        for i in (0, 1):
            self.page.evaluate(
                '() => { const c = window.panes[%d].cm; c.focus();'
                ' c.setCursor({line: 0, ch: 0}); }' % i)
            self.page.wait_for_timeout(200)
            self.page.keyboard.type('i')
            self.page.keyboard.type('Q')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(300)
        self.ex('q')
        st = self.split_state()
        self.assertTrue(st['editing'], '两栏都脏时 :q 不该放行')
        self.ex('q!', wait=1600)
        st = self.split_state()
        self.assertFalse(st['editing'], ':q! 没退出编辑态')
        self.assertEqual(st['n'], 1, ':q! 之后分屏没被收掉')

    # ── 8. 静默丢改动的回归（这条是全轮最重要的） ────────────
    def test_save_on_leave_saves_the_dirty_pane_not_the_active_one(self):
        """另一栏脏、当前窗口干净时选「保存并继续」—— 必须存**脏的那栏**。

        原先 guardDirtyNav 里是 saveEditor()（只存当前窗口）。当前窗口恰好
        是干净那栏时，存了个 no-op 就照常导航，脏那栏的改动随分屏一起消失。
        实测磁盘上仍是原内容 —— 与甘特拖拽同一类：用户说了「保存」，
        结果什么都没存上。
        """
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        # 在 1 号窗口（PAGE2）制造改动
        self.page.evaluate('() => { const c = window.panes[1].cm;'
                           ' c.focus(); c.setCursor({line: 0, ch: 0}); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.type('i')
        self.page.keyboard.type('KEEP-')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(300)
        # 切到 0 号窗口（干净的那一栏）
        self.page.evaluate("""() => window.panes[0].cm.getWrapperElement()
            .dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))""")
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate('() => window.panes.map(p => p.dirty)'),
                         [False, True], '前置条件不对：应该是「当前干净、另一栏脏」')
        # 触发离开编辑态 → 弹询问 → 选「保存并继续」
        self.page.evaluate('() => { navigate("page", "KB"); }')
        self.page.wait_for_timeout(800)
        pick = "document.querySelector('#pick-list .row[data-pick=\"w\"]')"
        self.assertIsNotNone(self.page.evaluate('() => ' + pick),
                             '没有弹「有未保存改动」的询问框')
        self.page.evaluate('() => ' + pick + '.click()')
        self.page.wait_for_timeout(3000)
        b = self.api_json('/pages/' + self.PAGE2)
        self.assertEqual(b['content'].split('\n')[0], 'KEEP-second A',
                         '另一栏的改动没存上（静默丢改动）')

    # ── 8.5 焦点即当前窗口 ──────────────────────────────────
    def test_focus_moves_active_window_without_mouse(self):
        """不经过鼠标、只用 focus() 也要切当前窗口。

        vim 的规则是「谁有光标谁接收命令」。只靠 mousedown 切的话，
        插件/脚本切标签页之后，代码以为在 1 号窗口、实际焦点已在 0 号，
        `dd` 就删到另一栏去了（实测：折行折到了另一栏）。
        """
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        self.page.evaluate('() => window.panes[1].cm.focus()')
        self.page.wait_for_timeout(300)
        self.assertEqual(self.split_state()['act'], 1)
        self.page.evaluate('() => window.panes[0].cm.focus()')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.split_state()['act'], 0,
                         'focus() 没切当前窗口，之后按键会落到错的那栏')
        # dd 必须删 0 号那栏的第一行
        self.page.keyboard.type('dd')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate('() => window.panes[0].cm.getLine(0)'),
                         'beta two', 'dd 没删到当前窗口')
        self.assertEqual(self.page.evaluate('() => window.panes[1].cm.getLine(0)'),
                         'second A', 'dd 删到了另一栏')

    # ── 8.6 打开分屏期间不留空窗期 ───────────────────────────
    def test_vsplit_other_page_has_content_before_window_exists(self):
        """`:vsplit <页>` 必须**先取内容、再建窗口**。

        原来顺序反了：先建空窗口、异步填内容。中间那段空窗期里用户
        一打字，内容到达时 setValue 就把用户打的字抹掉；反过来若这期间
        按了 :wa，磁盘上会只剩用户刚敲的那几个字（实测：原本 2 行的
        页面被写成 'BBB-'）。两次都丢数据。
        """
        self.open_editor()
        # openSplit 返回 promise，等它 resolve 之后再检查 —— 此刻窗口才存在
        got = self.page.evaluate("""() => openSplit('%s', 'v').then(() => ({
            panes: window.panes.length,
            content: window.panes[1].cm.getValue(),
            name: window.panes[1].name
        }))""" % self.PAGE2)
        self.assertEqual(got['panes'], 2)
        self.assertEqual(got['name'], self.PAGE2)
        self.assertEqual(got['content'], 'second A\nsecond B',
                         '窗口建出来时内容就已经在里面（不能有空的中间态）')
        # 连带：这一栏一开出来就必须是干净的，否则 :close 会被拦
        self.assertFalse(self.page.evaluate('() => !window.panes[1].cm.isClean()'),
                         '新开的栏一出来就是脏的 → :close 会被拦住')

    # ── 9. 不串页 ────────────────────────────────────────────
    def test_reopen_editor_after_split_has_no_stale_pane(self):
        """退出再进编辑态，不能把上一次分屏的**另一页**留在 1 号窗口里。"""
        self.open_editor()
        self.ex('vsplit ' + self.PAGE2, wait=1600)
        self.ex('q')
        st = self.split_state()
        self.assertFalse(st['editing'])
        # 再进另一页的编辑态
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2600)
        st = self.split_state()
        self.assertEqual(st['n'], 1, '重新进编辑态还留着旧分屏')
        self.assertEqual(st['values'][0].split('\n')[0], 'alpha one',
                         '编辑器里不是刚打开的页面')


# ══════════════════════════════════════════════════════════
# 31. 甘特图拖拽写回（frappe-gantt → 任务页那一行）
#
# 原来 on_date_change 根本没接：用户拖了半天，一刷新条子回原地，
# 磁盘上什么都没变 —— 又是「用户以为存了、其实没存」那一类。
# 这里断言的全是**磁盘上的那一行**，不是 toast。
# ══════════════════════════════════════════════════════════

class TestGanttDragWriteBack(Base):
    PAGE = '__e2e-gantt-scratch'
    NO_DUE = 'p1 2026-01-05 无截止任务\np2 2026-01-05 第二条 due:2026-01-12\n'
    WITH_DUE = 'p1 2026-01-05 有截止 due:2026-01-09\np2 2026-01-05 第二条 due:2026-01-12\n'

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(
            '(n) => { localStorage.setItem("kb-task-page", n);'
            ' localStorage.setItem("kb-task-page-current", n); }', self.PAGE)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(
                '() => { localStorage.removeItem("kb-task-page");'
                ' localStorage.removeItem("kb-task-page-current"); }')
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS
    READ_JS = ('async (n) => { const r = await fetch(window.__KB_BASE__ + '
               '"/api/pages/" + n); return (await r.json()).content; }')
    PUT_JS = ('async ([n, c]) => { await fetch(window.__KB_BASE__ + "/api/pages/" + n,'
              ' {method: "PUT", headers: {"Content-Type": "application/json"},'
              '  body: JSON.stringify({content: c})}); }')

    def open_gantt(self, body, mode='Day'):
        self.page.evaluate(self.CREATE_JS, [self.PAGE, body])
        self.page.goto(URL + '/gantt', wait_until='domcontentloaded')
        self.page.wait_for_timeout(2600)
        self.page.select_option('#gantt-mode', mode)
        self.page.wait_for_timeout(1300)

    def drag_first_bar(self, dx=200):
        box = self.page.locator('.bar-wrapper').first.bounding_box()
        cx, cy = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        self.page.mouse.move(cx, cy)
        self.page.mouse.down()
        for i in range(1, 21):
            self.page.mouse.move(cx + i * dx / 20, cy)
            self.page.wait_for_timeout(15)
        self.page.mouse.up()
        self.page.wait_for_timeout(2400)
        return self.page.evaluate(
            '() => document.getElementById("toast").textContent')

    def test_drag_bar_writes_dates_back_to_the_page(self):
        """横拖整条 → 起始日期和 due 都写到磁盘上，刷新不回弹。

        这是最核心的一条：拖拽要真的落到文件里。vendor 传给回调的是
        Date 对象，第一版把它当 'YYYY-MM-DD' 字符串判断，每次都被
        当成「日期没变」，一条都不写。
        """
        self.open_gantt(self.WITH_DUE)
        before = self.page.evaluate(self.READ_JS, self.PAGE)
        toast = self.drag_first_bar()
        after = self.page.evaluate(self.READ_JS, self.PAGE)
        self.assertNotEqual(after, before, '拖拽后磁盘内容没变（写回没生效）')
        line0 = after.split('\n')[0]
        self.assertIn('有截止', line0)
        self.assertRegex(line0, r'^p1 \d{4}-\d{2}-\d{2} 有截止 due:\d{4}-\d{2}-\d{2}$')
        self.assertNotIn('2026-01-05', line0, '起始日期没变')
        self.assertEqual(after.split('\n')[1], self.WITH_DUE.split('\n')[1],
                         '不该动到别的行: %r' % after)
        self.assertIn('已写回', toast)
        # 刷新之后位置也得是新的（不是只在内存里改了）
        self.page.goto(URL + '/gantt', wait_until='domcontentloaded')
        self.page.wait_for_timeout(2400)
        self.assertEqual(self.page.evaluate(self.READ_JS, self.PAGE), after,
                         '刷新后磁盘上又不是新日期了')

    def test_no_due_task_keeps_having_no_due_when_just_moved(self):
        """无 due 的任务只横拖（不改时长）→ 只改起始日期，不许偷偷补 due。

        甘特对「没有截止日期」是按「起点 + 1 天」画的。如果拖拽照着这个
        框写回 due:，等于把「没有截止日期」这个事实改掉了。
        """
        self.open_gantt(self.NO_DUE)
        self.drag_first_bar()
        line0 = self.page.evaluate(self.READ_JS, self.PAGE).split('\n')[0]
        self.assertIn('无截止任务', line0)
        self.assertNotIn('due:', line0, '本来没有 due，拖一下却被补上了: %r' % line0)
        self.assertNotIn('2026-01-05', line0)

    def test_resize_right_handle_sets_due(self):
        """拉右把手（真的在改时长）→ 这时才该写 due:。"""
        self.open_gantt(self.NO_DUE)
        handle = self.page.locator('.bar-wrapper').first.locator('.handle.right')
        box = handle.bounding_box()
        cx, cy = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        self.page.mouse.move(cx, cy)
        self.page.mouse.down()
        for i in range(1, 21):
            self.page.mouse.move(cx + i * 10, cy)
            self.page.wait_for_timeout(15)
        self.page.mouse.up()
        self.page.wait_for_timeout(2400)
        line0 = self.page.evaluate(self.READ_JS, self.PAGE).split('\n')[0]
        self.assertIn('due:', line0, '拉长之后没写 due: %r' % line0)
        self.assertRegex(line0,
                         r'^p1 \d{4}-\d{2}-\d{2} 无截止任务 due:\d{4}-\d{2}-\d{2}$')

    def test_rec_and_links_survive_the_rewrite(self):
        """改日期不能吃掉 rec: / [[链接]] / 标题里的空格。"""
        body = ('p1 2026-01-05 有周期 [[某页]] 的活 due:2026-01-09 rec:1w\n'
                'p2 2026-01-05 第二条 due:2026-01-12\n')
        self.open_gantt(body)
        self.drag_first_bar()
        line0 = self.page.evaluate(self.READ_JS, self.PAGE).split('\n')[0]
        self.assertIn('[[某页]]', line0, '链接被吃掉了: %r' % line0)
        self.assertIn('rec:1w', line0, 'rec 被吃掉了: %r' % line0)
        self.assertRegex(line0, r'due:\d{4}-\d{2}-\d{2} rec:1w$')

    def test_refuses_when_the_line_changed_meanwhile(self):
        """拖拽期间那一行被别处改过 → 拒写，并且不覆盖别人的改动。

        写到错的行上比没写更糟：用户会以为自己的改动已经保存，
        而别人的改动却没了。
        """
        self.open_gantt(self.WITH_DUE)
        cur = self.page.evaluate(self.READ_JS, self.PAGE)
        self.page.evaluate(self.PUT_JS,
                           [self.PAGE, cur.replace('有截止', '被别人改过的任务')])
        toast = self.drag_first_bar()
        after = self.page.evaluate(self.READ_JS, self.PAGE)
        self.assertIn('已经被改动过', toast)
        self.assertIn('被别人改过', after, '拖拽把别人的改动覆盖掉了')


# ══════════════════════════════════════════════════════════
# 31b. 用户报的 `new_issue` 批次（2026-11-29）
#
# 五条里能复现的三条，每条都先在真浏览器里抓到现象、再定位根因：
#   ① `[[` 补全：打了字又删回 `[[`，菜单不重弹
#   ② 输入法候选框挡住补全弹窗（小狼毫的候选窗也在光标下方）
#   ③ `:only!` 被拦（`defineEx('only', () => ...)` 把 `!` 参数丢了）
# ══════════════════════════════════════════════════════════

class TestWikilinkHint(Base):
    """`[[` 补全：删回 `[[` 之后菜单必须重新弹出。"""

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    PAGE = '__e2e-hint'

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, 'placeholder'])

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        finally:
            super().tearDown()

    HINT_JS = ("() => { const h = document.querySelector('.CodeMirror-hints');"
               "  return h ? h.querySelectorAll('li').length : 0; }")

    def _type_help(self, keys):
        for k in keys:
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(60)

    def test_hint_reopens_after_deleting_back_to_brackets(self):
        """用户原话：「打了两个字，菜单消失，此时删除刚才打的字到中括号前面，
        菜单并不会重新出现」。

        根因：`maybeComplete` 只认 `change.origin === '+input'`，
        而退格/删除的 origin 是 `+delete` —— 文字被删掉了，
        但「光标已经回到 `[[` 之后」这个事实没变，判定条件本来就是对的。
        """
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2600)
        self.page.evaluate('() => window.cm.focus()')
        self.page.keyboard.press('i')
        self.page.wait_for_timeout(200)

        self._type_help(['[', '['])
        self.page.wait_for_timeout(500)
        self.assertGreater(self.page.evaluate(self.HINT_JS), 0,
                           '输入 [[ 之后没弹补全')

        self._type_help(['a', 'b'])
        self.page.wait_for_timeout(400)

        self.page.keyboard.press('Backspace')
        self.page.keyboard.press('Backspace')
        self.page.wait_for_timeout(600)
        n = self.page.evaluate(self.HINT_JS)
        self.assertGreater(n, 0,
                           '删回 [[ 之后补全没有重新弹出（origin 判定漏了 +delete）')

    def test_hint_does_not_sit_directly_below_cursor(self):
        """输入法候选框默认也排在光标下方，弹窗贴在同一位置会被整个盖住。

        判据不看「有没有开 IME」（浏览器在组字结束前根本不知道），
        而是要求弹窗**不要**落在光标正下方那一小块里：
        要么翻到上方，要么与光标留出足够间隙。
        """
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2600)
        # 撑出一个长文档，把光标放到屏幕中部 —— 真实写作时的位置
        # 注意：这段 JS 里不能有真实换行 —— Playwright 会把整段当源码传，
        # 字符串字面量里的 \n 必须写成转义形式。
        self.page.evaluate(
            '() => {'
            '  const cm = window.cm;'
            '  let t = "";'
            '  for (let i = 0; i < 60; i++) t += "line " + i + " content here\\n";'
            '  cm.setValue(t);'
            '  cm.setCursor({line: 30, ch: 0});'
            '  cm.scrollIntoView({line: 30, ch: 0}, 200);'
            '}')
        self.page.wait_for_timeout(400)
        self.page.evaluate('() => window.cm.focus()')
        self.page.keyboard.press('i')
        self.page.wait_for_timeout(200)
        self._type_help(['[', '['])
        self.page.wait_for_timeout(900)

        geo = self.page.evaluate("""() => {
          const h = document.querySelector('.CodeMirror-hints');
          if (!h) return {err: 'no hints'};
          const b = h.getBoundingClientRect();
          const c = window.cm.cursorCoords(window.cm.getCursor(), 'window');
          return {hintBottom: b.bottom, hintTop: b.top, cursorTop: c.top,
                  cursorBottom: c.bottom};
        }""")
        self.assertNotIn('err', geo, '没有弹出补全')
        # 只要不「紧贴在光标下方」就算达标：翻到上方时 hint 在光标之上
        gap = geo['cursorTop'] - geo['hintBottom']
        self.assertGreater(gap, 8,
                           '补全弹窗紧贴光标下方（gap=%s），会被输入法候选框盖住'
                           % gap)


class TestOnlyForce(Base):
    """:only! 必须能强关分屏（与 :q!/:close! 同一套 `!` 规则）。"""

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    PAGE = '__e2e-only-a'
    PAGE2 = '__e2e-only-b'

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(1200)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.PURGE_JS, self.PAGE2)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, 'aaa one\naaa two'])
        self.page.evaluate(self.CREATE_JS, [self.PAGE2, 'bbb one\nbbb two'])

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            for n in (self.PAGE, self.PAGE2):
                self.page.evaluate(self.PURGE_JS, n)
        finally:
            super().tearDown()

    N_JS = '() => (window.panes || []).length'
    TOAST_JS = '() => (document.getElementById("toast")||{}).textContent || ""'

    def _ex(self, cmd, wait=900):
        self.page.evaluate('() => window.cm && window.cm.focus()')
        self.page.wait_for_timeout(120)
        self.page.keyboard.press(':')
        self.page.wait_for_timeout(280)
        self.page.keyboard.type(cmd)
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(wait)

    def test_onlybang_closes_dirty_pane(self):
        """脏的时候 :only 被拦是对的，但 :only! 必须有出口 ——
        否则用户在分屏里改坏了东西就只能去点 ×。"""
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2600)
        self._ex('vsplit ' + self.PAGE2, 1800)
        self.assertEqual(self.page.evaluate(self.N_JS), 2)

        # 把第二栏弄脏
        self.page.evaluate('() => { const p = window.panes[1]; p.cm.focus(); }')
        self.page.wait_for_timeout(200)
        self.page.keyboard.press('G')
        self.page.keyboard.press('A')
        self.page.keyboard.type('-dirty')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)

        self._ex('only')
        self.assertEqual(self.page.evaluate(self.N_JS), 2,
                         '脏的时候 :only 不该关窗（会丢改动）')
        self.assertIn('未保存', self.page.evaluate(self.TOAST_JS))

        self._ex('only!')
        self.assertEqual(self.page.evaluate(self.N_JS), 1,
                         ':only! 必须能强关 —— 原来它与 :only 行为完全相同')


# ══════════════════════════════════════════════════════════
# 32. vim 语义差分（对真 nvim）
#
# 这一族的 bug 有个共同点：**没有一个是「抛异常」**，全都是「结果跟在
# 真 vim 里不一样」，而且都只在特定光标位置上出现。靠人肉试按键永远
# 测不全，所以这里直接拿 `nvim --headless` 当 oracle：同一份文本、同一个
# 起始位置、同一串按键，跑完比对全文和光标。
#
# 已经抓到的（每条都在注释里写了 nvim 的实测结果）：
#   · 首行 k / 末行 j：motion 失败 → operator 整条放弃（原来会删掉当前行）
#   · 行级删除到文末：要连前面那个换行一起删（原来留一个空行）
#   · dd / >> 之后光标保持原列（curswant；原来跳到首个非空白）
#   · x / C / D 的行尾边界（normal 模式光标不许停在「行尾之后一格」）
#   · 视觉模式 ch=行长 代表换行本身（vllld 能整行删）
#   · J：接缝处插空格、下一行是空行则不插、光标落在接缝、末行按 J 不动
#   · ~ / gu / gU 不能把光标推出行尾
# ══════════════════════════════════════════════════════════

import shutil as _shutil


# ══════════════════════════════════════════════════════════
# 视觉行模式的光标列 + 滚屏 motion 的列夹紧
# ══════════════════════════════════════════════════════════


class TestVisualLineCursor(Base):
    """滚屏 motion（`<C-u>`/`<C-d>`）的落点列必须在行内。

    kb-issue 里记的是「视觉 Ctrl-u（内容不足一屏）：nvim 光标不动，我们推到
    行尾之后」。查清楚后这条要分两半：

    ① **本类锁住的那一半 —— 真的 bug，已修。**
       `moveByScroll` 原来把 `curEnd` 原样返回，`findPosV` 列超界时给出的是
       `lineLength`（换行符位置，比行内最后一个字符还右一格）。于是
       `V<C-d>` 落点会停在 `54:12`（行长 12），连续 `<C-u>` 让 lastHSPos
       跟着漂，`V<C-d>d` 删的行数也和 nvim 对不上。修法是在返回前夹紧：
       `if (curEnd.ch > len - 1) curEnd = Pos(line, max(0, len - 1))`。
       nvim 0.12.2 实测（60 行 × 12 字符）：`V<C-u> @40:0 → 29:1`、
       `V<C-u> @40:5 → 29:6`、`V<C-u> @40:20 → 29:11` —— 落点列一律
       夹到落点行的末字符。滚屏**行数**依赖视口高度（浏览器 ≠ 终端），
       所以这里只比列、不比行号。

    ② **不归本类管的那一半 —— CodeMirror 上游固有行为，不是回归。**
       `V` 本身会把 CodeMirror 的主光标画到 range head 上，而视觉行模式的
       range 为了整行高亮必须扩到 `lineLength` —— 于是 `V @0:5` 显示
       `0:12`（nvim 是 `0:5`）。这是 `updateCmSelection` 与上游 vim.js
       完全一致的行为，三种改法都实测失败（`setCursor` 清掉选区让
       `VrX`/`VjJ`/`VjgJ` 全部失效；收窄 range 让 operator 只覆盖到
       倒数第二行；反向提交改变选区范围本身）。`vim.sel` 是正确的
       （`a:0:5 h:0:5`），operator 全部走 `vim.sel`，所以**只有光标
       的显示列**偏一格，不产生数据错误。已记账 kb-issue。
    """

    PAGE = '__e2e-vline'

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS

    RESET = (
        "(c) => {"
        "  const cm = window.cm;"
        "  cm.focus();"
        "  const v = cm.state.vim;"
        "  if (v && v.insertMode) { try { CodeMirror.Vim.exitInsertMode(cm); } catch (e) {} }"
        "  if (v && v.visualMode) { try { CodeMirror.Vim.exitVisualMode(cm); } catch (e) {} }"
        "  cm.setValue('ABCDEFGHIJKL\\nMNOPQRSTUVWX\\nyz');"
        "  cm.clearHistory();"
        "  cm.setCursor({line: 0, ch: c});"
        "  cm.scrollTo(0, 0);"
        "  return 1; }"
    )
    GET = """() => { const cm = window.cm; const c = cm.getCursor();
      return c.line + ':' + c.ch + '/' + cm.getLine(c.line).length; }"""

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, 'placeholder'])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2400)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        finally:
            super().tearDown()

    def test_normal_scroll_clamps_column(self):
        """普通模式 `<C-u>`/`<C-d>`：落点列一律夹在行内，不许越界到换行符位置。

        这是 kb-issue「视觉 Ctrl-u 推到行尾之后」里**可以修**的那一半。
        `moveByScroll` 原来直接返回 `curEnd`，而 `findPosV` 在列超界时给出的
        是 `lineLength`（换行符位置，比行内最后一个字符还右一格）。修法是
        返回前夹紧到 `len - 1`。滚屏**行数**依赖视口高度（浏览器 ≠ 终端），
        所以这里只比列、不比行号。
        """
        for key in ('Control+u', 'Control+d'):
            for start in (0, 5, 11, 20):
                self.page.evaluate(self.RESET, start)
                self.page.keyboard.press('Escape')
                self.page.keyboard.press('Escape')
                self.page.wait_for_timeout(130)
                self.page.keyboard.press(key)
                self.page.wait_for_timeout(320)
                cur, ln = self.page.evaluate(self.GET).split('/')
                ch = int(cur.split(':')[1])
                self.assertLessEqual(
                    ch, max(0, int(ln) - 1),
                    '%s 从 ch=%d 出发落到了 %s（行长 %s）—— 越界到换行符位置'
                    % (key, start, cur, ln))

    def _cud(self, keys, start):
        doc = '\n'.join('ABCDEFGHIJKL' for _ in range(60))
        self.page.evaluate(
            "(a) => { const cm = window.cm; const v = cm.state.vim;"
            "  if (v && v.visualMode) CodeMirror.Vim.exitVisualMode(cm);"
            "  cm.setValue(a[0]); cm.clearHistory(); cm.focus();"
            "  cm.setCursor({line: a[1], ch: 0});"
            "  cm.scrollTo(0, a[1] >= 30 ? a[1] - 10 : 0); }", [doc, start])
        self.page.keyboard.press('Escape')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(150)
        for k in keys:
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(130)
        self.page.wait_for_timeout(300)
        return self.page.evaluate(
            "() => { const cm = window.cm; const c = cm.getCursor();"
            "  return c.line + ':' + c.ch + '/' + cm.lineCount(); }")

    def test_visual_scroll_delete_removes_contiguous_block(self):
        """视觉模式滚屏后 `d`：删掉的是**连续行块**，光标回到起点行。

        kb-issue 那条「视觉 Ctrl-u（内容不足一屏）光标不动，我们推到行尾
        之后」的下游后果就在这里：落点列越界会污染 `lastHSPos`，让
        `V<C-u>d` 删错行数 / 删出空洞。

        nvim 0.12.2 实测（60 行 × 12 字符）：
          V<C-u>d @40:0 → 光标 29:0，剩 48 行
          V<C-d>d @20:0 → 光标 20:0，剩 48 行
        滚屏行数依赖视口高度（浏览器 ≠ 终端 33 行），所以这里不比对绝对
        行号，只比对**语义形状**：起点行之后被删的是连续块、光标回到起点行。
        """
        for keys, start, want_ge in (((('V', 'Control+u', 'd')), 40, False),
                                     ((('V', 'Control+d', 'd')), 20, True)):
            got = self._cud(keys, start)
            cur, lines = got.split('/')
            cl, ch = (int(x) for x in cur.split(':'))
            name = '+'.join(keys)
            self.assertEqual(ch, 0, '%s 之后应该落在行首，实际 %s' % (name, cur))
            self.assertLess(int(lines), 60,
                            '%s 之后必须真的删掉行，实际仍有 %s 行' % (name, lines))
            # vim 视觉行 `d` 的光标落在**被删块的首行**：
            #   V<C-u>d @40:0 → 29:0（块是 29..40，首行 29 < 40）
            #   V<C-d>d @20:0 → 20:0（块是 20..35，首行 = 起点行）
            # 滚屏行数依赖视口高度，所以只验「落点是块首行」这个方向，
            # 不比对绝对行号。
            if want_ge:
                self.assertEqual(cl, start,
                                 '%s 从第 %d 行出发，被删块的首行就是起点行，'
                                 '实际 %s' % (name, start, cur))
            else:
                self.assertLess(cl, start,
                                '%s 从第 %d 行出发，被删块首行应在上方，实际 %s'
                                % (name, start, cur))

    # `d}` 的 49 格 oracle 表（nvim 0.12.2 实测，逐格硬编码）。
    #
    # 语料覆盖 kb-issue 记的两种「极边界」：末段前的空行、无空行的两段、
    # 单行末段、带缩进的末段。每条是 (文档, 起始行, 起始列, nvim 光标,
    # nvim 各行内容)，光标形如 'L:C'。
    #
    # 这批数据是本轮「把 24 格偏差压到 0」的依据：改动前 49 格里 24 格
    # 与 nvim 不一致（kb-issue 只记了其中 2 格），改完后 0 格。
    D_PAR_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, 0, '0:0', ['', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 0, 1, '0:0', ['A', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, 0, '1:0', ['A1', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, 1, '1:0', ['A1', 'A', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 3, 0, '2:0', ['A1', 'A2', '']),
    ('A1\nA2\n\nC1\nC2', 3, 1, '3:0', ['A1', 'A2', '', 'C']),
    ('A1\nA2\n\nC1\nC2', 4, 0, '4:0', ['A1', 'A2', '', 'C1', '']),
    ('A1\nA2\n\nC1\nC2', 4, 1, '4:0', ['A1', 'A2', '', 'C1', 'C']),
    ('A1\nA2\nC1\nC2', 0, 0, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 0, 1, '0:0', ['A']),
    ('A1\nA2\nC1\nC2', 1, 0, '0:0', ['A1']),
    ('A1\nA2\nC1\nC2', 1, 1, '1:0', ['A1', 'A']),
    ('A1\nA2\nC1\nC2', 2, 0, '1:0', ['A1', 'A2']),
    ('A1\nA2\nC1\nC2', 2, 1, '2:0', ['A1', 'A2', 'C']),
    ('A1\nA2\nC1\nC2', 3, 0, '3:0', ['A1', 'A2', 'C1', '']),
    ('A1\nA2\nC1\nC2', 3, 1, '3:0', ['A1', 'A2', 'C1', 'C']),
    ('A1\nA2\n\nC1', 0, 0, '0:0', ['', 'C1']),
    ('A1\nA2\n\nC1', 0, 1, '0:0', ['A', '', 'C1']),
    ('A1\nA2\n\nC1', 1, 0, '1:0', ['A1', '', 'C1']),
    ('A1\nA2\n\nC1', 1, 1, '1:0', ['A1', 'A', '', 'C1']),
    ('A1\nA2\n\nC1', 3, 0, '3:0', ['A1', 'A2', '', '']),
    ('A1\nA2\n\nC1', 3, 1, '3:0', ['A1', 'A2', '', 'C']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 0, '0:0', ['', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 1, '0:0', ['', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 2, '0:0', ['', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 3, '0:2', ['  a', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 4, '0:3', ['  al', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 5, '0:4', ['  alp', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 0, 6, '0:5', ['  alph', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 0, '1:0', ['  alpha', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 1, '1:0', ['  alpha', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 2, '1:0', ['  alpha', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 3, '1:0', ['  alpha', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 4, '1:0', ['  alpha', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 5, '1:4', ['  alpha', '    b', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 6, '1:5', ['  alpha', '    be', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 1, 7, '1:6', ['  alpha', '    bet', '', 'gamma', '  delta']),
    ('  alpha\n    beta\n\ngamma\n  delta', 3, 0, '2:0', ['  alpha', '    beta', '']),
    ('  alpha\n    beta\n\ngamma\n  delta', 3, 1, '3:0', ['  alpha', '    beta', '', 'g']),
    ('  alpha\n    beta\n\ngamma\n  delta', 3, 2, '3:1', ['  alpha', '    beta', '', 'ga']),
    ('  alpha\n    beta\n\ngamma\n  delta', 3, 3, '3:2', ['  alpha', '    beta', '', 'gam']),
    ('  alpha\n    beta\n\ngamma\n  delta', 3, 4, '3:3', ['  alpha', '    beta', '', 'gamm']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 0, '4:0', ['  alpha', '    beta', '', 'gamma', '']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 1, '4:0', ['  alpha', '    beta', '', 'gamma', ' ']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 2, '4:1', ['  alpha', '    beta', '', 'gamma', '  ']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 3, '4:2', ['  alpha', '    beta', '', 'gamma', '  d']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 4, '4:3', ['  alpha', '    beta', '', 'gamma', '  de']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 5, '4:4', ['  alpha', '    beta', '', 'gamma', '  del']),
    ('  alpha\n    beta\n\ngamma\n  delta', 4, 6, '4:5', ['  alpha', '    beta', '', 'gamma', '  delt']),
]
    # `c}` 的 22 格 oracle 表：**按 `c}` 之后再敲一个字符**判定插入点。
    #
    # 光比 `getcurpos()` 的列会被「行首/字符前」的差 1 骗过去（nvim 报的是
    # 光标压住的字符列，CodeMirror 报的是字符间隙列）。敲一个 'Z' 再看正文，
    # 插入点差一格就会直接体现成 'AZ' vs 'ZA'。
    C_INS_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, 0, ['Z', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 0, 1, ['AZ', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, 0, ['A1', 'Z', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, 1, ['A1', 'AZ', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 3, 0, ['A1', 'A2', '', 'Z']),
    ('A1\nA2\n\nC1\nC2', 3, 1, ['A1', 'A2', '', 'CZ']),
    ('A1\nA2\n\nC1\nC2', 4, 0, ['A1', 'A2', '', 'C1', 'Z']),
    ('A1\nA2\n\nC1\nC2', 4, 1, ['A1', 'A2', '', 'C1', 'CZ']),
    ('A1\nA2\nC1\nC2', 0, 0, ['Z']),
    ('A1\nA2\nC1\nC2', 0, 1, ['AZ']),
    ('A1\nA2\nC1\nC2', 1, 0, ['A1', 'Z']),
    ('A1\nA2\nC1\nC2', 1, 1, ['A1', 'AZ']),
    ('A1\nA2\nC1\nC2', 2, 0, ['A1', 'A2', 'Z']),
    ('A1\nA2\nC1\nC2', 2, 1, ['A1', 'A2', 'CZ']),
    ('A1\nA2\nC1\nC2', 3, 0, ['A1', 'A2', 'C1', 'Z']),
    ('A1\nA2\nC1\nC2', 3, 1, ['A1', 'A2', 'C1', 'CZ']),
    ('A1\nA2\n\nC1', 0, 0, ['Z', '', 'C1']),
    ('A1\nA2\n\nC1', 0, 1, ['AZ', '', 'C1']),
    ('A1\nA2\n\nC1', 1, 0, ['A1', 'Z', '', 'C1']),
    ('A1\nA2\n\nC1', 1, 1, ['A1', 'AZ', '', 'C1']),
    ('A1\nA2\n\nC1', 3, 0, ['A1', 'A2', '', 'Z']),
    ('A1\nA2\n\nC1', 3, 1, ['A1', 'A2', '', 'CZ']),
]

    # 段落**文本对象**的 oracle 表（nvim 0.12.2，每项 4 份语料 × 每行）。
    #
    # 每条是 (文档, 起始行, nvim 光标, nvim 各行内容)。起始列固定 0。
    #
    DIP_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, '0:0', ['', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, '0:0', ['', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 2, '2:0', ['A1', 'A2', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 3, '2:0', ['A1', 'A2', '']),
    ('A1\nA2\n\nC1\nC2', 4, '2:0', ['A1', 'A2', '']),
    ('A1\nA2\nC1\nC2', 0, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 1, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 2, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 3, '0:0', ['']),
    ('A1\nA2\n\nC1', 0, '0:0', ['', 'C1']),
    ('A1\nA2\n\nC1', 1, '0:0', ['', 'C1']),
    ('A1\nA2\n\nC1', 2, '2:0', ['A1', 'A2', 'C1']),
    ('A1\nA2\n\nC1', 3, '2:0', ['A1', 'A2', '']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 0, '0:0', ['', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 1, '0:0', ['', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 2, '2:0', ['A1', 'A2', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 3, '3:0', ['A1', 'A2', '', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 4, '3:0', ['A1', 'A2', '', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 5, '5:0', ['A1', 'A2', '', 'C1', 'C2', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 6, '5:0', ['A1', 'A2', '', 'C1', 'C2', '']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 7, '5:0', ['A1', 'A2', '', 'C1', 'C2', '']),
]
    CIP_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, '0:0', ['', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, '0:0', ['', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 2, '2:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 3, '3:0', ['A1', 'A2', '', '']),
    ('A1\nA2\n\nC1\nC2', 4, '3:0', ['A1', 'A2', '', '']),
    ('A1\nA2\nC1\nC2', 0, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 1, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 2, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 3, '0:0', ['']),
    ('A1\nA2\n\nC1', 0, '0:0', ['', '', 'C1']),
    ('A1\nA2\n\nC1', 1, '0:0', ['', '', 'C1']),
    ('A1\nA2\n\nC1', 2, '2:0', ['A1', 'A2', '', 'C1']),
    ('A1\nA2\n\nC1', 3, '3:0', ['A1', 'A2', '', '']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 0, '0:0', ['', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 1, '0:0', ['', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 2, '2:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 3, '3:0', ['A1', 'A2', '', '', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 4, '3:0', ['A1', 'A2', '', '', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 5, '5:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 6, '6:0', ['A1', 'A2', '', 'C1', 'C2', '', '']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 7, '6:0', ['A1', 'A2', '', 'C1', 'C2', '', '']),
]
    YIP_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, '0:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, '0:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 2, '2:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 3, '3:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 4, '3:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\nC1\nC2', 0, '0:0', ['A1', 'A2', 'C1', 'C2']),
    ('A1\nA2\nC1\nC2', 1, '0:0', ['A1', 'A2', 'C1', 'C2']),
    ('A1\nA2\nC1\nC2', 2, '0:0', ['A1', 'A2', 'C1', 'C2']),
    ('A1\nA2\nC1\nC2', 3, '0:0', ['A1', 'A2', 'C1', 'C2']),
    ('A1\nA2\n\nC1', 0, '0:0', ['A1', 'A2', '', 'C1']),
    ('A1\nA2\n\nC1', 1, '0:0', ['A1', 'A2', '', 'C1']),
    ('A1\nA2\n\nC1', 2, '2:0', ['A1', 'A2', '', 'C1']),
    ('A1\nA2\n\nC1', 3, '3:0', ['A1', 'A2', '', 'C1']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 0, '0:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 1, '0:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 2, '2:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 3, '3:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 4, '3:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 5, '5:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 6, '6:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 7, '6:0', ['A1', 'A2', '', 'C1', 'C2', '', 'D1', 'D2']),
]

    def _tobj(self, keys, doc, line):
        self.page.evaluate(
            "(a) => { const cm = window.cm; const v = cm.state.vim;"
            "  if (v && v.visualMode) CodeMirror.Vim.exitVisualMode(cm);"
            "  if (v && v.insertMode) CodeMirror.Vim.exitInsertMode(cm);"
            "  cm.setValue(a[0]); cm.clearHistory(); cm.focus();"
            "  cm.setCursor({line: a[1], ch: 0}); cm.scrollTo(0, 0); }",
            [doc, line])
        self.page.keyboard.press('Escape')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(110)
        for k in keys:
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(110)
        self.page.wait_for_timeout(200)
        got = json.loads(self.page.evaluate(
            "() => { const cm = window.cm; const c = cm.getCursor();"
            "  return JSON.stringify([c.line + ':' + c.ch,"
            "    cm.getValue().split('\\n')]); }"))
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(80)
        return got

    def test_dip_matches_nvim(self):
        """`dip`（inner paragraph）13+ 格全部与 nvim 一致。

        本来就是对的，加这条是**回归保护**：`cip`/`dap` 的补丁都在
        `textObjectManipulation` 的 `p` 分支附近，很容易顺手带坏 `dip`。
        """
        for doc, line, want_cur, want in self.DIP_CASES:
            got = self._tobj(('d', 'i', 'p'), doc, line)
            self.assertEqual(got, [want_cur, want],
                             '`dip` @%d:0（%r）期望 %r，实际 %r'
                             % (line, doc, [want_cur, want], got))

    def test_cip_matches_nvim(self):
        """`cip` 在段末把缓冲区删空时**不补空行** —— 与 `c}` 同一个病。

        nvim 0.12.2 实测（末尾段落前面没有空行时）：
          'A1|A2|C1|C2'  cip 任意行 → 1 行 ['']     我们原来 2 行 ['','']
          'A1|A2|_|C1|C2' cip → ['','C1','C2']      （段前空行保留）
        """
        for doc, line, want_cur, want in self.CIP_CASES:
            got = self._tobj(('c', 'i', 'p'), doc, line)
            self.assertEqual(got, [want_cur, want],
                             '`cip` @%d:0（%r）期望 %r，实际 %r'
                             % (line, doc, [want_cur, want], got))
    def test_c_brace_insert_point_matches_nvim(self):
        """`c}` 的插入点 22 格全部与 nvim 一致（判据 = 敲 `Z` 后的正文）。

        改动（`static/vendor/codemirror/vim.js` 的 change 行级分支）：
        `c}` 把整个缓冲区删空时（`cm.getValue() === ''`）**不要**再补换行。

        nvim 0.12.2 实测（无空行的末尾段落 'A1|A2|C1|C2'）：
          c} @0:0 + Z → ['Z']        ← 删空，不补换行
          c} @1:0 + Z → ['A1','Z']   ← 还剩 'A1'，要补换行
        两者删除后 `lineCount()` 都是 1，所以不能按行数判；
        分界是「缓冲区是不是被删空」。

        坑：`args.kbParagraphMotion` 必须在 `evalInput` 里写。第一版想在
        `change` 里读 `vim.lastEditInputState.motion`，那字段在这条路径上
        早被清掉 —— 补丁静默无效（空行照旧、光标列不动）。
        """
        for doc, line, ch, want in self.C_INS_CASES:
            self.page.evaluate(
                "(a) => { const cm = window.cm; const v = cm.state.vim;"
                "  if (v && v.visualMode) CodeMirror.Vim.exitVisualMode(cm);"
                "  if (v && v.insertMode) CodeMirror.Vim.exitInsertMode(cm);"
                "  cm.setValue(a[0]); cm.clearHistory(); cm.focus();"
                "  cm.setCursor({line: a[1], ch: a[2]}); cm.scrollTo(0, 0); }",
                [doc, line, ch])
            self.page.keyboard.press('Escape')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(110)
            self.page.keyboard.press('c')
            self.page.wait_for_timeout(90)
            self.page.keyboard.press('}')
            self.page.wait_for_timeout(150)
            self.page.keyboard.press('Z')
            self.page.wait_for_timeout(100)
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(160)
            got = json.loads(self.page.evaluate(
                "() => JSON.stringify(window.cm.getValue().split('\\n'))"))
            self.assertEqual(
                got, want,
                '`c}`+Z @%d:%d（文档 %r）插入点与 nvim 不一致：期望 %r，实际 %r'
                % (line, ch, doc, want, got))

    def test_split_restores_both_panes(self):
        """分屏切走再切回：两栏都重建，各自的光标回到原处。

        `:vsplit` 的第二栏在切视图时会被 dropSplit **销毁**（CodeMirror
        实例跟着没了），所以不是「还在那儿」而是「记下来再重建」。

        实测踩过两次：
          · 恢复逻辑写在 showPage 里没用 —— `navigate('edit', …)` 走的是
            dispatch 的 edit 分支（openEditor），根本不经过 showPage。
          · 先放第一栏光标也没用 —— openSplit 内部 setActivePane(1) 会把
            第一栏带回 0:0，必须等第二栏建好再一起放。
        """
        A, B = '__e2e-spA', '__e2e-spB'
        try:
            for n, c in ((A, 'aaaa1\naaaa2\naaaa3\n'), (B, 'bbbb1\nbbbb2\nbbbb3\n')):
                self.page.evaluate(self.PURGE_JS, n)
                self.page.evaluate(self.CREATE_JS, [n, c])
            self.page.goto(URL + '/edit/' + A, wait_until='networkidle')
            self.page.wait_for_timeout(2400)
            self.page.evaluate("() => { const cm = window.cm; cm.focus();"
                               " cm.setCursor({line: 1, ch: 2}); }")
            self.page.wait_for_timeout(250)
            self.page.evaluate("(n) => openSplit(n, 'v')", B)
            self.page.wait_for_timeout(1800)
            self.page.evaluate("() => { const cm = window.cm; cm.focus();"
                               " cm.setCursor({line: 2, ch: 1}); }")
            self.page.wait_for_timeout(300)
            # 切到阅读视图，再切回编辑页
            self.page.evaluate("(n) => window.navigate('page', n)", A)
            self.page.wait_for_timeout(900)
            self.page.evaluate("(n) => window.navigate('edit', n)", B)
            self.page.wait_for_timeout(2400)
            got = self.page.evaluate(
                "() => JSON.stringify({ panes: panes.length,"
                "  cursors: panes.map(p => p.cm ? (p.cm.getCursor().line + ':' + p.cm.getCursor().ch) : null) })")
            st = json.loads(got)
            self.assertGreaterEqual(st['panes'], 2,
                                    '切回来应该还是两栏，实际 %r' % st)
            self.assertEqual(st['cursors'][1], '2:1',
                             '第二栏光标应该回到 2:1，实际 %r' % st)
            # 两栏的名字必须是各自的页面，不能都被第二栏覆盖。
            # 实测踩过：openSplit 末尾 `state.current = p1.name`，
            # 而 pane 名字是从 state.current 镜像下去的 → 两栏都叫 B。
            names = json.loads(self.page.evaluate(
                "() => JSON.stringify(panes.map(p => (p.name || '').toLowerCase()))"))
            self.assertEqual(names[:2], [A.lower(), B.lower()],
                             '两栏的页面名应该各自独立，实际 %r' % names)
        finally:
            for n in (A, B):
                self.page.goto(URL + '/', wait_until='domcontentloaded')
                self.page.wait_for_timeout(300)
                self.page.evaluate(self.PURGE_JS, n)

    def test_switch_buffer_keeps_editing_state(self):
        """切 buffer 再切回来，编辑器还是开着的，光标也回到原处（最小档）。

        nvim 的语义：每个 buffer 各自记着内容与光标，切回去还在原处；
        但**模式回到 normal**（insert 是「正在输入」，不是 buffer 的属性）。
        实测 nvim：在 a 的 insert 里敲字 → :buffer b → :buffer a，
        正文和光标都在，mode=n。

        我们原来 `dispatch()` 里无条件 `state.editing = false`，
        点 tab 或按 ]b 之后再也回不去，必须重新点「编辑」。
        """
        A, B = '__e2e-bufA', '__e2e-bufB'
        try:
            for n, c in ((A, 'alpha1\nalpha2\n'), (B, 'beta1\nbeta2\n')):
                self.page.evaluate(self.PURGE_JS, n)
                self.page.evaluate(self.CREATE_JS, [n, c])
            self.page.goto(URL + '/edit/' + A, wait_until='networkidle')
            self.page.wait_for_timeout(2400)
            self.page.evaluate("() => { const cm = window.cm; cm.focus();"
                               " cm.setCursor({line: 1, ch: 3}); }")
            self.page.wait_for_timeout(250)
            # 切到 B 再切回 A（走真实的 navigate 路径，和点 tab 同一个入口）
            self.page.evaluate("(n) => window.navigate('page', n)", B)
            self.page.wait_for_timeout(800)
            self.assertFalse(self.page.evaluate(
                "() => !!document.querySelector('#editor.open')"),
                '切到别的 buffer 时编辑器应该收起')
            self.page.evaluate("(n) => window.navigate('page', n)", A)
            self.page.wait_for_timeout(1200)
            st = self.page.evaluate(
                "() => { const cm = window.cm; const c = cm.getCursor();"
                "  return JSON.stringify({ editing: !!document.querySelector('#editor.open'),"
                "    cur: c.line + ':' + c.ch }); }")
            got = json.loads(st)
            self.assertTrue(got['editing'],
                            '切回原 buffer 后编辑器应该还开着，实际 %r' % got)
            self.assertEqual(got['cur'], '1:3',
                             '光标应该回到原处，实际 %r' % got)
        finally:
            for n in (A, B):
                self.page.goto(URL + '/', wait_until='domcontentloaded')
                self.page.wait_for_timeout(300)
                self.page.evaluate(self.PURGE_JS, n)

    def test_dap_matches_nvim(self):
        """`dap`（a paragraph）23 格全部与 nvim 一致。

        规则：`ap` 优先吃掉**段后**空行；区间越过文件末尾（末段落、后面没有
        空行）时改为往回吃**段前**紧邻的空行，但**只在起点不是空行时**。

        nvim 0.12.2 实测：
          'A1|A2|_|C1|C2'          dap @3:0 → ['A1','A2']   段前空行也删
                                  dap @2:0 → ['A1','A2']   起点本是空行
          'A1|A2|_|C1|C2|_|D1|D2'  dap @7:0 → ['A1','A2','','C1','C2']
                                                          只吃一个空行段

        第一版写成 `if (inclusive) tmp.end.line++`，把 `dap @0:0` 从
        `['C1','C2']` 改坏成 `['C2']`（多删一行 C1）—— 那段逻辑动的是
        **终点**，而真正差的是**起点**要往回走。判据必须是「区间越过末尾
        且起点非空」，否则 @7:0 会连 C2 一起删。
        """
        for doc, line, want_cur, want in self.DAP_CASES:
            got = self._tobj(('d', 'a', 'p'), doc, line)
            self.assertEqual(got, [want_cur, want],
                             '`dap` @%d:0（%r）期望 %r，实际 %r'
                             % (line, doc, [want_cur, want], got))

    DAP_CASES = [
    ('A1\nA2\n\nC1\nC2', 0, '0:0', ['C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 1, '0:0', ['C1', 'C2']),
    ('A1\nA2\n\nC1\nC2', 2, '1:0', ['A1', 'A2']),
    ('A1\nA2\n\nC1\nC2', 3, '1:0', ['A1', 'A2']),
    ('A1\nA2\n\nC1\nC2', 4, '1:0', ['A1', 'A2']),
    ('A1\nA2\nC1\nC2', 0, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 1, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 2, '0:0', ['']),
    ('A1\nA2\nC1\nC2', 3, '0:0', ['']),
    ('A1\nA2\n\nC1', 0, '0:0', ['C1']),
    ('A1\nA2\n\nC1', 1, '0:0', ['C1']),
    ('A1\nA2\n\nC1', 2, '1:0', ['A1', 'A2']),
    ('A1\nA2\n\nC1', 3, '1:0', ['A1', 'A2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 0, '0:0', ['C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 1, '0:0', ['C1', 'C2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 2, '2:0', ['A1', 'A2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 3, '3:0', ['A1', 'A2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 4, '3:0', ['A1', 'A2', '', 'D1', 'D2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 5, '4:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 6, '4:0', ['A1', 'A2', '', 'C1', 'C2']),
    ('A1\nA2\n\nC1\nC2\n\nD1\nD2', 7, '4:0', ['A1', 'A2', '', 'C1', 'C2']),
]


    def test_yip_puts_cursor_at_paragraph_start(self):
        """`yip`/`yap` 之后光标回到**段落首行**（`y}` 仍原地不动）。

        nvim 0.12.2 实测（4 份语料 × 每行 = 27 格）：
          'A1|A2|_|C1|C2'  yip @1:0 → 0:0   yip @4:0 → 3:0
          'A1|A2|C1|C2'    yip @1/2/3:0 → 全部 0:0（整份只有一段）
        我们原来 `yank` 的行级分支一律 `return oldAnchor`，6/13 格原地不动。

        ⚠️ 这里必须用 `kbParagraphTextObject` 而不是 `kbParagraphMotion`：
        第一版把两者合成一个标记，`y}`（段落**运动**，nvim 原地不动）被一并
        改成移动光标，差分矩阵当场报 1 例回归（`y}` @1:2 期望 1:2、实际 1:0）。
        同一按键在 motion / textobject 两种上下文里语义不同。
        """
        for doc, line, want_cur, want in self.YIP_CASES:
            got = self._tobj(('y', 'i', 'p'), doc, line)
            self.assertEqual(got, [want_cur, want],
                             '`yip` @%d:0（%r）期望光标 %s，实际 %r'
                             % (line, doc, want_cur, got))

    def test_d_brace_at_eof_matches_nvim(self):
        """`d}` 在文件末尾附近 49 格全部与 nvim 一致。

        nvim 的两条互斥规则（49 格全表逐格验证）：

        **① 起点列 <= 行内首个非空白 → 行级。**
           `d} @3:0`（行 'C1'，首个非空白是 0）→ 行级，删掉 'C1' 整行，
           光标落在**被删块的首行**（`A @3:0` 落在 `2:0`）。
           `d} @3:1`（ch=1 > 0）→ 不是行级。

        **② 起点列 > 首个非空白 → 字符级包含式，且终点是缓冲区末尾。**
           `d} @3:1` → `'A1','A2','','C'`：删掉 '1'，加上后面的
           '\nC1\nC2'，再回退一格（包含式）。我们原来把 `curEnd` 原样
           交给 `clipToLine`，只删到 `}` 落点那个字符位置，末尾留 'C2'
           的尾巴（得 `'C','C2'` 两行）。

        改法（`static/vendor/codemirror/vim.js` 的 evalInput）：`}` 落到末行
        且 `ch > 0` 时，字符级终点直接给成
        `(lastLine, lineLength(lastLine))` —— 语义是「缓冲区末尾」，
        而不是「落点字符位置」。这一条把 24 格偏差一次性压到 0。
        """
        for doc, line, ch, want_cur, want_lines in self.D_PAR_CASES:
            self.page.evaluate(
                "(a) => { const cm = window.cm; const v = cm.state.vim;"
                "  if (v && v.visualMode) CodeMirror.Vim.exitVisualMode(cm);"
                "  cm.setValue(a[0]); cm.clearHistory(); cm.focus();"
                "  cm.setCursor({line: a[1], ch: a[2]}); cm.scrollTo(0, 0); }",
                [doc, line, ch])
            self.page.keyboard.press('Escape')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(110)
            self.page.keyboard.press('d')
            self.page.wait_for_timeout(90)
            self.page.keyboard.press('}')
            self.page.wait_for_timeout(200)
            got = json.loads(self.page.evaluate(
                "() => { const cm = window.cm; const c = cm.getCursor();"
                "  return JSON.stringify([c.line + ':' + c.ch,"
                "    cm.getValue().split('\\n')]); }"))
            self.assertEqual(
                got, [want_cur, want_lines],
                '`d}` @%d:%d（文档 %r）与 nvim 不一致：期望 %r，实际 %r'
                % (line, ch, doc, [want_cur, want_lines], got))

    def test_indent_auto_restructures_markdown(self):
        """`=` 按 Markdown 结构重排缩进：列表层级保留、代码块不动、不归零。

        nvim 的 `=` 依赖 indentexpr：无 filetype 时把缩进**归零**、markdown 时
        **拍平**列表嵌套。照搬会毁掉 KB 的正文（实测 4696 行 tab 大纲列表、
        315 行空格缩进），所以这里按结构重排，并锁住三条不变量：

          · 嵌套层级**保留**（不会拍平，也不会归零）
          · 每层一个缩进单位，兄弟项同级
          · 围栏代码块内部原样不动
        """
        cases = (
            # (原文, 期望)  —— 空格文档
            ('- a\n        - b\n                - c', '- a\n  - b\n    - c'),
            ('- a\n- b\n  - c', '- a\n- b\n  - c'),
            ('- item\nbody text', '- item\n  body text'),
            # tab 大纲：单位跟随文档（多数行是 tab），结构保持不变
            ('- a\n\t- b\n\t\t- c', '- a\n\t- b\n\t\t- c'),
            # 围栏代码块里的缩进是内容，不能动
            ('- a\n```\n    x = 1\n```\nb', '- a\n```\n    x = 1\n```\nb'),
            # 引用与普通段落本来就是顶格
            ('> quote\n> more', '> quote\n> more'),
            ('alpha\nbeta', 'alpha\nbeta'),
            ('1. a\n2. b', '1. a\n2. b'),
        )
        for doc, want in cases:
            self.page.evaluate(
                "(a) => { const cm = window.cm; const v = cm.state.vim;"
                "  if (v && v.visualMode) CodeMirror.Vim.exitVisualMode(cm);"
                "  if (v && v.insertMode) CodeMirror.Vim.exitInsertMode(cm);"
                "  cm.setValue(a); cm.clearHistory(); cm.focus();"
                "  cm.setCursor({line: 0, ch: 0}); }", doc)
            self.page.keyboard.press('Escape')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(140)
            for k in ('g', 'g', '=', 'G'):
                self.page.keyboard.press(k)
                self.page.wait_for_timeout(110)
            self.page.wait_for_timeout(280)
            got = self.page.evaluate("() => window.cm.getValue()")
            self.assertEqual(got, want, '`gg=G` 对 %r 期望 %r，实际 %r' % (doc, want, got))


    def test_visual_line_operator_still_covers_all_lines(self):
        """列夹紧不能反过来打坏视觉行 operator（`VjrX`/`VjjrX` 必须覆盖每一行）。"""
        for keys, expect in ((['V', 'j', 'r', 'X'], 'XXX\nXXX'),
                             (['V', 'j', 'j', 'r', 'X'], 'XXX\nXXX\nXXX')):
            self.page.evaluate("() => { window.cm.setValue('abc\\ndef\\nghi');"
                               " window.cm.clearHistory(); window.cm.focus();"
                               " window.cm.setCursor({line:0,ch:0}); }")
            self.page.keyboard.press('Escape')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(140)
            for k in keys:
                self.page.keyboard.press(k)
                self.page.wait_for_timeout(110)
            self.page.wait_for_timeout(240)
            got = self.page.evaluate("() => window.cm.getValue()")
            self.assertTrue(got.startswith(expect),
                            '%s 应该把前几行都换成 X，实际 %r' % (''.join(keys), got))


# ══════════════════════════════════════════════════════════
# [[ 补全弹窗的几何：必须躲开输入法候选区
# ══════════════════════════════════════════════════════════


class TestHintGeometry(Base):
    """`[[` 补全弹窗绝不能贴在光标正下方 —— 那里是中文输入法候选窗。

    用户原话：「小狼毫的候选字框会把页面链接提示给挡住导致无法使用」。

    这条测试锁的是**几何契约**，不是「翻上去过」：
    · 弹窗在光标上方 → 二者间隙 ≥ 30px（IME_GAP 是 36，留点浮点余量）
    · 弹窗在光标下方 → 同样 ≥ 30px
    **任何一种情况都不许贴脸**。光标在第一行时上方只有 64px，翻不上去，
    于是必须往下推开 36px —— 这条路径原先直接 `return true` 什么都不做，
    弹窗稳稳贴在光标下 6px，正好被 IME 盖住。
    """

    PAGE = '__e2e-hintgeo'

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS

    GEO = """() => {
      if (!window.cm) return {err: 'no cm'};
      const el = document.querySelector('.CodeMirror-hints');
      if (!el) return null;
      const b = el.getBoundingClientRect();
      const c = window.cm.cursorCoords(window.cm.getCursor(), 'window');
      return { top: b.top, bot: b.bottom, h: b.height,
               curTop: c.top, curBot: c.bottom, vh: window.innerHeight,
               above: el.classList.contains('kb-hint-above'),
               gapAbove: c.top - b.bottom, gapBelow: b.top - c.bottom,
               n: el.querySelectorAll('li').length }; }"""

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, '\n'.join('行 %d' % i for i in range(1, 41))])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2300)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
        finally:
            super().tearDown()

    def _popup_at(self, line):
        """把光标放到 line，敲 `[[`，返回弹窗几何（没弹则 None）。"""
        self.page.evaluate("""(l) => { const cm = window.cm;
          cm.setCursor({line: l, ch: 0}); cm.focus(); }""", line)
        self.page.wait_for_timeout(260)
        self.page.keyboard.press('i')
        self.page.wait_for_timeout(140)
        self.page.keyboard.type('の')          # 先来一次 change，确保 inputRead 生效
        self.page.wait_for_timeout(160)
        self.page.keyboard.type('[[')
        self.page.wait_for_timeout(760)
        return self.page.evaluate(self.GEO)

    def _assert_avoids_ime(self, line, g):
        self.assertIsNotNone(g, '第 %d 行敲 [[ 没弹出补全' % line)
        if g['above']:
            self.assertGreaterEqual(g['gapAbove'], 30,
                                    '第 %d 行：弹窗在光标上方但只隔 %.0fpx（要 ≥30）' % (line, g['gapAbove']))
        else:
            self.assertGreaterEqual(g['gapBelow'], 30,
                                    '第 %d 行：弹窗贴在光标下方 %.0fpx 处 —— 正是 IME 候选窗的位置'
                                    % (line, g['gapBelow']))
        # 不许超出视口
        self.assertGreaterEqual(g['top'], -1, '第 %d 行：弹窗顶部跑到视口外' % line)

    def test_first_line_pushes_popup_down_past_ime(self):
        """第一行（写日记的常态位置）上方只有 ~64px，必须往下推开 ≥30px。"""
        g = self._popup_at(0)
        self._assert_avoids_ime(0, g)
        self.assertFalse(g['above'], '第一行上方放得下 200px 弹窗是不可能的，不该标 above')

    def test_middle_line_flips_above(self):
        """页面中部有足够上方空间 → 翻到上方，下方全留给 IME。"""
        g = self._popup_at(20)
        self._assert_avoids_ime(20, g)
        self.assertTrue(g['above'], '中部应该翻到上方，实际仍在下方')

    def test_near_top_shrinks_and_flips(self):
        """光标在 110px 处：整块放不下但能压出 3 行 → 压矮后翻上去。

        ⚠️ 这里踩过：`hint.css` 的 `max-height: 16em !important` 会压过
        普通 inline style，`style.maxHeight = ...` 完全无效 —— 弹窗仍按
        200px 渲染，压矮后的 top 反而把它推到光标上方、盖住正在写的那一行。
        必须 `setProperty('max-height', v, 'important')`。
        """
        g = self._popup_at(2)
        self._assert_avoids_ime(2, g)
        self.assertTrue(g['above'], '第 2 行应该压矮后翻到上方')
        self.assertLess(g['h'], 130,
                        '上方只够 ~76px 时弹窗必须压矮，实际高度 %.0fpx' % g['h'])


# ══════════════════════════════════════════════════════════
# 命令面板（Ctrl+K）
# ══════════════════════════════════════════════════════════


class TestCommandPalette(Base):
    """Ctrl+K 弹出「模糊匹配页名 + 命令」的浮层。

    对应 kb-issue 里那条：「命令面板 Ctrl+K | 想做「模糊匹配页名 +
    命令」的一个浮层。现在只能用 `gf` 和 ex 命令」。

    断言落在**行为**上：面板真的出现、真的能筛、回车真的跳转、
    Esc 真的关掉并把背景滚动还回来。只断言「有个元素」是自欺欺人。
    """

    def setUp(self):
        super().setUp()
        # 面板是全局的（Ctrl+K 在哪儿都能开），但首页最干净：
        # 没有编辑器抢焦点，也没有 page 视图的滚动位置干扰。
        self.page.goto(URL + '/', wait_until='networkidle')
        self.page.wait_for_timeout(1500)

    OPEN_JS = """() => {
      const b = document.querySelector('.kb-palette');
      if (!b) return null;
      return {
        rows: [...b.querySelectorAll('.kbp-row')]
          .map(r => r.querySelector('.kbp-name').textContent),
        focus: document.activeElement && document.activeElement.className,
        overflow: document.body.style.overflow,
        tab: (b.querySelector('.kbp-tab-on') || {}).textContent || null,
      };
    }"""

    def _open(self):
        self.page.evaluate("() => document.activeElement && document.activeElement.blur()")
        self.page.wait_for_timeout(200)
        self.page.keyboard.down('Control')
        self.page.keyboard.press('k')
        self.page.keyboard.up('Control')
        self.page.wait_for_timeout(900)

    def test_ctrl_k_opens_palette_with_focused_input(self):
        """Ctrl+K 弹出面板、焦点落在搜索框、背景滚动被锁。"""
        self._open()
        st = self.page.evaluate(self.OPEN_JS)
        self.assertIsNotNone(st, 'Ctrl+K 没有弹出命令面板')
        self.assertGreater(len(st['rows']), 0, '面板里一个候选都没有')
        self.assertIn('kbp-input', st['focus'], '焦点应该落在搜索框，实际 %s' % st['focus'])
        self.assertEqual(st['overflow'], 'hidden',
                         '浮层打开时必须锁背景滚动（触屏上不锁会跟着滚）')

    def test_fuzzy_filters_pages(self):
        """输入片段能筛出页面（不是只筛命令）。"""
        self._open()
        self.assertTrue(self.page.evaluate(self.OPEN_JS), '面板没开')
        self.page.keyboard.type('kb-done', delay=90)
        self.page.wait_for_timeout(600)
        rows = self.page.evaluate(self.OPEN_JS)['rows']
        self.assertIn('kb-done', rows, '搜 kb-done 应该筛出这一页，实际 %r' % rows[:6])

    def test_enter_navigates_to_selected_page(self):
        """选中页面回车 → 真的跳到 /page/<名字>。

        ⚠️ 这里踩过一个坑：`navigate()` 的签名是 `(target, arg)`，
        第一个参数是 **target 类型**不是路径。传 `'/page/x'` 会掉到 default
        分支当页面名去查 —— 面板关了、页面没跳，看起来像「回车没反应」。
        """
        self._open()
        self.page.keyboard.type('kb-issue', delay=80)
        self.page.wait_for_timeout(600)
        rows = self.page.evaluate(self.OPEN_JS)['rows']
        self.assertEqual(rows[0], 'kb-issue', '首候选应该精确命中 kb-issue，实际 %r' % rows[:3])
        self.page.keyboard.press('Enter')
        self.page.wait_for_timeout(1600)
        self.assertEqual(self.page.evaluate("() => !!document.querySelector('.kb-palette')"), False,
                         '执行后面板应该关掉')
        path = self.page.evaluate("() => location.pathname")
        self.assertIn('/page/kb-issue', path,
                      '回车应该跳到 kb-issue 页，实际停在 %s' % path)

    def test_escape_closes_and_restores_scroll(self):
        """Esc 关闭，并把 body 的 overflow 还原（否则页面从此不能滚）。"""
        self._open()
        self.assertTrue(self.page.evaluate(self.OPEN_JS), '面板没开')
        self.page.keyboard.press('Escape')
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate("() => !!document.querySelector('.kb-palette')"), False)
        self.assertEqual(self.page.evaluate("() => document.body.style.overflow"), '',
                         '关闭后没有还原 body 滚动')

    def test_click_outside_closes(self):
        """触屏没有 Esc —— 点浮层外面必须能关。"""
        self._open()
        self.assertTrue(self.page.evaluate(self.OPEN_JS), '面板没开')
        self.page.mouse.click(20, 20)
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.evaluate("() => !!document.querySelector('.kb-palette')"), False,
                         '点浮层外面没能关掉（触屏上就没有出口了）')

    def test_tab_cycles_groups(self):
        """Tab 循环「全部 → 页面 → 命令」。"""
        self._open()
        groups = []
        for _ in range(3):
            self.page.keyboard.press('Tab')
            self.page.wait_for_timeout(350)
            groups.append(self.page.evaluate(self.OPEN_JS)['tab'])
        self.assertEqual(groups, ['页面', '命令', '全部'],
                         'Tab 分组循环不对：%r' % groups)


# ══════════════════════════════════════════════════════════
# 斜杠菜单（`/h1` `/list` `/code` …）
# ══════════════════════════════════════════════════════════


class TestSlashMenu(Base):
    """编辑器里敲 `/h1` 出 `# `，而不是字面插入 `/h1`。

    这条对应 kb-issue 里那句「现在**原样插入字面 `/h1`**」。
    斜杠菜单是 show-hint 驱动的插件，所以断言要落在**编辑器的真实内容**
    与光标上 —— 而不是「弹窗出现过」。弹窗只是手段。
    """

    PAGE = '__e2e-slash'

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    RESET = """() => {
      const cm = window.cm;
      cm.setValue(''); cm.clearHistory(); cm.setCursor({line: 0, ch: 0});
      cm.focus();
      if (cm.state.vim && cm.state.vim.insertMode) CodeMirror.Vim.exitInsertMode(cm);
      return true;
    }"""
    GET = """() => { const c = window.cm.getCursor();
      return window.cm.getValue() + '\u0000' + c.line + ':' + c.ch; }"""
    HINT_COUNT = """() => { const el = document.querySelector('.CodeMirror-hints');
      return el ? el.querySelectorAll('li').length : 0; }"""

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, 'placeholder'])
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2400)

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    def _type_slash(self, word):
        """进插入模式，敲 `/word`，返回弹窗候选数。"""
        self.page.evaluate(self.RESET)
        self.key('Escape', 'Escape')
        self.page.wait_for_timeout(150)
        self.key('i')
        self.page.wait_for_timeout(250)
        for ch in ['/'] + list(word):
            self.key(ch)
            self.page.wait_for_timeout(120)
        self.page.wait_for_timeout(420)
        return self.page.evaluate(self.HINT_COUNT)

    def test_h1_becomes_heading_not_literal(self):
        """`/h1` + Enter → 正文变成 `# `，光标在 `#` 之后。"""
        n = self._type_slash('h1')
        self.assertGreater(n, 0, '敲 /h1 没弹出斜杠菜单')
        self.key('Enter')
        self.page.wait_for_timeout(400)
        text, cur = self.page.evaluate(self.GET).split('\u0000')
        self.assertEqual(text, '# ', '`/h1` 应该变成 `# `，实际是 %r' % text)
        self.assertEqual(cur, '0:2', '光标应落在 `# ` 之后，实际 %s' % cur)

    def test_todo_inserts_checkbox(self):
        """`/todo` → `- [ ] `（光标在方括号之后，可以直接打内容）。"""
        n = self._type_slash('todo')
        self.assertGreater(n, 0)
        self.key('Enter')
        self.page.wait_for_timeout(400)
        text, cur = self.page.evaluate(self.GET).split('\u0000')
        self.assertEqual(text, '- [ ] ', '`/todo` 应该变成 `- [ ] `，实际 %r' % text)
        self.assertEqual(cur, '0:6')

    def test_code_block_is_multiline(self):
        """`/code` → 三行围栏块，光标在中间那个空行上（直接打字即内容）。"""
        n = self._type_slash('code')
        self.assertGreater(n, 0)
        self.key('Enter')
        self.page.wait_for_timeout(500)
        text, cur = self.page.evaluate(self.GET).split('\u0000')
        self.assertEqual(text, '```\n\n```', '`/code` 应该插入围栏块，实际 %r' % text)
        self.assertEqual(cur, '1:0', '光标应落在中间空行，实际 %s' % cur)

    def test_slash_inside_word_does_not_trigger(self):
        """正文中间的 `/h1`（前面不是空白）不该弹 —— 否则路径、日期全被劫持。"""
        self.page.evaluate(self.RESET)
        self.page.evaluate("""() => { window.cm.setValue('abc'); window.cm.setCursor({line:0,ch:3}); }""")
        self.key('Escape', 'Escape')
        self.page.wait_for_timeout(150)
        self.key('i')
        self.page.wait_for_timeout(250)
        for ch in ['/', 'h', '1']:
            self.key(ch)
            self.page.wait_for_timeout(120)
        self.page.wait_for_timeout(420)
        self.assertEqual(self.page.evaluate(self.HINT_COUNT), 0,
                         '`abc/h1` 里的斜杠不该触发菜单')

    def test_slash_inside_fence_does_not_trigger(self):
        """围栏代码块里的 `/h1` 是字面内容，不该弹。"""
        self.page.evaluate(self.RESET)
        self.page.evaluate("""() => { window.cm.setValue('```'); window.cm.setCursor({line:1,ch:0}); }""")
        self.key('Escape', 'Escape')
        self.page.wait_for_timeout(150)
        self.key('i')
        self.page.wait_for_timeout(250)
        for ch in ['/', 'h', '1']:
            self.key(ch)
            self.page.wait_for_timeout(120)
        self.page.wait_for_timeout(420)
        self.assertEqual(self.page.evaluate(self.HINT_COUNT), 0,
                         '围栏块里的 `/h1` 不该触发菜单')


@unittest.skipUnless(_shutil.which('nvim') or os.path.exists('/usr/sbin/nvim'),
                     '差分测试需要真 nvim 作为 oracle')
class TestVimDiffAgainstNvim(Base):
    PAGE = '__e2e-vimdiff'
    NVIM = _shutil.which('nvim') or '/usr/sbin/nvim'

    # (文本, 起始行, 起始列, 按键)
    CASES = [
    # ── 纵向边界（motion 失败） ──
    ('abc\ndef\nghi', 0, 1, 'k'), ('abc\ndef\nghi', 0, 1, 'dk'),
    ('abc\ndef\nghi', 2, 1, 'j'), ('abc\ndef\nghi', 2, 1, 'dj'),
    ('abc\ndef\nghi', 1, 1, '5j'), ('abc\ndef\nghi', 1, 1, 'd5j'),
    ('abc\ndef\nghi', 1, 1, 'd5k'), ('abc\ndef\nghi', 1, 1, 'c5j'),
    ('abc\ndef\nghi', 0, 0, 'dd'), ('abc\ndef', 1, 0, 'dd'),
    ('a', 0, 0, 'dd'), ('abc\ndef\nghi', 1, 0, '3dd'),
    # ── 缩进 ──
    ('abc\ndef\nghi', 0, 0, '>>'), ('abc\ndef\nghi', 0, 2, '>>'),
    ('abc\ndef\nghi', 0, 0, '>j'), ('abc\ndef\nghi', 0, 0, '2>>'),
    ('  abc\ndef', 0, 3, '<<'), ('abc\ndef\nghi', 0, 0, '=j'),
    # ── 文本对象 ──
    ('foo bar baz', 0, 0, 'diw'), ('foo bar baz', 0, 4, 'diw'),
    ('foo bar baz', 0, 3, 'diw'), ('foo bar baz', 0, 0, 'daw'),
    ('foo bar baz', 0, 4, 'daw'), ('foo(bar, baz)', 0, 3, 'di('),
    ('foo(bar, baz)', 0, 3, 'da('), ('"abc def" x', 0, 2, 'di"'),
    # ── 行内移动 ──
    ('abc def ghi', 0, 0, '$'), ('abc def ghi', 0, 10, '0'),
    ('   abc', 0, 0, '^'), ('abc def', 0, 0, 'w'), ('abc def', 0, 6, 'b'),
    ('abc def', 0, 0, 'e'), ('abc def', 0, 2, 'W'), ('abc-def', 0, 0, 'W'),
    ('abc def', 0, 0, '3l'), ('abc def', 0, 5, '3h'),
    # ── 搜索 ──
    ('abc def abc', 0, 0, '/abc\r'), ('abc def abc', 0, 0, '?\r'),
    # ── operator + 搜索（落点必须取匹配起点，不能经过行边界 clamp） ──
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 0, 0, 'd/eta\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 0, 0, 'd/beta\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 4, 0, 'd?alpha\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 3, 0, 'd?alpha\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 4, 0, 'd?zeta\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 0, 2, 'd?lpha\r'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 0, 0, 'c/eta\rX\x1b'),
    ('alpha\nbeta\ngamma\ndelta\nepsilon', 0, 0, 'y/beta\r'),
    ('foo\nbar\nfoo', 0, 0, 'd*'),
    # ── 插入与追加 ──
    ('abc\ndef', 0, 1, 'iXX\x1b'), ('abc\ndef', 0, 1, 'aXX\x1b'),
    ('abc\ndef', 0, 1, 'AXX\x1b'), ('abc\ndef', 0, 1, 'IXX\x1b'),
    ('abc\ndef', 0, 1, 'oXX\x1b'), ('abc\ndef', 0, 1, 'OXX\x1b'),
    ('abc\ndef', 0, 1, 'ccXX\x1b'), ('abc\ndef', 0, 1, 'SXX\x1b'),
    ('abc\ndef', 0, 1, 'CXX\x1b'), ('abc\ndef', 0, 1, 'sX\x1b'),
    # ── 替换 ──
    ('abcdef', 0, 1, 'rX'), ('abcdef', 0, 1, '3rX'), ('abcdef', 0, 1, 'RXY\x1b'),
    # ── 复制粘贴 ──
    ('abc\ndef', 0, 0, 'yyp'), ('abc\ndef', 0, 0, 'yyP'),
    ('abc\ndef', 0, 0, 'ddp'), ('abcdef', 0, 1, 'xp'),
    ('abc\ndef', 0, 0, 'yiwp'), ('abc\ndef', 0, 0, 'yaW\x1b'),
    # ── 大小写 ──
    ('abc def', 0, 0, '~'), ('abc def', 0, 0, '3~'),
    ('ABC DEF', 0, 0, 'guu'), ('abc def', 0, 0, 'gUU'),
    ('abc def', 0, 0, 'g~~'), ('abc def', 0, 0, 'gUiw'),
    # ── 合并 ──
    ('abc\ndef', 0, 0, 'J'), ('abc\ndef\nghi', 0, 0, '3J'),
    ('abc\ndef\nghi', 1, 0, 'gJ'),
    # ── 撤销/重做（在同一个编辑之后） ──
    ('abc\ndef', 0, 0, 'ddu'), ('abc\ndef', 0, 0, 'dd\x12u'),
    # ── 段落运动与「排他 motion 行级化」（:help exclusive-linewise）──
    # 这是 kb-issue 里记的「d} 落点差一行」。真根因是这条规则从未实现：
    # 终点落在真空行行首、且起点在行首缩进内时，operator 按行级处理，
    # 删掉的是 **[起点行, 落点行)** —— 不含落点那个空行。
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 0, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 1, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 1, 1, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 2, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 3, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 4, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 5, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 6, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 7, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 8, 0, 'd}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 0, 0, 'y}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 1, 0, 'y}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 3, 0, 'y}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 1, 0, 'c}X\x1b'),
    # 缩进行：判据是 ch <= 首个非空白（实测 0/1/2 → 行级，3/4 → 字符级）
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 1, 0, 'd}'),
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 1, 1, 'd}'),
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 1, 2, 'd}'),
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 1, 3, 'd}'),
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 3, 0, 'd}'),
    ('  A1\n  A2\n  A3\n\n  B1\n  B2\n\n\n  C1\n  C2', 4, 2, 'd}'),
    # 只有空白的「空行」不算段落边界（isBoundary 看行是否为空）
    ('  A1\n  A2\n  A3\n  \n  B1\n  B2\n  \n  \n  C1\n  C2', 1, 0, 'd}'),
    ('  A1\n  A2\n  A3\n  \n  B1\n  B2\n  \n  \n  C1\n  C2', 1, 2, 'y}'),
    # 计数
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 0, 0, '2d}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 0, 0, 'd2}'),
    # 纯 motion：走到文件末尾时落在**最后一个字符**上（不是末行行首）
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 0, 0, '}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 6, 0, '}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 8, 0, '}'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 3, 0, '}'),
    # 反方向不受影响（回归保护）
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 8, 0, '{'),
    ('A1\nA2\nA3\n\nB1\nB2\n\n\nC1\nC2', 6, 0, '{'),
    # ── 视觉模式 ──
    ('abc\ndef\nghi', 0, 0, 'Vjd'), ('abc\ndef\nghi', 0, 0, 'vjd'),
    ('abc\ndef\nghi', 0, 0, 'Vj>'), ('abc\ndef\nghi', 0, 0, 'vllcX\x1b'),
    ('abc\ndef', 0, 0, 'Vd'), ('abc\ndef', 0, 0, 'vlld'),
# ── 追加矩阵 ──
    ('abc\ndef\nghi', 1, 1, 'gg'), ('abc\ndef\nghi', 1, 1, 'G'),
    ('abc\ndef\nghi', 1, 1, '2G'), ('abc\ndef\nghi', 1, 1, '1G'),
    ('abc\ndef\nghi', 1, 1, 'dG'), ('abc\ndef\nghi', 1, 1, 'dgg'),
    ('abc\ndef\nghi', 1, 1, 'yG'), ('abc\ndef\nghi', 1, 1, 'cG\x1b'),
    ('abc\ndef', 1, 1, 'ggdG'), ('abc\ndef', 0, 0, 'Gdgg'),
    ('abc def', 0, 0, 'dw'), ('abc def', 0, 3, 'dw'),
    ('abc def', 0, 6, 'dw'), ('abc  def', 0, 3, 'dw'),
    ('abc def', 0, 0, 'cw\x1b'), ('abc  def', 0, 0, 'cw\x1b'),
    ('abc def', 0, 3, 'cw\x1b'), ('abc def', 0, 6, 'cw\x1b'),
    ('  abc', 0, 0, 'dw'), ('abc', 0, 0, 'dw'),
    ('abc def', 0, 0, 'dW'), ('abc.def', 0, 0, 'dW'),
    ('abc def', 0, 0, 'cW\x1b'), ('abc def', 0, 3, 'cW\x1b'),
    ('abc\ndef\nghi', 0, 0, 'cjX\x1b'), ('abc\ndef\nghi', 0, 0, 'ckX\x1b'),
    ('abc\ndef', 0, 1, 'D'),
    ('abc\ndef', 0, 1, 'd$'), ('abc\ndef', 0, 1, 'd0'),
    ('abc\ndef', 0, 2, 'd^'), ('  abc\ndef', 0, 2, 'd^'),
    ('abc\ndef', 0, 0, 'yyP'),
    ('abc\ndef', 1, 0, 'yyP'),
    ('abc\ndef\nghi', 0, 0, '2yyP'),
    ('abc\ndef', 0, 0, 'yGp'),
    ('abc\ndef', 0, 0, 'gJ'),
    ('abc\ndef\nghi', 0, 0, 'gJ'),
    ('a\nb\nc\nd', 0, 0, '3>>'),
    ('a\nb\nc\nd', 0, 0, '3<<'),
    ('  a\n  b\n  c', 0, 2, 'Vj<<'),
    ('abc', 0, 0, 'rX'), ('abc', 0, 2, 'rX'), ('abc', 0, 0, '3rx'),
    ('a\nb\nc', 0, 0, '3rx'), ('abc\ndef', 0, 0, 'rx'),
    ('abc', 0, 1, 'sX\x1b'), ('abc', 0, 0, 'sX\x1b'),
    ('abc', 0, 0, '3sX\x1b'), ('abc', 0, 2, '3sX\x1b'),
    ('abc def', 0, 0, 'RXX\x1b'), ('abc def', 0, 4, 'RXX\x1b'),
    ('abcdef', 0, 0, 'l'), ('abcdef', 0, 5, 'l'), ('abcdef', 0, 0, 'h'),
    ('abcdef', 0, 1, '5h'), ('abcdef', 0, 1, '9l'),
    ('  abc', 0, 0, 'IXX\x1b'), ('  abc', 0, 4, 'AXX\x1b'),
    ('', 0, 0, 'iXX\x1b'), ('', 0, 0, 'aXX\x1b'), ('', 0, 0, 'oX\x1b'),
    ('', 0, 0, 'dd'), ('', 0, 0, 'x'), ('', 0, 0, 'D'),
    ('abc', 0, 0, 'o\x1b'), ('abc', 0, 0, 'O\x1b'),
    ('abc\ndef', 0, 0, 'VjX\x1b'), ('abc\ndef', 0, 0, 'VjJ'),
    ('abc\ndef', 0, 0, 'VjrX'), ('abc\ndef', 0, 0, 'VjgJ'),
    ('abc\ndef', 0, 0, 'ggVGd'), ('abc\ndef\nghi', 1, 0, 'Vk>'),
    ('abc\ndef', 0, 0, 'v$d'), ('abc\ndef', 0, 0, 'v$h d'),
    ('abc def ghi', 0, 0, 'vey'), ('abc def ghi', 0, 0, 'veyP'),
    ('abc', 0, 0, '3rx'), ('abc', 0, 0, '2rx'), ('abc', 0, 0, '4rx'),
    ('abc', 0, 1, '2rx'), ('abc', 0, 1, '3rx'), ('abcde', 0, 1, '4rx'),
    ('abcde', 0, 1, '5rx'), ('a', 0, 0, '2rx'), ('ab', 0, 0, '2rx'),
    ('abc\ndef', 0, 0, '*'), ('abc abc abc', 0, 0, '*n'),
    ('abc abc abc', 0, 0, '*N'), ('abc abc abc', 0, 8, '?abc\r'),
    ('abc abc abc', 0, 0, '/abc\rn'), ('abc abc abc', 0, 0, '/abc\rN'),
    ('x\ny', 0, 0, '/y\r'), ('x\ny', 0, 0, '/zzz\r'),
    ('abc', 0, 0, 'ma'), ('abc\ndef', 0, 0, 'maj`a'),
    ('abc\ndef\nghi', 0, 0, 'magg`a'), ('abc\ndef\nghi', 2, 1, 'magg`a'),
    ('abcdef', 0, 0, 'fxd'), ('abcdef', 0, 0, 'fx;d'),
    ('abcdef', 0, 0, 'dfx'), ('abcdef', 0, 5, 'Fxd'),
    ('abcabc', 0, 0, 'dtx'), ('abcabc', 0, 0, 'ctx\x1b'),
    ('a.b.c', 0, 0, 'f.d'), ('a.b.c', 0, 0, 't.d'),
    ('abc def', 0, 0, 'wx'), ('abc def', 0, 0, 'wdw'),
    ('abc def ghi', 0, 4, 'bdw'), ('abc def ghi', 0, 4, 'bdb'),
    ('abc def', 0, 0, 'emx'), ('abc def', 0, 0, 'eD'),
    ('abc\ndef\nghi', 0, 4, '2dd'), ('abc\ndef\nghi', 1, 4, '2dd'),
    ('abc\ndef\nghi', 2, 0, '2dd'), ('abc\ndef\nghi', 2, 0, '3dd'),

# ── 更多边界（motion 失败族） ──
    ('abc\ndef\nghi', 2, 0, 'c5j'), ('abc\ndef\nghi', 2, 0, 'y5j'),
    ('abc\ndef\nghi', 0, 0, 'd5k'), ('abc\ndef\nghi', 2, 2, 'd5k'),
    ('a\nb\nc\nd\ne', 4, 0, 'j'), ('a\nb\nc\nd\ne', 0, 0, 'k'),
    ('a\nb\nc\nd\ne', 4, 0, 'dj'), ('a\nb\nc\nd\ne', 0, 0, 'dk'),
    # ── changelist `g;` / `g,`（oracle = nvim getchangelist() + 光标） ──
    ('1\n2\n3\n4\n5\n6\n7\n8', 1, 0, 'dd3jdd2jddg;g;g;g,'),
    ('1\n2\n3\n4\n5\n6\n7\n8', 0, 0, '3jg;'),
    ('abcdef', 0, 0, 'xllxxg;g;'),
    ('a\nb\nc\nd\ne\nf', 1, 0, 'ddjddg;g;'),
    ('a\nb\nc\nd\ne\nf', 1, 0, '2ddg;g;'),
    ('a\nb\nc', 0, 0, 'oX\x1boY\x1bg;g;g,'),
    ('1\n2\n3\n4\n5', 0, 0, '2jddg;g;g;g,g,g,'),
    # ── dd 的区间族（粘行 = 数据损坏，逐例与 nvim 对过） ──
    ('a\nb\nc', 1, 0, 'dd'), ('a\n\nb', 1, 0, 'dd'),
    ('a\nb\nc', 2, 0, 'dd'), ('a\nb\nc', 0, 0, 'dd'),
    ('a\nb\nc\nd', 1, 0, '2dd'), ('a\nb\nc\nd', 2, 0, '2dd'),
    ('a\nb\nc\nd\ne', 1, 0, '2dd'),
    ('a', 0, 0, 'dd'), ('a\nb\nc', 0, 0, 'dG'), ('a\nb\nc', 1, 0, 'd5j'),
    ('a\nb\nc\nd', 1, 0, 'Vjd'), ('a\nb\nc\nd', 1, 0, 'Vd'),
    ('abc\ndef', 0, 0, 'VjrX'), ('abc\ndef', 0, 0, 'VrX'),
    ('abc\ndef', 0, 0, 'Vjd'), ('abc\ndef', 1, 0, 'Vjd'),
    ('abc\ndef\nghi', 0, 0, 'VjjrX'),
    # ── dd 的 curswant ──
    ('  abc\ndef\nghi', 0, 2, 'dd'), ('  abc\ndef\nghi', 0, 5, 'dd'),
    ('abc\n  def\nghi', 0, 1, '2dd'), ('abc\n  def\nghi', 0, 5, '2dd'),
    ('abc\ndef\nghi', 2, 2, 'dd'), ('abc\ndef', 1, 1, 'dd'),
    # ── >> 的 curswant（含连续） ──
    ('abc\ndef', 0, 3, '>>'), ('abc\ndef', 0, 1, '>>'),
    ('  abc\ndef', 0, 3, '<<'), ('abcdef\nx', 0, 5, '>>'),
    ('abcdef\nx', 0, 5, '<<'), ('abc\ndef', 0, 2, '>j'),
    # ── 文本对象更多 ──
    ('foo bar baz', 0, 6, 'diw'), ('foo bar baz', 0, 8, 'diw'),
    ('foo(bar, baz)', 0, 4, 'di('), ('foo(bar, baz)', 0, 8, 'da('),
    ("'abc def' x", 0, 2, "di'"), ('<abc def> x', 0, 2, 'dit'),
    ('[abc] x', 0, 2, 'di['), ('{abc} x', 0, 2, 'di{'),
    ('foo\n\nbar', 0, 0, 'dip'), ('a\nb\nc', 1, 0, 'dip'),
    # ── 行内移动边界 ──
    ('abc', 0, 0, '$'), ('abc', 0, 2, '$'), ('abc', 0, 0, 'l'),
    ('abc', 0, 2, 'l'), ('abc', 0, 0, 'h'), ('abc', 0, 0, '10l'),
    ('  ', 0, 0, '$'), ('', 0, 0, '$'),
    # ── 词移动边界 ──
    ('abc def', 0, 6, 'w'), ('abc def', 0, 0, 'b'), ('abc def', 0, 2, 'e'),
    ('abc  def', 0, 2, 'w'), ('abc.def', 0, 0, 'w'), ('abc.def', 0, 0, 'W'),
    # ── 大小写边界 ──
    ('abc', 0, 2, '~'), ('abc', 0, 0, '3~'), ('abc def', 0, 4, 'gUiw'),
    ('ABC', 0, 2, 'guu'), ('abc', 0, 0, 'gUgU'),
    # ── J 合并 ──
    ('abc\ndef', 0, 1, 'J'), ('abc\n  def', 0, 0, 'J'),
    ('abc\n\ndef', 0, 0, 'J'), ('abc\ndef', 0, 0, '5J'),
    # ── 视觉模式边界 ──
    ('abc\ndef', 0, 2, 'Vd'), ('abc\ndef', 0, 1, 'Vjd'),
    ('abc\ndef', 0, 0, 'vlld'), ('abc\ndef', 0, 2, 'vlld'),
    ('abc\ndef', 0, 0, 'VjcX\x1b'), ('abc\ndef', 0, 0, 'Vjy'),
    # ── x / X 边界 ──
    ('abc', 0, 2, 'x'), ('abc', 0, 2, 'X'), ('abc', 0, 0, 'X'),
    ('abc', 0, 0, '3x'), ('abc', 0, 2, 'x'),
    ]

    CREATE_JS = TestChineseInput.CREATE_JS
    PURGE_JS = TestChineseInput.PURGE_JS
    EXISTS_JS = TestChineseInput.EXISTS_JS

    def setUp(self):
        super().setUp()
        self.page.goto(URL + '/', wait_until='domcontentloaded')
        self.page.wait_for_timeout(900)
        self.page.evaluate(self.PURGE_JS, self.PAGE)
        self.page.evaluate(self.CREATE_JS, [self.PAGE, 'placeholder for vimdiff'])

    def tearDown(self):
        try:
            self.page.goto(URL + '/', wait_until='domcontentloaded')
            self.page.wait_for_timeout(400)
            self.page.evaluate(self.PURGE_JS, self.PAGE)
            self.assertEqual(self.page.evaluate(self.EXISTS_JS, self.PAGE), 404)
        finally:
            super().tearDown()

    RESET = """([text, l, c]) => {
      const cm = window.cm;
      cm.focus();
      if (cm.state.vim && cm.state.vim.insertMode) CodeMirror.Vim.exitInsertMode(cm);
      cm.setValue(text); cm.clearHistory(); cm.setCursor({line: l, ch: c});
      /* 换文档：changelist 与「改动基线」都必须复位，否则上一条用例的
       * 改动条目会串到下一条，`g;` 跳到泡影位置（假红）。 */
      try {
        CodeMirror.Vim.getVimGlobalState_().changeList.reset();
        cm.state.vim.kbLastHistory = null;
        delete cm.state.vim.kbCmdStartCursor;
        cm.state.vim.kbCmdLinewise = false;
      } catch (e) {}
      return cm.getValue();
    }"""
    GET = """() => { const c = window.cm.getCursor();
      return window.cm.getValue() + '\\u0000' + c.line + ':' + c.ch; }"""

    def norm(self, text):
        """去掉尾随换行、把 tab 换成两个空格。

        尾随换行不是「内容」：nvim 的 `:write` 会在文末补一个，CodeMirror
        的 getValue() 是行的 join('\n') 不含它。tab / 空格是配置差异
        （nvim 侧统一设 expandtab shiftwidth=2），只比缩进级数。
        """
        return '\n'.join(l.replace('\t', '  ') for l in text.rstrip('\n').split('\n'))

    @staticmethod
    def _key(k):
        # Playwright 的 press() 只认按键名，控制字符必须先翻译；
        # 直接喂 '\x12' 会报 Keyboard.press: Unknown key。
        return {'\x1b': 'Escape', '\r': 'Enter', '\x12': 'Control+r',
                '\x01': 'Control+a', '\x04': 'Control+d', '\x17': 'Control+w'}.get(k, k)

    def run_nvim(self, text, line, ch, keys):
        tmp = tempfile.mkdtemp(prefix='e2e-vimdiff-')
        try:
            path = os.path.join(tmp, 'doc.txt')
            with open(path, 'w') as f:
                f.write(text)
            script = os.path.join(tmp, 'run.vim')
            esc = keys.replace('\\', '\\\\').replace('"', '\\"')
            with open(script, 'w') as f:
                f.write('set nomore expandtab shiftwidth=2 tabstop=2\n')
                f.write('silent edit %s\n' % path)
                f.write('call cursor(%d, %d)\n' % (line + 1, ch + 1))
                f.write('call feedkeys("%s", "xt")\n' % esc)
                f.write('call writefile([string(line(".")-1).":".string(col(".")-1)], '
                        '"%s.meta")\n' % path)
                f.write('silent write\nqa!\n')
            subprocess.run([self.NVIM, '--headless', '-u', 'NONE', '-c', 'source ' + script],
                           capture_output=True, timeout=60)
            with open(path) as f:
                got = f.read()
            with open(path + '.meta') as f:
                meta = f.read().strip()
            return got, meta
        finally:
            _shutil.rmtree(tmp, ignore_errors=True)

    def test_key_sequences_match_nvim(self):
        """262 条按键序列跑下来，全文与光标都必须与 nvim 一致。

        一条断言覆盖整张表：差哪一条会在消息里点名（文本 + 期望 + 实际），
        不让「改一条坏三条」悄悄过去。
        """
        self.page.goto(URL + '/edit/' + self.PAGE, wait_until='networkidle')
        self.page.wait_for_timeout(2200)
        bad = []
        for text, line, ch, keys in self.CASES:
            # nvim 的 cursor() 会把列夹到行内；CodeMirror 的 setCursor 不会。
            # 不夹的话「初始位置」本身就不同，比出来全是假红。
            ch2 = min(ch, max(0, len(text.split('\n')[line]) - 1))
            self.page.evaluate(self.RESET, [text, line, ch2])
            # 复位「待决输入状态」：上一条用例可能停在 `d` / `f` / `r` 这种前缀
            # 状态，不清的话后续按键会被它吃掉 —— 看起来像 bug，是用例串味。
            self.page.keyboard.press('Escape')
            self.page.keyboard.press('Escape')
            self.page.wait_for_timeout(120)
            for k in keys:
                self.page.keyboard.press(self._key(k))
                self.page.wait_for_timeout(45)
            self.page.wait_for_timeout(180)
            got_text, got_cur = self.page.evaluate(self.GET).split('\u0000')
            want_text, want_cur = self.run_nvim(text, line, ch2, keys)
            if self.norm(got_text) != self.norm(want_text) or got_cur != want_cur:
                bad.append('%r @%d:%d  期望 %r %s / 实际 %r %s'
                           % (keys, line, ch2, want_text, want_cur, got_text, got_cur))
        self.assertEqual(bad, [], '与 nvim 不一致：\n  ' + '\n  '.join(bad))


if __name__ == '__main__':
    unittest.main(verbosity=2)
