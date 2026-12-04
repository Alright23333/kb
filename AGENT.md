# AGENTS.md — KB 项目开发指南

> 本文件面向 AI 开发助手。修改本仓库前请阅读本文件，避免违背设计原则的修改。

## 技能小结（先读这段）

本项目当前**只有一份前端**（`ui-lazyvim` 分支，已接管生产 `8080`）：

| 层 | 文件 | 规模 |
|---|---|---|
| 页面外壳 | `templates/index.html` | 954 行（CSS 63-773、DOM 773-954）|
| 应用逻辑 | `static/app.js` | 4895 行（最后约 300 行是 vim 层）|
| 插件内核 | `static/plugin.js` | 475 行（lazy.nvim 模型）|
| 面板容器 | `static/panel.js` | 247 行 |
| 插件实现 | `static/plugins/` | 10 个 |
| 主题 | `static/themes/` | 结构层 + 4 flavour |
| 离线壳 | `static/sw.js` | 135 行（**改外壳必须 bump VERSION**）|

旧版单文件模板（5234 行）在 `main` 分支，**不在**当前工作区 —— 本文里
凡是提到 `applyCustomCSS`、`insertRef`、`openPalette`、`resetMobilePreview`、
`updateFABVisibility`、`sidebar.classList.add('open')` 这类名字的条目，都是
**旧版的历史教训**，对应代码已经不存在了；教训本身仍然有效，但要按新的
位置去找（见「旧教训在新代码里的落点」一节）。

## 项目定位

KB 是一个**人能用、AI 也能用**的双链笔记系统。
核心设计：**Markdown 是唯一权威源，存储引擎只做「内容 → 结构化索引」。**

## 不可违背的设计原则

1. **单一命名空间**：页面名 = 链接目标 = URL 键。不要引入 `slug`/`title` 分离。
2. **大小写不敏感**：所有 `name` 和 `target_name` 查询必须 `COLLATE NOCASE`。Python 侧用 `casefold()` 去重。
3. **FTS 触发器是自动同步的**：不要手动维护 `pages_fts`，插入/更新/删除 `pages` 后 SQLite 触发器会自动更新索引。
4. **refs 写入必须 delete-then-insert**：不要只插不删，否则「删掉的引用」会残留在 `refs` 表里。
5. **前端是单页应用**：所有视图切换靠 CSS `display`，不重新加载页面。

## 各层职责

### `database.py` — 存储引擎

- Schema 定义、FTS5 虚拟表、自动同步触发器
- 连接管理：`get_db()` 返回 WAL + foreign_keys 的 aiosqlite 连接
- 只读操作（查询）走 `aiosqlite.Row`，写操作走 `await db.commit()`

### `parse.py` — Markdown 解析

- 纯函数，无 I/O，可被 API 层和导入器共用
- 返回 `{"links": set, "tags": set, "properties": dict}`
- **三个信号都剥代码**（2026-11-27 改）：`_strip_code()` = 缩进代码块 → 围栏/行内反引号，`extract_tags` / `extract_links` / `extract_properties` 共用。改动前只有 tags 过 `CODE_RE`，链接和属性完全不过 —— refs 表里躺着 21 条假链接（`[[tool.uv.index]]` 是 pyproject 的 TOML 表头）、2 条假属性
- **缩进代码块判据**（`INDENT_CODE_LINE_RE`）：4+ **空格**缩进 + 前一行是空行 + 缩进后不是列表子弹/引用标记。**刻意不碰 tab**：真实页面是 Logseq 大纲，`\t\t- #深夜写文`、`\t- [[兵推]]` 是正文；以 markdown-it 为 oracle 全库比对过，tab 缩进会被它判成 code_block（`虚拟主播` 页 L2-L23 整段），一并剥掉会误删 20 个真链接
- 缩进块用「整行置空」而非删行，**行号不变**（`find_link_lines` 等按行号回显的调用方不受影响）
- 标签字符集：`TAG_RE` 要求 `#` 前是词边界，字符集限定 `[\w-]`（2026-10-24 收紧，防止全角标点/URL 锚点/代码内容混入标签）
- `find_link_lines(content, target)`：反链预览取引用原文行（大小写不敏感、含别名），api.py 与 mcp_server.py 共用
- 前端 `TAG_TRIGGER_RE`（`#` 补全触发）与后端 `TAG_RE` 规则保持一致，改一处要同步另一处
- 正则不要动，改了要跑解析单测（`python3 tests/test_parse.py`，37 例）
- **parser 规则一变，`refs` 就是漂移的派生索引** —— 旧标签会留到页面重新保存为止。改完必须跑 `python3 scripts/reindex.py --dry-run` 看差多少，再 `--db <path>` 实际重建（生产库在 `~/services/kb-docker/data/kb.db`）

### `routers/api.py` — REST API

- `_sync(db, page_id, content)`：解析内容 → delete 旧 refs/properties → insert 新的
- `_search(db, q, limit, offset)`：trigram FTS 优先，<3 字符走 LIKE 兜底
- 所有端点 try/finally 确保 `db.close()`
- `update_page` 的改名逻辑：新名不存在才更新 name + 重写 refs.target_name

### 前端（`templates/index.html` + `static/`）— 新架构

页面外壳只放三样东西：设计 token（`<style>` 63-773）、DOM 骨架（773-954）、
vendor 加载（`document.write`，base 前缀先算）。**没有任何应用逻辑**。

应用逻辑全在 `static/app.js`，插件逻辑在 `static/plugin.js` + `static/plugins/`：

- CodeMirror 5（不是 6，CDN `6.65.7` 实际是 `5.65.7`），连同 markdown-it /
  Frappe Gantt / mermaid 全部 vendored 到 `static/vendor/`，不走 CDN
- markdown-it 自定义 `wikilink` 内联规则：`[[target]]` → `<a data-page="target">`
  （规则在 `app.js` 的 `md.renderer.rules.kb_*`，不在模板里）
- 全局事件委托在 `app.js` 底部：`[data-page]` / `[data-tag]` / `[data-nav]`
  / `[data-close]` / `[data-buffer]` …
- `navigate(target, arg)` 是唯一路由入口 → `dispatch()` → 各 `show*()`
  **第一个参数是 target 类型**（`'page'` / `'edit'` / `'graph'` / `'trash'`…），
  不是路径。传 `navigate('/page/x')` 会掉进 `switch` 的 `default` 分支、
  被当成**页面名**去查 —— 界面关了、页面没跳、**一句报错都没有**。
- **主题**：`html[data-scheme="catppuccin-<flavour>"]`，四个 flavour 的
  语义别名与 CodeMirror 分组全在 `static/themes/catppuccin.css`（结构层），
  每个 flavour 只写 15 行色板（latte 例外 48 行）。**不要为某个 flavour
  单独重写规则** —— 加口味只需加一个色板文件 + 在 `themes/index.js` 登记一行
- **自定义 CSS**（`data/custom.css`）**只覆盖变量**，注入 `<style id="custom-css">`。
  不要在 JS 里逐元素写 inline style —— 后渲染的卡片会漏、切主题会残留
- **不要新增 `@media (prefers-color-scheme)` 的第二套变量**：媒体查询块
  特异性 (0,2,0) 会静默压过用户显式选择的 `[data-scheme]`（(0,1,0)）
- **vim 有一条容易漏掉的 operator 规则：排他 motion 行级化**
  （`:help exclusive-linewise`）。当排他 motion 的终点落在**真空行行首**、
  且起点在起始行的**首个非空白列之内**（实测是 `ch <= firstNonWS`，比帮助
  写的 `==` 宽），该 motion 按**行级**处理。判据必须是 motion 名
  （`moveByParagraph`），不能只看形状 —— `d0`/`d^`/`ck` 也符合那个形状。
  另外「删到的是 `[起点行, 落点行)`」，**不含落点那个空行**：
  `expandSelectionToLine` 会 `curEnd.line++`，所以要先把 `curEnd` 收一行。
- **只按「形状」判断语义会误伤大量无关操作**。把「落点在末行」当成
  「删到文件末尾」时漏了 `kbTarget.line > curStart.line`，单行文档里
  `}` 原地不动就命中，`diw`/`dw`/`cw`/`ck`/`~`/`gUiw` 一次坏掉 21 个用例。
- **带 `!important` 的 CSS 声明会压过普通 inline style**。`hint.css` 里
  `.CodeMirror-hints { max-height: 16em !important }`，于是
  `hints.style.maxHeight = '72px'` **完全无效** —— 弹窗仍按 200px 渲染。
  要改就得 `setProperty('max-height', v, 'important')`。
  症状很有迷惑性：top 已经算对了，但元素比预期高，于是它的下缘压过光标。
- **懒加载插件的 `event` 钩子收到的是 payload 对象，不是 cm 本身**。
  `KB.trigger('editor', { cm: c })` 传的是 `{cm}`；直接把入参当编辑器用会
  报 `editor.on is not a function`，插件的补挂流程整个被打断 ——
  表现出来就是「插件装了但不起作用」，控制台里只有一行
  `[plugin catch-up] <name> editor TypeError`。
  另外插件是在**第一次该事件**里才被拉起来的，那时它自己的钩子还没挂上，
  所以必须自己补一次 catch-up（`api.cm` 取当前编辑器挂监听）。
- 移动端不是补丁层，是一等公民：`:touchui` / `:vimui` / `:autoinput` 切换
  输入模式，动作坞 + 数字盘 + tabline 摘要条 + 横向滑切缓冲。设计见
  `docs/MOBILE-INPUT.md`
- 面板一律走 `KBPanel.mount(...)`（`static/panel.js`），它自带 760px
  响应式（overlay 全屏、dock 84% 宽），**新面板不需要自己写媒体查询**
- 编辑器复用同一套 CodeMirror：页面编辑、日记、新建页共用一个实例，
  靠 `state.editing` + `state.current` 区分
- 图谱力导向在 `app.js`（rAF + alpha 冷却，收敛即停），拖动节点置 `_fixed=true`
- 键盘：桌面走 vim（CodeMirror vim keymap）+ `space` which-key + `:` 命令行；
  列表导航（`j`/`k`/`Enter`/计数前缀）是 document 级 capture handler，
  **必须过滤输入焦点、`.CodeMirror-focused`、`isComposing`、touch 模式**
- 体检报告是插件 `health`（`space uh` / `:health` / `/health`），不是视图里的折叠区

### `import_logseq.py` — Logseq 导入

- 全量重建：`_reset_db()` → `init_db()` → 逐页 `import_page()`
- `journals/2026_6_18.md` → 页面名 `2026-06-18`
- `pages/子目录/页面.md` → 页面名 `子目录/页面`
- `_reset_db()` 会删除 `kb.db`、`kb.db-wal`、`kb.db-shm` 三个文件

### `mcp_server.py` — MCP Server（工具定义）

- 17 个工具（读/写/行级修改/版本恢复），直连 SQLite 不走 FastAPI
- **两种传输共用同一份工具定义**：
  - stdio：`python mcp_server.py`（本地 Claude Desktop / 跨设备 over SSH）
  - Streamable HTTP：`python mcp_http.py`（服务端常驻，一份进程服务多个客户端）
  - 选 HTTP 的理由：stdio 下每个客户端都拉起一份 python（本机一度 4 份，各 ~80MB PSS）
- HTTP 端点**不鉴权** → 必须绑 `127.0.0.1`，对外只走 SSH / 受控代理
- `search` 返回体每条带内容摘要片段（`_snippet()`）；追加类工具走共用 `_append()` helper，改追加逻辑只动它
- `get_page` 返回 JSON，`content` 为独立字段——元信息不再混入正文，返回值可安全喂回 `update_page`
- 行级修改用 `append_to_page`（追加）与 `delete_lines`（1-based 行号区间删除），减少全文覆盖风险
- `_sync_refs()` 与 api.py 的 `_sync()` 逻辑对等，改解析逻辑时两边同步改
- 注意陷阱 #12：环境变量白名单问题
- **`frowid` ≠ `f.rowid`**：FTS5 表的行标识是 `f.rowid`，写成 `frowid` 会被当成不存在的列，`OperationalError` 被 LIKE 兜底静默吞掉（[[2026-11-20]] 真踩过，见陷阱 #38）

### `mcp_public.py` — 公开只读子集（对外开放专用）

- 8 个 `public_*` 工具，**没有任何写操作**；给 AI 机器人（QQ 群等）用的第二入口
- 隔离三层，缺一不可：
  1. **无写工具** —— 越权也改不了
  2. **SQL 白名单** —— 每条查询追加 `AND p.id IN (SELECT source_id FROM refs WHERE kind='tag' AND lower(target_name)='public')`。不是靠 prompt 约束模型"不要看"
  3. **统一话术** —— 私有页与不存在页都返回 `Page 'x' not found`，堵存在性探测
- **元数据也要过筛**：`links` / `backlinks` / `tags` 每个都加同样子查询。曾实测私有页名从 `links` 泄露（`树莓-小组进阶` 链向 4 个私有页）
- 只读性在**连接层**强制：`file:...?mode=ro` + `PRAGMA query_only=ON`
- ⚠️ `data/` **不能**挂 `:ro`：KB 是 WAL 模式，SQLite 打开 WAL 库必须能创建/写 `-shm`，只读挂载直接 `unable to open database file`
- 工具名一律带 `public_` 前缀 —— AstrBot 的 `FuncToolManager` 以工具名做 key，同名会互相覆盖
- 标签名由 `KB_PUBLIC_TAG` 决定（默认 `public`）；网页给某页正文加 `#public` 后**立刻生效**，不需重启也不需重建索引（写入时 api.py / mcp_server.py 都会重算 refs）

### `timeutil.py` — 时区固定

- import 即固定进程时区（`TZ` env + `time.tzset()`），默认 `Asia/Shanghai`，`KB_TZ` 可覆盖
- **每个写库的入口都要 import**（`database.py` / `export.py` / `import_logseq.py` / `mcp_server.py`）
- 容器里还需 `TZ=Asia/Shanghai`（compose 已配）——两者缺一不可，见陷阱 #31

### `tests/` / `scripts/`

- `tests/` 单元测试（32 例）：标签/URL 边界、FK 级联、改名只改 link、孤儿 tag 不计入
- 改解析正则后必须跑：`python -m unittest discover -s tests -v`
- `scripts/` 运维脚本：`fix_tz_utc_to_local.py`（历史数据时区修复）、`reindex.py`（重建 refs/properties）

### `export.py` — 导出 CLI

- 三种格式：`markdown`（目录）、`json`（单文件）、`zip`（归档）
- front matter 含 name/created/updated/tags/properties
- API 端点 `/api/export/*` 用相同逻辑（_build_front_matter）

### `main.py` — FastAPI 应用

- CORS 全开（`allow_origins=["*"]`），仅供 Tailscale 内网使用
- `startup` 事件调用 `init_db()` 确保表存在
- `GET /` 和 `GET /page/{slug}` 都返回同一个 `index.html`（SPA 路由）

### `search.py` — 搜索查询构建

- `build_search_query(query)` → `(fts_expr, like_patterns)` 元组
- `rerank_by_name(rows, query)` → 名称相关度重排（精确 > 前缀 > 包含 > 内容），api.py 与 mcp_server.py 共用
- jieba 可选依赖：`try/except import`，无 jieba 时降级为原始查询
- api.py (`_search`) 和 mcp_server.py (`search`) 都调用此函数
- 修改搜索逻辑时只改此函数，两处调用者自动生效

## 常见陷阱

### 1. refs UNIQUE 约束冲突

```python
# ❌ 错误：直接插入 set，大小写不同会冲突
for target in sig["links"]:
    await db.execute("INSERT INTO refs ...", (page_id, target))

# ✅ 正确：先 casefold 去重
seen = {}
for t in sig["links"]:
    if t.casefold() not in seen:
        seen[t.casefold()] = t
for target in seen.values():
    await db.execute("INSERT INTO refs ...", (page_id, target))
```

### 2. 忘记清除 `allNames` 缓存

前端 `savePage()` 成功后必须 `allNames = null`，否则新建页面会被标记为 unresolved。

### 3. FTS5 trigram 短查询

`MATCH` 对 <3 字符的 CJK 查询返回空，必须走 LIKE 兜底。这是 `_search()` 函数已实现的行为。

### 4. CodeMirror 5 vs 6

CDN 上 `6.65.7` 实际是 `5.65.7`。v6 是完全不同的 ESM 架构，不要尝试"升级"。

### 5. 日记是页面

日记不是独立表，是 `name = YYYY-MM-DD` 的页面。不要为日记建单独的表或 API。
日记编辑器复用页面编辑器的 CodeMirror 实例，通过 `currentSaveMode = 'journal' | 'page'` 区分保存目标。`showJournal()` 会替换 `#editor-header` 为日期选择器，`newPage()`/`editPage()` 必须用 `originalHeaderHTML` 恢复。日记保存是「PUT 404 → POST 创建」两级（每天首篇日记页面不存在，纯 PUT 必失败）；日期选择器切换走 `journalSwitchDate()`（存草稿 + 重载内容），**不要**改回只赋值 `journalDate`——那会把 A 日未保存内容写进 B 日。

### 6. refs 写入不完整

只插不删会导致「删掉的引用」残留。每次 save 必须 `DELETE FROM refs WHERE source_id=?` 再重插。

### 7. `[[` 补全的坐标不能依赖「点菜单后的 getCursor()」

旧版 `insertRef` 通过 `lastIndexOf('[[')` 找到行内最后一个 `[[`，替换整行文本；
**不要改回 cursor 范围方式**（`replaceRange(from, cursor)`）—— 点击补全菜单时
CodeMirror 失焦，`getCursor()` 可能返回错误坐标，导致吞字符。

这条教训现在落在 **`static/plugins/hint.js`**。它另外踩过两个坑（已修）：

1. **判定用整行搜 `]]` 永远失败** —— 打完第二个 `[` 时文档里已经是 `[[]]`，
   光标停在两个 `]` 之间。必须只取**光标之前**的子串（`getLine().slice(0, ch)`）
   再找 `[[`
2. **`#` 标签的触发正则写成了 `/#[^\s]/`（要求 `#` 后有空白）** —— 等于永远
   不匹配。正确是 `/(^|[^\p{L}\p{N}_#])#([\p{L}\p{N}_-]*)$/u`

### 8. CodeMirror.Pass 必须 return

```javascript
// ❌ 错误：表达式语句，不返回，CodeMirror 认为 key 已处理
'Up': (cm) => {
  if (...) { ...; return; }
  CodeMirror.Pass;  // 吞掉上下键！
},

// ✅ 正确：必须 return
'Up': (cm) => {
  if (...) { ...; return; }
  return CodeMirror.Pass;
},
```

### 9. Frappe Gantt 日期范围

Frappe Gantt 的 `refresh()` 不重算视图日期范围。切换日期筛选必须销毁旧实例
再重建，否则甘特图仍显示全年时长。

这条现在落在 **`static/plugins/gantt.js`**（lazy 插件，`:gantt` / `/gantt` /
`space tg` 才加载）。旧版的 `ganttChart` 全局变量已不存在。

### 10. 主题切换联动 CodeMirror

`setTheme()` 调用 `cm.setOption('theme', ...)` 时，如果 `cm` 尚未初始化（用户还没打开编辑器），会报错。必须判空：`if (cm) { ... }`。

### 11. FastAPI 路由顺序：path 通配会吞掉子路径

`/pages/{name:path}` 会匹配 `/pages/foo/versions`（name="foo/versions"）。所有 `/pages/{name:path}/xxx` 子路由（versions、rename）**必须注册在通配路由之前**。新增子路由时检查 `@router.get` 出现顺序。

### 12. MCP SDK 只继承白名单环境变量

MCP 客户端 spawn 子进程时只传 PATH、HOME 等白名单变量，**自定义 `KB_DB_PATH` 不会被继承**。必须：客户端配置里显式传 `env`，或依赖默认回退路径 `<脚本目录>/data/kb.db`。

### 13. page_versions 按页面名追踪，不用 FK

版本表故意不用外键（FK + CASCADE 会在删页面时连带删版本）。改名后旧版本仍挂在旧名下，UI 查不到但数据还在——这是设计取舍，不是 bug。

### 14. 改名时 refs 主键冲突预处理

页面 A 同时链接 `[[Old]]` 和 `[[New]]` 时，直接 `UPDATE refs SET target_name='New'` 会撞 `(source_id, target_name, kind)` 主键。必须先删旧名 refs（`_rename_page()` 已处理），PUT 和 PATCH 都走同一辅助函数。

### 15. 前端视图缓存必须写后失效

`cachedFetch()` 缓存 60s。任何写操作（保存/删除/导入/恢复/任务勾选/快速添加）后必须调 `invalidateCache()`，否则界面显示旧数据。新增写操作时记得加。

### 16. URL 路由的 suppressPush 模式

`navigate()` 会 pushState，但 popstate 恢复时不能再次 push（否则历史栈并嗂）。`navigateFromUrl()` 设置 `suppressPush=true` 再调 navigate。newPage/editPage 自己推送路由，navigate('new'/'edit') 不重复推。

### 17. 任务勾选写回用 raw 行匹配

`toggleTaskDone` 不能用行号定位（内容可能已变），必须用 `task.raw` 全行匹配。写回前 bypass 缓存 fetch 最新内容。循环任务勾选不加 done: 而是滚动 due:（recalcRecurring 含追赶逻辑）。

### 18. 甘特图幻影条与颜色索引对齐

循环任务渲染未来 2 个周期为额外幻影条，DOM bar 数量 > 过滤后任务数。
**上色的索引必须用「含幻影元数据的那份任务表」，不能用过滤后的任务表**，
否则颜色错位（现在的实现在 `static/plugins/gantt.js` 里）。任务条颜色从
CSS 变量 `--p1..--p4` 读（改优先级色只改变量，列表圆点和甘特条同时生效）。

### 19. IP 白名单只信任可信代理的 X-Forwarded-For

`ip_whitelist` 中间件仅在**直连 peer 属于 `KB_TRUSTED_PROXIES`**（默认 loopback + `172.16.0.0/12`，即 nginx 本机与 Docker 网桥）时才采信 XFF 第一跳，否则一律用 peer 地址。这样即使端口被直接访问，伪造 XFF 也无法绕过白名单。容器端口另绑 `127.0.0.1`（见 docker-compose.yml）做纵深防御。中间件在 CORS 之后注册（最外层），被拦截请求不会到达 API。

### 20. 移动端适配的 CSS/JS 分离

移动端适配使用 `@media (max-width: 768px)` 断点。新增移动端样式时：
- **CSS 放在 media query 块内**：不要写 `!important` 覆盖桌面样式
- **JS 用 `isMobile()` 判断**：触摸事件、sidebar 模式、FAB 显示等都需要
- **新增面板响应式**：所有固定宽度面板（palette、version、settings、link-preview）都需要在 media query 中加移动样式
- **不要修改桌面行为**：桌面端 sidebar 仍是 narrow 模式，不要改成 drawer
- **触摸事件不替代鼠标事件**：触摸事件和鼠标事件是并存的，都要支持

### 21. mermaid 是懒加载 + 幂等重渲染，v9 别升 v10+

- mermaid 9.4.3（UMD，自托管 `static/vendor/mermaid/`）首次遇到 `.mermaid` 块才加载（`ensureMermaidLoaded`）。**不要升级 v10/v11**：v10+ 只发 ESM 构建，内嵌浏览器加载不了 ESM（实测动态 import 超时），除非先把 ESM bundle 自托管到 static/。
- `renderMermaidBlocks(root)` 是幂等的：原文存在 `dataset.src`，重渲染前必须 `textContent = src` 重置 + **`removeAttribute('data-processed')`**（v9 init 跳过已处理节点，漏了这步主题切换后图表会变成纯文本）。
- 主题切换（setTheme）会 `initMermaidTheme()` 重新注入 CSS 变量并全量重渲染；新增主题变量只在 `initMermaidTheme` 里改。
- 编辑预览走 300ms 防抖（updatePreview._mmd），别改成同步渲染——v9 init 是重同步操作。
- 语法错误的块由 v9 就地渲染错误图，不要用 try/catch 替换成静默失败。

### 22. markdown-it 规则注册顺序 + 嵌入引用机制

- `md.inline.ruler.before(名字, ...)` 在**名字对应的规则不存在时直接 throw**，会杀死整个 `<script>`（症状：首载白屏但函数手动调用正常——函数声明提升仍在）。新增规则注册时必须放在被引用规则**注册语句之后**（`kbembed` 的注册在 wikilink 之后，靠 `before('wikilink')` 插到它前面——先定义 `kbEmbedRule` 函数再注册，就是这个原因）。
- 嵌入引用 `![[页面]]`：inline 规则只输出 `.kb-embed` 占位 div，内容由 `fillEmbeds(root, depth)` 异步拉取填充（`cachedFetch`），depth ≥ 2 显示"层级上限"防循环；缺失页占位 `.kb-embed-create` 走全局 `data-create` 委托（newPage + 预填名字）。
- 首页看板：`showHome` 先试 `getDashboardPage()`（localStorage `kb-dashboard-page`，空 = 禁用），存在则渲染 + `fillEmbeds` + `renderMermaidBlocks`。看板就是普通页面，没有专用 API。

### 23. 日记保存必须 PUT 失败后 POST

日记是“以日期为名的页面”，可能尚不存在。`PUT /api/pages/{name}` 对不存在的页面返回 404，所以 `saveJournal()` 必须先 PUT、`resp.status === 404` 时回退 POST `/api/pages`。页面编辑器（`savePage()`）靠 `currentName` 区分 POST/PUT，日记没有这个名字，不能直接复用那条路径。

### 24. pushRoute 的参数必须是数组

`routeToUrl()` 用 `args[0]` 取参，所以 `pushRoute()` 内部要把单值包装成数组：

```js
const arr = Array.isArray(args) ? args : (args == null ? [] : [args]);
```

否则 `navigate('page', 'Ideas')` 会把字符串当字符数组，URL 被截成 `/page/I`，刷新/分享全 404。`navigate`、`editPage` 都传单值。

### 25. Ctrl/Cmd-S 要绑在 document 而非 CodeMirror

CodeMirror 的 `extraKeys` 只在编辑器有焦点时触发。用户常在页面名输入框里按 Ctrl-S，此时会静默无反应。统一绑在 `document` 的 keydown 上，并加 `editor.style.display === 'block'` 守卫，不要再在 `extraKeys` 里重复绑（会双写）。

### 26. 前端依赖必须自托管（vendor），不能依赖 CDN

所有库在 `static/vendor/`（CodeMirror / markdown-it / Frappe Gantt / Mermaid），由应用自己提供。**不要改回 CDN**：

- CDN 不可达时（离线/内网/墙）`<script>` 加载失败，`window.markdownit is not a function` 会在 `let md = window.markdownit({...})` 处**中断整个内联脚本**，页面白屏且无任何提示
- 依赖是**浏览器**加载的，服务器能访问 CDN 不代表客户端能

前缀处理：`templates/index.html` 头部的 bootstrap 用 `document.write` 注入带前缀的资源 URL，并把结果写入 `window.__KB_BASE__`；`detectBase()` 优先读它。后端 `main.py` 的 `strip_static_prefix` 中间件把 `/<prefix>/static/...` 和 `/<prefix>/api/...` 重写为 `/static/...`、`/api/...`。检测必须在**未解码**的 `raw_path` 上做——`scope["path"]` 已解码，页面名里的 `%2F` 会变回 `/`，名为 `api/x`、`static/y` 的页面会被误重写（在 path 上检测 `/static/` 的旧版就有这个潜在 bug）。`raw_path` 保留 `%2F`，字面 `/static/`、`/api/` 只可能是部署前缀。两种部署都不用改 nginx。

### 27. 异步视图加载必须防竞态

视图切换都是 `async + await fetch`。若不加守卫，慢请求会覆盖后点的页面（已实测复现：先点 A 后点 B，A 的响应后到就把 B 盖掉）。

机制：`hideAll()` 递增 `viewToken` 并**返回**它；各加载器捕获后，在每个 `await` 之后校验：

```js
async function loadPage(name) {
  const token = hideAll();          // 递增并返回新令牌
  page = await cachedFetch(...);
  if (token !== viewToken) return;  // 已有更新的视图，丢弃本次结果
  ...渲染...
}
```

已覆盖：`showHome` / `showAllPages` / `loadPage` / `loadAndEdit` /
`showJournal` / `showTagPages` / `doSearch` / `showGraph`。
`renderTodo` 因 tab 切换也会重叠，用独立的 `todoToken`。

新增异步视图时照抄这个模式，否则会重新引入这个 bug。

### 28. 不要用 monkey-patch 包装函数（会吞返回值）

移动端适配曾这样给 `hideAll` 挂 FAB 刷新（旧单文件模板时代，
`updateFABVisibility` 已随重构消失，但结论不变）：

```js
// ❌ 反面教材
const _origHideAll = hideAll;
window.hideAll = function() { _origHideAll(); updateFABVisibility(); };
```

`_origHideAll()` 的返回值被丢掉，于是 `hideAll()` 永远返回 `undefined`，
而 `const token = hideAll()` 就全是 `undefined` —— 上一条的防线因此全部失效，
且**不报任何错**（表现为页面永远不渲染）。

**正确做法**：直接在函数体内显式调用副作用（函数声明会提升，定义在后面
也能调），不要包装。新增类似"副作用"时同理，写进目标函数而不是套壳。

新架构里同类风险是**插件的 `api.on(...)` 钩子**：如果钩子内部抛异常，
别让它污染主流程 —— 插件应该自己 try/catch 并 `api.ui.toast` 报错。

### 29. 不要静默吞异常

`except Exception: pass` 曾用在 FTS 查询上（查询写错时无从发现）。
正确做法：捕窄异常类型 + 记日志 + 明确降级：

```python
except sqlite3.OperationalError as e:
    log.warning("FTS match failed for %r: %s — falling back to LIKE", fts_expr, e)
```

注意：MCP 走 stdio，**stdout 是协议通道**，日志一律用 `logging`（默认 stderr），
绝不能用 `print`。

### 30. 容器 uid 必须与 data/ 属主一致

Dockerfile 用 `USER ${KB_UID}:${KB_GID}`（默认 1000）降权。uid 不匹配时写入会失败，
所以 `main.py` 启动时用 `_assert_data_dir_writable()` 自检并**报错退出**，
提示正确命令：

```bash
KB_UID=$(id -u) KB_GID=$(id -g) docker compose up -d --build
```

不要用 `useradd` 创建命名用户再 `USER name` —— 直接用数字 uid:gid 更简单，
且不依赖基础镜像里是否有 `useradd`。

### 31. sw.js / manifest 必须放在应用根路径

Service Worker 的**作用域由其自身 URL 推导**，manifest 的 `start_url` /
`scope` / 图标路径也都是**相对 manifest URL**解析。若放在 `/static/` 下：
SW 作用域会变成 `/static/`（控制不到应用），manifest 的 `start_url` 也会指错。

所以 `main.py` 的 SPA catch-all 里特判这两个文件名，在**任意前缀**下从应用根
提供（`/sw.js`、`/kb/sw.js`）。`_is_app_root_file()` 会排除
`<已知路由>/sw.js`（如 `/page/sw.js`），避免真的有页面叫这个名字时被劫持。

manifest 里的路径全部用相对形式（`start_url: "."`、图标 `static/icons/...`），
这样 `/` 和 `/kb/` 共用同一份文件，不需要服务端注入前缀。

改了外壳内容记得递增 `static/sw.js` 的 `VERSION`。

### 32. 容器必须显式设时区，否则时间戳差 8 小时

数据库存的是**无时区的本地时刻**（`datetime('now','localtime')`），前端按浏览器
本地渲染。容器**没有 `TZ` env 时 glibc 回落 UTC** → SQLite 写入的是 UTC 时刻
→ 浏览器按本地渲染 → 全站时间戳差 8 小时。

修复是**两处都要**：
1. compose 加 `TZ=Asia/Shanghai`
2. 各写库入口 `import timeutil`（见 #33）

光设 `TZ` 不够——进程内的 SQLite 连接仍可能不跟随；光 import 不够——容器
启动时 glibc 已经是 UTC。

实测：缺 `TZ` 时 SQLite 写 `06:53`，`import timeutil` 后写 `14:53`（= 真实 CST）。

### 33. 写库的入口都要 import timeutil

```python
import timeutil   # noqa: F401 — import 即固定时区
```

`timeutil.py` 在 import 时设 `TZ` env 并调 `time.tzset()`，让 Python 与 SQLite
的 `localtime` 一致（SQLite 的 `localtime` 跟 C 库走）。默认 `Asia/Shanghai`，
`KB_TZ` 可覆盖。

已覆盖的入口：`database.py` / `export.py` / `import_logseq.py` / `mcp_server.py`。
**新增写库脚本时别忘了**——历史数据可用 `scripts/fix_tz_utc_to_local.py` 修。

### 34. SQLite 默认不启用外键

`PRAGMA foreign_keys` **默认 OFF**，此时 schema 里的
`REFERENCES ... ON DELETE CASCADE` 被忽略 → 删页后 `refs` 残留 → 孤儿行
仍出现在标签列表（「无人使用的标签没有自动删除」）。

- `database.py:get_db()` 已设 `PRAGMA foreign_keys=ON`
- `mcp_server.py:_db()` 也必须设（它用原生 `sqlite3` 直连，不走 `get_db`）
- 新增裸 sqlite3 连接时记得带上

### 35. 标签规则前后端必须一致（Python \\w 匹配 CJK，JS \\w 不匹配）

`extract_tags()` 的 lookbehind 必须是 **ASCII-only**：

```python
TAG_RE = re.compile(r"(?<![0-9A-Za-z_#])#(?!\+)([\w-]+)")   # 对
```

若写成 `(?<![\w#])`，Python 的 `\w` 会匹配 CJK → `第12周#Monday` 被后端拒，
而前端（JS `\w` 是 ASCII-only）仍然补全 → 前后端规则漂移。

前端对应：`TAG_TRIGGER_RE = /(^|[^#0-9A-Za-z_])#([\p{L}\p{N}_-]*)$/u`
（正文用 `\p{L}\p{N}` 以支持 CJK 标签名如 `#采购`）

另外 URL 里的 `#fragment` 不是标签——`extract_tags()` 先用 `URL_RE` 剥离 URL。

改任何一侧都要同步另一侧，并跑 `python -m unittest discover -s tests`。

### 36. 改名只重写 kind='link'，不能碰 tag

```sql
UPDATE refs SET target_name = ? WHERE target_name = ? AND kind = 'link'
```

标签来自**页面内容**（`#画画`），不是页面名。之前没加 `kind` 限定，改名时
把标签也一起改写了 → 页面「画画」改名后，内容里的 `#画画` 变成幻影标签
「绘画-练习日志」。

### 37. MCP 传输选型：stdio vs HTTP

- **stdio**（`python mcp_server.py`）：每个客户端拉起一份进程。适合本地
  Claude Desktop、跨设备 over SSH。
- **HTTP**（`python mcp_http.py`）：一份常驻服务多个客户端。**生产用这个**——
  stdio 下本机一度同时有 4 份，各 ~80MB PSS。

HTTP 端点**不鉴权**，所以必须绑 `127.0.0.1`（compose 里 `127.0.0.1:8092:8081`），
对外只走 SSH / 受控代理。接入方式见 `MCP_REMOTE.md`。

三个端点共存（[[2026-11-20]] 起）：

| 端点 | 端口 | 工具 | 用途 |
|---|---|---|---|
| `kb` (uvicorn) | `127.0.0.1:8080` | — | 网页 UI + REST |
| `kb-mcp` (`mcp_http.py`) | `127.0.0.1:8092` | 17 读写 | 主人用（AstrBot admin） |
| `kb-mcp-public` (`mcp_public.py`) | `127.0.0.1:8100` | 8 只读 | 给别人用（AstrBot member），只返回 `#public` 页 |

### 38. `frowid` 不是列名（FTS5 的 rowid 要写成 `f.rowid`）

```sql
-- ✗ 报 no such column: frowid
JOIN pages p ON p.id = frowid
-- ✓
JOIN pages p ON p.id = f.rowid
```

FTS5 虚拟表的隐式 `rowid` 必须带表别名限定。写错了会抛 `sqlite3.OperationalError`，
而 `_search()` / MCP `search()` 都有 `except OperationalError → LIKE 兜底`，
**错误被静默吞掉**，表现为「搜索能出结果但一直走慢路径、不走索引」。[[2026-11-20]] 实测得知。

排查这一类"静默降级"的正确手法：单独建一个临时库跑原 SQL，看它到底抛不抛。

### 39. FastMCP HTTP 必须 `stateless_http=True`

```python
mcp.run(transport="http", host=..., port=..., path=..., stateless_http=True)
```

默认**有状态**：服务端给每个客户端发 `mcp-session-id`，之后每个请求都要带它。
服务端一重启，客户端手里的旧 id 就换来 `404 Session not found`。
AstrBot 的 MCP 客户端只在 `anyio.ClosedResourceError` 时重连，404 被包成
`McpError("Session terminated")` **不触发重连** → 工具永久坏掉，
必须手动重启 AstrBot 才能恢复。

### 40. 「与 nvim 不一致」不等于「该修」——先问这一条能不能修

差分矩阵（318 例对真 nvim）的价值不只是找出偏差，更是**证明哪些偏差不能修**。
`V` 的光标列就是后者：视觉行模式的选区为了「整行高亮 + operator 覆盖整行」
必须扩到 `lineLength`，而 CodeMirror 把主光标放在 range head 上，于是
`V @0:5` 显示 `0:12`（nvim 是 `0:5`）。三种改法全实测失败：

| 改法 | 后果 |
|---|---|
| `cm.setCursor` 归位 | 清掉选区 → 视觉模式退出，`VrX`/`VjJ`/`VjgJ` 变空操作（坏 6 例） |
| 收窄 range head 到行内 | operator 只覆盖到倒数第二行（`VjrX` 得 `XXX\|def`） |
| 反向提交同一区间 | 选区范围本身变了，`Vjh` 坏 |

「选区必须覆盖整行」和「光标必须停在原字符」在 CodeMirror 5 里**都锚在
range 两端**，无法同时成立。好在 `vim.sel` 是对的（operator 全走它），
所以只有**显示列**偏一格，不产生数据错误。

**记账时要写清三件事：修不了、为什么修不了、影响面多大。** 只写「已知偏差」
的条目，下一个人会照着去修，然后把 6 个 operator 用例打坏。

### 41. kb-issue / kb-done 里的**实测结论也可能是反的**

`=j` 那条记录说「nvim 什么都不做，我们会 reindent」。用 nvim 0.12.2 实测
（禁用 `cindent`/`autoindent`/`indentexpr` 排除干扰）：

```text
无 filetype：=j @0:0 → 缩进归零；gg=G → 整份文件顶格
markdown：  gg=G → 列表嵌套全被拍平
```

**nvim 会动，我们才是 no-op。** 而且这一条**不该对齐**：KB 正文是大量嵌套
列表和 tab 大纲，对齐上去等于让用户按一下 `gg=G` 就把整份笔记缩进清掉 ——
那是数据损坏，不是「更贴近 nvim 原生」。CodeMirror 的 markdown 模式本就没有
`indent()` 定义，`=` 没有可计算的缩进规则。

所以：**文档里的「实测」也要复验**，尤其是你自己上一轮写的。写错的实测比
没写更糟 —— 它会把下一个人引到反方向。复验之后要么改记录，要么加一条
测试锁住「故意不修」的现状（`test_indent_auto_is_noop_on_markdown` 就是后者）。

### 42. 「极罕见」的结论，先扩大样本再信 —— 20 例说「2 格」、49 格说「24 格」

`d}` 的剩余问题被记成「2 例极边界、触发条件极窄、暂时不修」，依据是
**20 个样本**。换成「每行每个合法列」的 49 格全表之后：

```text
4 份语料 × 每行每个合法列 = 49 格
改动前不一致 24 格（kb-issue 只记了其中 2 格）→ 改动后 0 格
```

原样本根本没覆盖「末段内部各列」这种**最常见**的位置，于是把一个常规
路径的缺失记成了极边界。

**采样规则**：凡是 motion / operator 的形状判定，样本至少覆盖
「每行的每个合法列」×「每种段落结构（末段前有空行 / 无空行 / 单行 /
带缩进）」。按「我觉得这里特殊」挑样本，会系统性漏掉常规路径。

顺带记一笔：这一轮 kb-issue 里还有三条是**记录反了**（`=` 归零方向、
`V` 光标、`g;` 末行 `J`），全都是「上一轮写下的实测结论」。
`getchangelist()` 这类**现成查询口**能直接证伪记忆，优先用它，别从行为反推。

### 43. 比光标坐标会被「报告口径」骗，比产品行为不会

对齐 `c}` 时第一版比对 `getcurpos()` 的列，22 格里 **12 格**报「差 1 列」。
改用「`c}` 之后**敲一个 `Z`，看正文**」判定插入点，12 格直接缩到 **1 格**：

```text
nvim 的 getcurpos().col 是「光标压住的那个字符的列」
CodeMirror 的 getCursor().ch 是「字符之间的间隙序号」
```

插入模式停在同一位置时，两者天然差 1。这 11 格是**口径差异，不是 bug** ——
但只看坐标会得出「12 格全坏」的错误结论，然后去改 11 个不需要改的地方。

**规则**：断言必须落在产品行为上（改写后的正文 / 回读 API / DB 行），
不要落在两套坐标系之间的中间量。坐标类的中间量适合定位，不适合判等。

### 44. 改判据前先确认「判据字段真的有值」

`c}` 那个补丁**静默无效**了两轮：条件写了、代码跑到、结果没变。原因是我在
`change` 里读 `vim.lastEditInputState.motion` —— 那字段在这条路径上**早已被
清掉**，读到 `undefined`，于是 `if` 永远不进。

而且这个失效**没有任何报错**，也不改变正文，只是「什么都没发生」。查了三轮
才定位。判据是：**打一行日志把判据字段的值打印出来**，确认是 `true/false`
还是 `undefined`。

同理，`motionArgs.motionName` 只在 `processMotion` 之后存在（`evalInput`
期间 `inputState.motion` 已清空）—— 需要跨函数用的标记，必须由
`evalInput` 显式复制到 `operatorArgs` 上，别指望下游能读到。

### 45. 一个「段落」标记不够 —— motion 与 textobject 必须分开

修 `cip`/`yip` 时第一版把两者合成一个 `kbParagraphMotion`，`yank` 里就用它判
落点。结果 `y}` **被一并改成移动光标**，差分矩阵立刻报 1 例回归：

```text
'y}' @1:2   期望光标 1:2（原地不动）
            实际 1:0（被当成 yip 移到段首）
```

`y}`（段落**运动**）与 `yip`/`yap`（段落**文本对象**）在 nvim 里语义不同：
前者原地不动、后者回段首。拆成两个独立标记之后两套用例同时转绿：

| 标记 | 覆盖 | 用途 |
|---|---|---|
| `kbParagraphMotion` | `moveByParagraph` \| 段落文本对象 | 段末收尾 |
| `kbParagraphTextObject` | **仅**段落文本对象 | `yip` 的落点 |

**这是同一条规则的第 N 次复现：同一按键在不同上下文里语义不同。**
前几次是「`d0`/`d^` 与 `d}` 形状一样但不是段落运动」（打坏 5 例）、
「`cc`/`cw` 与 `c}` 形状一样但光标落点不同」。判据永远要用**语义名**
（motion 名 / selectedCharacter），不要用「长得像不像」。

**加标记的检查清单**：新写一个跨函数标记时，先问「哪些调用者会读到它」，
再逐个确认「其中有没有一个不该被这个标记影响」。`yank` 会读到，而
`yank` 的调用者里既有 `y}` 也有 `yip` —— 这就是必须拆的信号。

即"改 KB 侧任何东西都要连带重启机器人"，耦合很蠢。

改 stateless 后：`initialize` 不返回 session-id，带垃圾 id 或不带 id 都返回 200。
回归测试：只重启 `kb-mcp-public`、不重启 AstrBot，公开工具 7 次 0 失败。

### 40. 对外开放的只读端点：SQL 白名单，不是 prompt 约束

`mcp_public.py` 的隔离必须落在 SQL 层，让模型**物理上查不到**私有页：

```sql
AND p.id IN (SELECT source_id FROM refs WHERE kind='tag' AND lower(target_name)=?)
```

不能只写一句「请不要读取私有页面」的 system prompt —— 换个模型就失效。

另外 **`links` / `backlinks` / `tags` 三个元数据字段都要过同样的子查询**。
只过滤 `content` 是不够的：曾实测 `树莓-小组进阶` 的 `links` 字段把 4 个
私有页名全列出来了。页面作者授权的是内容，不是"它链向了谁"。

话术也要统一：私有页与不存在页都返回 `Page 'x' not found`，
否则这一端点就成了存在性探测接口。

### 41. 编辑器的「单例」思维：加第二个窗口必然漏三处

分屏（2026-11-29）把编辑器从「一个全局 `cm`」改成 `panes[]` + 当前窗口镜像
（`cm` / `state.current` / `p.dirty` 都指 `panes[act]`）。改之前
`cm.xxx` 出现 100 多次、状态读写近 20 处，集中在一个文件里的单例写法
看着省事，加第二个实例时暴露四类漏洞，每类都实测过：

| 漏在哪 | 症状 | 正确做法 |
|---|---|---|
| 初始化监听写在 `initCM` 里 | 第二栏没有字数统计、vim 模式显示、草稿、输入法透传 | 抽成 `wirePane(p)`，任何新建实例都走它 |
| 脏标记是一个全局布尔 | 在一栏改字，另一栏也算脏，`:q` 白拦 | 用 CodeMirror 自己的 `isClean()` / `markClean()`（= vim 的修改代数），`undo` 回到保存点就干净了 |
| `setOption` 只作用于 `cm` | `space u n` 切行号，只有一半跟着变，看着像两个软件 | 遍历 `panes` 一起设 |
| `:` 有两条入口 | 编辑器里 `:vsplit` 能用、点到正文就报未知命令 | `defineEx`（vim 对话框）与 `runCommand`（应用 `#cmdline`）**两边都要注册** |

### 42. `setValue(x.getValue())` 在 linkedDoc 上等于「自己抄自己」

同文件分屏用 `getDoc().linkedDoc({sharedHist:true})` + `swapDoc()`。
换完文档顺手 `setValue(d.getValue())` 看似无害，实际是「把同一份内容清空
再抄回去」：发一次 change、把刚开的窗口标脏，紧接着 `:close` 就被拦。

同理，`cleanGeneration` 挂在**各自的 Doc 实例**上（`linkedDoc` 造的是新 Doc），
所以「同一文档」的正确判据是 `a.getDoc().history === b.getDoc().history`，
不是 `a.getDoc() === b.getDoc()`。判错方向就会「一栏 undo 回去了、另一栏仍算脏」。

### 43. 浏览器吞不掉 Ctrl-w，但 CodeMirror 会

`<C-w>` 在浏览器里是「关闭标签页」，但**只在这页没拦 keydown 时**才生效。
CodeMirror 的 vim 在 normal 模式把 `<C-w>` 注册成 **idle**（源码注释
`ignore C-w in normal mode`），它会 `preventDefault`，于是标签页不会关，
`<C-w>w` 之类的后续键却永远走不到（被那条 idle 吃掉）。

要用 `<C-w>` 前缀必须先 `CodeMirror.Vim.unmap('<C-w>', 'normal')`，
再 `mapCommand('<C-w>w', 'action', ...)`。实测（探针 `probe_cw2` /
`probe_cwmap`）：normal 模式下 keydown 的 `defaultPrevented` 是 `true`，
标签页存活，映射生效。

焦点不在编辑器（阅读态）时不要映射 —— 那里 `Ctrl-w` 就是关标签页。

### 44. `draftSave` 的参数名被内部 `const` 遮住 = 草稿一次都没存

```js
function draftSave(who) {
  setTimeout(() => { const who = who || state.current; ... });  // TDZ ReferenceError
}
```
`const who = who || ...` 里右边的 `who` 指向**正在声明**的那个 `const`
（TDZ），抛 `ReferenceError`，又被外层 `try/catch` 静默吞掉。
结果是草稿功能完全失效，但没有任何报错、也没有任何可见症状 —— 直到
分屏把 `draftSave` 的调用频率翻倍才被探针抓到。

两处教训：① 参数名不要和内部声明同名；② `try/catch` 必须至少
`console.warn`，否则「静默」的范围比你以为的大得多。

分屏还要求草稿定时器**按页面名分开**：一个全局 `draftTimer` 会让后改的
那一栏取消掉先改那一栏的防抖，先改的内容就永远不落盘。

### 45. 分屏的「脏」是文档级的，不是窗口级的

同一份文档的两个窗口共享 `history.generation`，但 `cleanGeneration`
各自独立。于是「在一栏撤销回到保存点」只让那一栏变干净，另一栏仍算脏。
正确做法是在 `change` 里判「变干净了」就广播 `markCleanAll()` ——
语义上对齐 vim 的修改代数（同一 buffer 的所有窗口一起变干净）。

反过来，**两个不同页面**分屏时，`:w` 存了左边绝不能把右边标干净 ——
那样 `:q` 放行，右栏的改动静默消失（与甘特拖拽同一类错误：
「用户以为存上了」）。

### 46. `:wa` 在分屏里才第一次有区别

单栏时 `:wa == :w`，所以历史上一直按 `:w` 实现。分屏两个不同页面时，
`:wa` 的语义才真正生效（写所有窗口）。实现要点：按**文档**去重 ——
同文件的两个窗口只存一次，否则会写两遍一样的正文、多一条版本快照。

### 47. vendor 的回调参数类型不要凭印象

frappe-gantt 的 `on_date_change(task, newStart, newEnd)` 里后两个是
**Date 对象**，不是 `'YYYY-MM-DD'` 字符串。第一版按字符串写了个
`DATE_RE.test()` 守卫，于是每一次拖拽都被判成「日期没变」——
界面上只闪一句「日期没变，不用保存」，磁盘上一条都没写。
看着像没接线，其实是接线了但参数类型判错。

推论两条：
- 拿不准 vendor 的参数，先写探针把实参 `typeof` 打出来，别照名字猜。
- 日期转 `'YYYY-MM-DD'` **不能用 `toISOString()`**：那是 UTC，东八区
  早上 8 点前会退回前一天，拖一格日期少一天。取本地分量手拼。

顺带同族的坑：`getValue()===''` 这种「空窗期」判断只有在
**内容到手才建实例**的方案里才彻底消失。先建空窗口再异步 `setValue`，
中间那段时间用户能打字，`setValue` 一到位就把用户打的字抹掉，
或者把用户打的几个字当成正文写进磁盘。

### 48. 同一个键在不同上下文里可以是不同语义 —— 但「当前窗口」必须只有一处真相

`dd`、`:w`、`zc` 这些命令都作用在「当前窗口」。原来只有 `mousedown`
会切当前窗口，于是脚本、插件、浏览器切标签页调 `cm.focus()` 之后，
代码以为在 1 号窗口、实际焦点已经在 0 号 —— 实测 `z c` 折到了另一栏、
`dd` 删到了另一栏。

修法是让「焦点」成为唯一真相：两个窗口的 input field 都监听
`focus`（不是冒泡的 `focusin`，直接挂 input field 更准），
进去就 `setActivePane`。任何新命令都不该再自己判断「我在几号窗口」。

### 49. 「跟 vim 不一样」要靠 nvim 的实测值定案，不能靠感觉

编辑器里那 12 条语义偏差没有一条是「逻辑显然错」。它们都是「和 nvim 不一样」，
而光看代码分不出谁对：`dk` 在首行删掉了当前行、末行 `2dd` 删掉了上一行、
`gg` 丢了原来的列、`dfx` 退化成删一个字符——每一条单看都像合理实现。

唯一的判据是**差分实测**：同一组 `(初始文本, 起始行列, 按键序列)` 分别喂给
真 nvim 和网页编辑器，比**全文 + 光标**。踩过的坑：

- nvim 侧必须用 `feedkeys(keys, 'xt')`，`normal!` 会忽略多键序列和映射
- `line(".")` / `col(".")` 是 1-based，减 1 才对得上 CodeMirror
- nvim `:write` 会补一个尾部 `\n`，比较前要剥掉
- 起点列要夹到行内：nvim 的 `cursor()` 会夹，CodeMirror 的 `setCursor` 不会
- 比缩进只能比**级数**（nvim 侧设 `expandtab shiftwidth=2 tabstop=2`）

矩阵现在 **288 例**（`tests/test_frontend.py` 的 `TestVimDiffAgainstNvim` 内嵌同一张表，
有 nvim 才跑）。**改 `vim.js` 之后先跑差分矩阵，再跑 e2e。**

### 50. 「删一行」删的是**离开这一行的那个换行**，不是「进入下一行的那个」

行级删除的区间直觉上写成 `(line,0) → (line+1,0)`，看着天经地义，实际会把两行粘死：

```text
'a\nb\nc'  删 (1,0)-(2,0)  → 删掉 'b\n'  →  'ac'      ← 两行粘死（数据损坏）
'a\nb\nc'  删 (0,1)-(1,1)  → 删掉 '\nb'   →  'a\nc'    ← nvim 要这个
```

vim 的真实区间是「**上一行行尾**那个换行 +「这一整行的文字」，
这一行末尾的换行**留着**（它变成新的行分隔符）。所以：

```text
anchor = (startLine-1, len(startLine-1))        // 首行例外：(0,0)
head   = (endLine, len(endLine))                // 删到文末例外：(lastLine, len)
```

两条必须一起改，缺一条结果还是 `ac`：

1. `makeCmSelection` 的 line 分支里 `head.ch = lineLength(head.line)` 会把
   「下一行第 0 列」退化成「本行行尾」，少删一个换行 —— 但 operator-pending
   **不能**去掉它，因为 `dd` 正好需要那个 `ch === 0`；去掉它视觉行模式又坏了。
   正确判据是 `head.ch !== 0 || cm.state.vim.visualMode`。
2. 光修第一条区间还是 `(line,0)→(line+1,0)`，仍得 `ac` —— 必须做上面那个规范化。

视觉行模式落点比普通模式**高一行**，`2dd` 落 `startLine` 而不是 `endLine`。

### 51. vim 的行为有现成查询口时，别从行为反推

`g;`/`g,` 的 changelist 语义不是「试出来的」，是 `nvim --headless` 里
直接调 `getchangelist()`（返回 `[条目, 下标]`）查出来的。
反推法要试几十组才收得住，查询口一次就给全了。

坑在于这个函数的返回值形状：条目是 **dict**（`lnum`/`col`/`coladd`）不是 list。
按 list 索引写会直接报错，脚本静默退出、输出空白 ——
看起来像「nvim 什么都没返回」，白白误判一轮。

同理：`g;`/`g,` 的条目合并规则试了三种判据才对。真正分开的是
**行级 vs 字符级**（`dd` 永远新增、`x` 同行合并），
不是「行号相同」也不是「位置完全相同」。判据说服自己之前，先想想
「用户看到的是什么」—— 「在一行里改了几下」vs 「删掉一行」本来就是两类事。

**这类 bug 的可怕之处是它不留痕迹**：磁盘上就是两段内容合成一段，
`git diff` 看不出是哪一步干的，只有拿 nvim 并排比对才看得见。
所以「行级删除」一族必须有固定回归例（`dd`/`2dd` 中间行、空行、首行、
末行、单行文件、`dG`、`Vd`、`Vjd`、`VjrX`），全部写进差分表。

两个**测试侧坑也会伪装成产品 bug**：Playwright 的 `press()` 只认按键名，
`\x12` 之类别名要翻成 `Control+r`；用例之间不清「待决输入状态」，
上一条停在 `d` / `f` / `r` 前缀会把下一条的按键吃掉（要先发两次 `Escape`）。

## 待办与归档在哪

**本仓库不再有 `todo.md`。** 它曾经是「待办 + 更新日志」的真本，2026-11-28 已归档到
`docs/archive/todo-2026-11-28.md`（只读快照，保留当时的措辞与数字，不再维护）。

现在真本在 KB 的两个页面上，**改待办就改页面，别改快照**：

| 页面 | 放什么 | 特征 |
|---|---|---|
| `kb-issue` | **只放还没做的事** | 每页一眼看完；两条真缺口带「现象 / 实测证据 / 修法 / 验收」四段 |
| `kb-done` | 已完成的一切 | 批次 checkpoint、P0–P7 逐条、原话与结论、工程习惯、完整更新日志（只追加不回改） |

为什么拆成两页：以前一页 69KB / 627 行，想找「还剩什么」得先滚过 500 行已完成的历史。
拆开后 `kb-issue` 是 5.7KB / 100 行，`kb-done` 是归档全量 67KB。

**写这两页的规矩**（踩过事故，别重犯）：

- 改 `kb-done` 前先读回页面，和准备写的内容做**逐字节比对**。曾经用本地 `todo.md`
  直接覆盖 `kb-issue`，把用户手写的 `## new_issue` 段整段抹掉了（从 `page_versions`
  才捞回来）。
- 「归档」不等于「删除」：归档的内容进代码围栏（` ```text `），否则 `#todo`、
  `[[fajita服务器]]` 会一直被登记成真标签/真链接，归档历史反而污染索引。
- 拆分/搬运大块内容时，先按 `##` 标题切块、核对字节数、逐块校验「都落到某个页面上了」
  再写盘。纯按行做 diff 会误判——重写过的段落措辞全变，但内容没丢。
- 不写死条数（「18 条」这种）。数字必然漂移，改一次要连带改三处，不如写结构性描述。

## 修改流程

1. **读相关文件**：改哪层读哪层，不要凭记忆改
2. **保持设计原则**：单一命名空间、大小写不敏感、delete-then-insert
3. **验证**：改完后跑 ad-hoc 验证脚本（见下方）
4. **更新 README**：如果改了 API 或交互行为，同步更新 README.md
5. **git commit**：`git add -A && git commit -m "type: description"`

## 验证脚本模板

```python
# /tmp/hermes-verify-*.py — 临时验证脚本，用完即删
import sys
sys.path.insert(0, "/home/user/pi-working/kb-ui")   # 分支 worktree（生产挂的就是它）
from parse import parse

# 1. 解析测试
content = "[[Foo]] [[foo]] #tag"
sig = parse(content)
assert len(sig["links"]) == 2  # Python set 不去重大小写

# 2. 去重逻辑
seen = {}
for t in sig["links"]:
    if t.casefold() not in seen:
        seen[t.casefold()] = t
assert len(seen) == 1  # 归并后只有 1 个

# 3. 数据库约束（如需）
# import sqlite3, tempfile
# ... 建表 → 插入 → 验证 UNIQUE 约束
```

## Git 规范

- 提交信息格式：`type: description`
  - `feat:` 新功能
  - `fix:` 修复
  - `refactor:` 重构
  - `docs:` 文档
  - `chore:` 杂项
- 不要提交 `data/kb.db`（已在 `.gitignore`）
- 不要提交 `__pycache__/`、`venv/`

## 部署注意事项

- **推荐 Docker Compose**：`docker compose up -d --build` 更新，数据库挂载到宿主机 `./data`
- 或直接 `uvicorn main:app --host 0.0.0.0 --port 8080`
- 通过 Tailscale 内网访问，CORS `*` 仅供内网使用（不要暴露公网）
- 数据库备份：`sqlite3 data/kb.db "PRAGMA wal_checkpoint" && cp data/kb.db backup/`
- 环境变量 `KB_DB_PATH` 指定数据库路径。`database.py` 里的默认值是
  `/home/user/services/kb/data/kb.db`，但**那个目录不存在** —— 真实路径是
  生产 `~/services/kb-docker/data/kb.db`，容器内是 `/app/data/kb.db`。
  所有容器都用 `KB_DB_PATH=/app/data/kb.db` 覆盖，别照默认值找文件

## 不要做的事

- ❌ 不要引入 slug/title 分离
- ❌ 不要手动维护 pages_fts（触发器会处理）
- ❌ 不要在 refs 写入时跳过 delete
- ❌ 不要尝试"升级" CodeMirror 6
- ❌ 不要为日记建独立表
- ❌ 不要提交数据库文件到 git
- ❌ 不要在 API 层做大小写敏感比较
- ❌ 不要在 extraKeys 里写 `CodeMirror.Pass;` 而不 return（会吞上下键）
- ❌ 不要在 `@media` 外写移动端专属样式（触屏入口/动作坞等）
- ❌ 不要忘记新增面板的移动响应式（用 `KBPanel.mount` 就自带，自己写 div 就不会）
- ❌ 不要让「bottom 锚定、向上生长」的浮层没有 `max-height` —— 装不下就长到
  屏幕外，选项等于不存在（`#fxdock` / `#whichkey` / `#numgrid` 都栽过）；
  限高必须用 `dvh` 覆盖 `vh`，否则软键盘弹起时照样顶出去
- ❌ 不要把触屏浮层的关闭只做在「按 Esc」上（手机没有 Esc），必须有遮罩点击/×
- ❌ 不要在顶层 `<span>` 里用 `innerHTML` 拼未转义的页面名（`escapeHtml` 是必须的）
- ❌ 不要改 `static/sw.js` 的静态资源策略而不 bump `VERSION`（客户端会一直跑旧壳）
- ❌ 不要直接修改 `_search()` 的 SQL（搜索逻辑在 `search.py` 的 `build_search_query()` 中，改了要同时改 API 和 MCP 两处调用者）
- ❌ 不要在 `search.py` 里假设 jieba 一定存在（必须 try/except import，无 jieba 时降级）
