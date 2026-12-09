# Knowledge Base (KB)

一个自托管的双链笔记系统，SQLite 后端 + FastAPI REST API + 原生 JS 单页 Web UI。
设计目标：**人能用，AI 也能用**——多设备通过 Tailscale 访问，FastAPI 让 AI agent 直接读写知识库。

功能亮点：双链 `[[wikilinks]]`、嵌入引用 `![[页面]]`、首页看板、标签、全文搜索、实时预览编辑器、引用补全、知识图谱、任务管理（甘特图/列表）、mermaid 图表、知识库体检（孤立页/断链）、键盘流、草稿自动保存、每日自动备份、深浅主题。

## 设计原则

- **单一命名空间**：页面名 = 链接目标 = URL 键。`[[Foo]]` 指向的页面就叫 `Foo`。
- **Markdown 是唯一权威源**：存储引擎只做「内容 → 结构化索引」，不引入 block tree。
- **大小写不敏感**：`name` 和 `refs.target_name` 都是 `COLLATE NOCASE`。
- **无冲突写入**：每次 save 对当前页 delete + 重插 refs/properties。

## 项目结构

```
kb/
├── main.py              # FastAPI 应用、路由、启动事件
├── database.py          # SQLite schema、连接池、FTS/版本触发器
├── routers/api.py       # REST API 端点
├── parse.py             # Markdown 解析：[[links]]、#tags、key:: value
├── search.py            # 共享搜索：jieba 分词、FTS OR 组合、名称重排、片段
├── timeutil.py          # 时区固定（import 即 tzset，见「时区」章节）
├── mcp_server.py        # MCP Server 工具定义（stdio / HTTP 共用，17 个工具，读写）
├── mcp_http.py          # MCP Server 的 Streamable HTTP 入口
├── mcp_public.py        # 公开只读子集（8 个 public_* 工具，只返回 #public 页面）
├── backup.py            # 自动备份（VACUUM INTO 快照 + 保留策略，应用内后台任务）
├── export.py            # 导出 CLI（markdown / json / zip）
├── import_logseq.py     # 从 Logseq 文件版导入
├── tests/               # 单元测试 + 前端 e2e（Playwright，真浏览器跑 vim 键位）
├── scripts/             # 运维脚本（时区修复、reindex）
├── templates/index.html # 页面外壳：设计 token(CSS) + DOM 骨架 + vendor 加载（987 行）
├── static/app.js        # 全部应用逻辑：路由/状态/渲染/编辑器/vim 层/窗口（5650 行）
├── static/plugin.js     # 插件内核（lazy.nvim 模型：spec 登记 + lazy 触发）
├── static/panel.js      # 面板容器（overlay / dock / full 三种模式）
├── static/plugins/      # 8 个插件（sidebar/gantt/hint/toc/health/saved-search/manager/autosave-hint）
├── static/themes/       # Catppuccin 四口味（结构层 + 参数层分离）
├── static/sw.js         # 离线外壳（改 static/ 策略必须 bump VERSION）
├── static/vendor/       # 自托管前端依赖（无 CDN）
├── docs/                # ARCHITECTURE / UI-BRANCH / PLUGIN-MODEL / MOBILE-INPUT
├── MCP_REMOTE.md        # MCP 远程接入指南
├── run.sh               # 启动脚本
├── data/kb.db           # SQLite 数据库（首次启动自动创建）
```

## 两个分支：`main` 和 `ui-lazyvim`

仓库里有**两套前端**，各占一个分支。后端（Python 那部分）是共用的，两边都该有同样的修复。

| | `main` | `ui-lazyvim` |
|---|---|---|
| 前端形态 | 旧版：单文件 `templates/index.html`（约 5234 行内联 CSS/JS） | 新版：模板外壳 + `static/app.js` + 插件架构 |
| 编辑器 | CodeMirror + vim 键位（基础集） | 同一套 vim 键位，但对着真 nvim 做过差分校准 |
| 用途 | **发布用的稳定版**：只修 bug、处理 issue，不主动加新功能 | **开发前沿**：新功能、插件、vim 语义对齐都在这里 |
| 定位 | 上手门槛低，适合 vim 操作还不熟的人 | 面向习惯 vim / LazyVim 操作的人 |

### 为什么要留着旧前端

vim 的操作方案有门槛。发布时得有旧前端那个更温和的版本，所以 `main` 不能直接丢掉。
但它只做维护，不再加功能。

### 合并规则（重要）

- **后端修复要两边都有。** 改在后端（`mcp_server.py`、`parse.py`、`routers/`、`main.py`、
  `database.py`、`search.py`、`timeutil.py`）的修复，必须同步到两个分支，否则两边后端会越漂越远。
- **前端改动不互相合并。** 新前端的模板、`static/`、插件、`vim.js` 只留在 `ui-lazyvim`；
  旧前端的 `templates/index.html` 只留在 `main`。
- 后端修复从 `ui-lazyvim` 回 `main` 时，**按文件取最终版本**而不是整分支 merge
  （整分支 merge 会把新前端一起带过去）。

### 当前部署

生产 `kb` 容器挂的是 `ui-lazyvim` 的工作树（新前端，端口 8080）。
`main` 只存在于仓库和发布用途，这台机器上不跑它。

## 数据模型

### 表结构

```sql
CREATE TABLE pages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
    content    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE refs (
    source_id   INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    target_name TEXT NOT NULL COLLATE NOCASE,
    kind        TEXT NOT NULL DEFAULT 'link',  -- 'link' | 'tag'
    PRIMARY KEY (source_id, target_name, kind)
);
CREATE INDEX idx_refs_target ON refs(target_name);

CREATE TABLE properties (
    page_id INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    key     TEXT NOT NULL,
    value   TEXT,
    PRIMARY KEY (page_id, key)
);

CREATE TABLE page_versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    page_name  TEXT NOT NULL COLLATE NOCASE,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX idx_versions_name ON page_versions(page_name);

CREATE VIRTUAL TABLE pages_fts USING fts5(
    name, content, content='pages', content_rowid='id', tokenize='trigram'
);
```

触发器自动同步：
- FTS 索引（insert/update/delete）
- 版本快照：内容变更时自动将旧内容存入 `page_versions`；删除页面时快照全部内容（回收站数据源）

## 已实现功能

### 编辑器

- CodeMirror 5 + dracula/default 主题（随深浅主题切换）
- 实时预览（markdown-it 渲染）
- **分屏（vim 的 window）**：`:vsplit` / `:split` 开第二栏，
  `Ctrl-w` `w/v/s/c` 切窗/开窗/关窗（同 vim 语义；LazyVim 用户也可用
  `space w` 组，`space W` 是保存）。不带参数的 `:vsplit` 是**同一个文件两个窗口**
  （CodeMirror `linkedDoc`：共享内容与撤销历史，光标/滚动各自独立）；
  `:vsplit 另一页` 是两页并排对照，各有各的文档，`:wa` 一起存
- **同步滚动**：编辑器与预览区百分比同步（可关闭）
- **拖拽分界线**：中间 6px 分界线可拖拽调整左右比例（20%-80%）
- 斜杠命令（`/` 触发：标题、列表、代码块等）
- **引用补全**：`[[` 触发，上下箭头导航，Enter/Tab 选中，失焦安全
- **标签补全**：`#` 触发，按使用频次排序，与引用补全同一交互
- 保存 `Ctrl+S`，重命名支持
- **草稿自动保存**：编辑内容每 30 秒存入 localStorage（与打开时内容不同才存），误关/崩溃后重开编辑器出现恢复条，一键恢复或丢弃；保存成功自动清理
- **🕘 版本历史**：编辑已有页面时头部按钮，侧滑面板预览 + 一键恢复
- **🗑️ 删除**：确认弹窗，删除后可从回收站恢复
- **hover 链接预览**：悬停 `[[链接]]` 300ms 弹出内容摘要卡片（LRU 缓存 20 条），未创建页面可点击直接创建

### 版本历史与回收站

- 内容变更/删除时自动快照（SQL 触发器，零成本）
- 按页面名追踪，删除后版本仍可恢复
- 恢复动作本身也先快照（双保险，恢复错了还能再恢复回来）
- **回收站**：「所有页面」底部折叠区，一键恢复最新版本

### 导入/导出

- **📤 导出**：「所有页面」顶部按钮，zip 格式（每页一个 .md，front matter 含 tags/properties/时间戳）
- **📥 导入**：支持 .md 和 .zip，冲突策略可选跳过/覆盖
- CLI 工具：`python export.py markdown|json|zip`

### 导航与侧边栏

- **收窄模式**：`◀` 收窄为 56px 图标栏（保留图标 + tooltip），`▶` 展开
- **深浅主题**：`🌙/☀️` 切换，CSS 变量驱动（暗色 = Tokyo Night 色板，全部在 `[data-theme]` 变量层，无 JS 内联样式），跟随系统偏好，localStorage 持久化
- **自定义 CSS**：设置面板编辑 `data/custom.css`，实时预览。只需覆盖变量（如 `[data-theme="dark"] { --card: #16161e; }`）——组件全部读 `var()`，动态生成的卡片和两个主题都会自动生效，无需逐元素打补丁
- **命令面板 `Ctrl+K`**：
  - 混合搜索：页面名模糊匹配 + 标签 + 操作，FTS 内容匹配兑底
  - 前缀指令：`>` 只搜操作、`#` 只搜标签、`+ 页面名` 快速创建
  - 空状态显示最近访问 + 快捷操作
  - 上下文感知：编辑时多出保存/版本历史/删除
- **URL 路由**：刷新不丢位置，页面可分享可收藏，后退/前进生效
  - `/page/{name}` `/edit/{name}` `/new` `/all` `/graph` `/todo` `/journal/{date}` `/tag/{name}`
  - 自动检测部署前缀，子域名和路径前缀 nginx 均兼容
- **视图数据缓存**：60s TTL + 写操作失效，切换视图零请求秒开
- 全局事件委托（`[data-page]`、`[data-tag]`、`[data-nav]`）

### 移动端适配

- ≤ 768px 断点，纯 CSS 媒体查询 + 最小 JS 增强
- **侧边栏**：抽屉式 Overlay，汉堡 ☰ 按钮打开，点击遮罩关闭
- **编辑器**：编辑/预览标签切换（`预览` 按钮，切换后按钮变 `编辑` 常驻可切回），隐藏拖拽分隔条，浮动保存按钮（FAB）
- **编辑时顶栏折叠**：编辑视图下顶栏收缩为单行 ☰（MutationObserver 驱动，离开编辑器自动恢复）
- **触摸交互**：
  - 图谱单指拖动节点/平移画布，双指捏合缩放
  - 链接预览：tap 弹出底部卡片（替代 hover）
  - 禁用分隔条拖拽，增大点击区域（≥ 44px）
- **响应式面板**：命令面板底部上滑，版本面板 bottom sheet，设置全屏覆盖
- **链接预览卡片**：底部弹出（替代悬浮卡片），方便触摸操作

### 搜索

- FTS5 trigram 全文搜索（支持 CJK）
- **jieba 分词**：CJK 查询使用 jieba 分词后组合为 OR 查询，提升召回率
  - "记笔记的方法" → `"记笔记的方法" OR "记笔记"`（"方法" 走 LIKE 降级）
  - jieba 未安装时自动降级为原有行为
- 搜索结果按**名称相关度排序**：精确匹配 > 开头匹配 > 包含匹配 > 内容匹配
  （重排逻辑在 `search.py` 的 `rerank_by_name`，REST API 与 MCP search 共用）
- 匹配部分**高亮标记**
- `<3` 字符走 LIKE 兜底

### 页面浏览

- **所有页面**：字母排序，实时筛选，DocumentFragment 批量渲染
- **🩺 体检**（所有页面内折叠区）：孤立页清单（零入链，按更新时间排序）+ 断链清单（按目标聚合，显示引用来源，一键创建缺失页）；折叠条后台预计算摘要数字，不展开也知道有没有问题。数据来自图谱 API，零新增后端
- **键盘流**：列表页 `j`/`k` 上下移动（高亮 + 竖条），`Enter` 打开，`Esc` 取消；输入焦点/中文输入法/移动端自动失效；编辑器 `Ctrl/Cmd+B` 加粗、`Ctrl/Cmd+I` 斜体（有选区包裹，无选区插入定界符）
- **首页最近页面**：按 今天/昨天/本周 分组，相对时间（`3 小时前`）
- 页面详情：反向链接（含引用原文行）、标签、属性
- **反向链接预览**：每条反链显示源页面中引用本页的原文行（`parse.py` 的 `find_link_lines`，大小写不敏感、含别名形式，截 200 字符，前端两行截断）

### 任务管理（TODO）

- 侧边栏入口 → 任务页面
- **多页面切换**：设置中任务来源页支持逗号分隔多个（如 `Tasks, 工作, 树莓`），任务视图顶部下拉即时切换；当前选择持久化，回退到列表第一项
- **快速添加**：列表顶部输入框，回车即加（纯文本默认 p2 今天开始，支持完整语法）
- **勾选完成**：
  - 普通任务 → 行尾追加 `done:日期`，灰显+删除线
  - 循环任务 → 自动滚动到下周期（逾期多周期会连续追赶），保持活跃
  - 取消勾选 → 移除 `done:` 标记
- **统计条**：全部/🔴逾期/🟠今天/🔵本周/✓已完成 计数，点击即筛选
- **排序**：按截止日（默认）/优先级/开始日
- **列表视图**：优先级圆点、逾期红字、关联链接可点击、完成态灰显
- **甘特图视图**（Frappe Gantt）：
  - 日/周/月视图切换
  - 日期范围筛选
  - 优先级颜色（p1 红 / p2 橙 / p3 黄 / p4 绿）
  - **循环任务预览**：未来 2 个周期以半透明条展示
  - **拖拽写回**：拖动条子（或拉左右把手）改日期，松手就写回任务页那一行
    —— 起始日期和 `due:` 一起改，`rec:` / `[[链接]]` / `done:` 原样保留。
    原来拉完只改了内存、一刷新就回弹（磁盘上什么都没变）。现在写回前先
    重新读一次页面、按**原文内容**定位那一行；行已变或重名行不止一条就
    拒写并说明原因，绝不猜。没有 `due:` 的任务只横拖时不会凭空补出 `due:`
  - 悬浮弹窗：日期、优先级、关联链接、重复语法
- 任务来源：指定 KB 页面，解析语法：

```
p1 2024-01-15 [[相关页面]] 任务内容 due:2024-01-20 rec:1w done:2024-01-18
```

重复语法：
| 语法 | 含义 |
|------|------|
| `rec:1w` | 普通每周：完成日 + 7 天 |
| `rec:+1m` | 严格每月：固定日期（如每月 15 号），逾期多周期自动追赶 |
| `rec:3b` | 每 3 个工作日（跳过周末） |
| `rec:+1y` | 严格每年（生日等），逾期多年一次勾选直接追到未来 |
| `rec:Nd` / `rec:Nw` | 通用：N 天/周 |

`done:日期` 标记任务完成；循环任务勾选时不加 done 而是滚动 due 到下周期。

### 首页看板与嵌入引用

- **首页即看板**：约定页面（默认 `KB-看板`，设置中可改/清空禁用）存在时，首页顶部渲染该页内容，下方保留"最近页面"分组；首页右上角"✏️ 编辑看板"直达编辑（页面不存在则预填名字新建）
- **嵌入引用 `![[页面名]]`**：把目标页面内容嵌入当前位置渲染（与 `[[链接]]` 同族语法）；嵌套深度限制 2 层自动切断循环引用；目标不存在显示占位，点击即创建
- 看板是普通页面：版本历史、MCP `update_page`、mermaid 图表全部可用——配置即内容，无独立配置界面
- 图片上传暂未支持，外链 `![](url)` 可用

### Mermaid 图表

- 笔记中写 ` ```mermaid ` 代码块即渲染成图（flowchart / sequence / pie / gantt / class / state 等），Markdown 是唯一权威源，无中间产物
- **按需加载**：mermaid 9.4.3（UMD，自托管 `static/vendor/`）首次遇到图表块才加载；加载失败时降级显示原码
- **主题联动**：图表配色注入 KB 设计 token（accent/tag/p1-p4/卡片底色），深浅切换即时重渲染
- **编辑预览**：实时预览中同步渲染（300ms 防抖）；语法错误时显示 mermaid 错误图，不影响页面其余部分
- **斜杠命令** `/图表`：插入 graph 骨架模板
- **任务导出**：任务视图甘特 tab 一键"复制代码"——当前任务页转 mermaid gantt 代码块，粘贴到任意页面即成活图（数据流单向：任务 → 文本，不产生会过时的生成页）

### 知识图谱

- **力导向布局**（手写力模型：斥力 + 弹簧 + 向心 + alpha 冷却，零依赖），收敛后自动适配视图；拖动节点时固定该点，松手后邻居重新排布
- **全屏模式**：填充整个内容区
- **缩放**：滚轮缩放（以鼠标位置为中心，0.1x-5x）+ +/-/⟲ 按钮
- **平移**：拖拽背景平移（grab 光标）
- **节点拖动**：拖拽单个节点重新布局，连线跟随
- 节点大小随连接数变化，悬浮 tooltip
- **hover 聚焦**：悬停节点高亮相邻节点与连线，其余淡出；孤立节点灰显

## 解析层 (`parse.py`)

```python
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TAG_RE = re.compile(r"(?<![0-9A-Za-z_#])#(?!\+)([\w-]+)")
URL_RE = re.compile(r"(?i)\b(?:https?|ftp)://[^\s)\]\"'<>]+")
PROPERTY_RE = re.compile(r"^\s*-?\s*([^\s:：]+)::\s*(.*)$")
```

- `extract_links()` → `set[str]`
- `extract_tags()` → `set[str]`
- `extract_properties()` → `dict[str, str|None]`
- `parse()` → `{"links", "tags", "properties"}`

标签解析规则：

- **左侧边界限 ASCII**：`(?!<[0-9A-Za-z_#])`。Python 的 `\w` 会匹配 CJK，若用
  `(?<![\w#])` 则 `第12周#Monday` 会被后端拒而前端仍补全 → 前后端漂移。
  写成 ASCII-only 后两边一致，且 CJK 标签名（`#采购`）照常工作
- **URL 先剥离**：`https://x.com/#grid12` 的 `#grid12` 是 URL 片段，不是标签
- 标签字符集 `[\w-]`（含汉字 + 连字符），尾部连字符剥离；全角/半角标点终止标签
- **三个信号都跳过代码**（`#tag` / `[[link]]` / `key:: value` 一律）——2026-11-27
  之前只有标签过 `CODE_RE`，链接和属性是裸的，refs 表里因此躺着 21 条来自代码块的
  假链接（`[[tool.uv.index]]` 是 pyproject 的 TOML 表头、`[[:space:]]` 是 grep 的字符类）
- **代码的三种形态都剥**：` ``` ` / `~~~` 围栏、行内反引号、**4 空格缩进块**
  （判据：4+ 空格 + 前一行是空行 + 缩进后不是列表子弹/引用标记；用整行置空而非删行，
  行号不变）
- **tab 缩进不算代码块**——真实页面是 Logseq 大纲，`\t\t- #深夜写文`、`\t- [[兵推]]`
  是正文。以 markdown-it 为 oracle 全库比对过：tab 缩进会被它判成 `code_block`
  （`虚拟主播` 页 L2-L23 整段），一并剥掉会误删 20 个真链接
- `##` 标题、org 标记（`#+BEGIN_...`）不误判

> 前端 `TAG_TRIGGER_RE` 必须与后端同步：
> `/(^|[^#0-9A-Za-z_])#([\p{L}\p{N}_-]*)$/u`
>
> 改任何一侧都要跑 `python -m unittest discover -s tests`（37 + 7 例）；
> **parser 改了必须重建索引**：`python scripts/reindex.py --dry-run` 看差多少，
> 再去掉 `--dry-run` 实际跑（`refs` / `properties` 是派生的，不重建就会漂移）。

大小写去重：`casefold()` 字典归并，防止 `[[Foo]]` + `[[foo]]` 触发 UNIQUE 约束。

## API 参考

### Pages

| Method | Path | Body | Description |
|--------|------|------|-------------|
| `GET` | `/api/pages` | — | 列表（`?tag=`、`?search=`、`?limit=`、`?offset=`） |
| `GET` | `/api/pages/names` | — | 所有页面名 |
| `GET` | `/api/pages/{name}` | — | 详情 + tags + links + backlinks（含引用原文行 snippet） + properties |
| `POST` | `/api/pages` | `{name, content}` | 创建 |
| `PUT` | `/api/pages/{name}` | `{name?, content?}` | 更新（改名时重写引用） |
| `PATCH` | `/api/pages/{name}/rename` | `{name}` | 原子改名（含 refs 冲突预处理） |
| `DELETE` | `/api/pages/{name}` | — | 删除（自动快照到版本历史） |

### Versions（版本历史）

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/pages/{name}/versions` | 版本列表（最新 100 条，含大小/时间） |
| `GET` | `/api/pages/{name}/versions/{id}` | 查看版本内容 |
| `POST` | `/api/pages/{name}/versions/{id}/restore` | 恢复（已删除页面会重建） |
| `DELETE` | `/api/pages/{name}/versions` | 清空该页历史 |
| `GET` | `/api/trash` | 回收站：已删除页面列表 |

### Export / Import

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/export/zip` | 导出 zip（每页一个 .md + front matter） |
| `GET` | `/api/export/json` | 全量 JSON 导出（pages + refs） |
| `POST` | `/api/import` | 导入 .md 或 .zip（`?conflict=skip\|overwrite`） |

### Tags

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/tags` | 所有标签 + 计数 |
| `GET` | `/api/tags/{name}/pages` | 按标签筛选 |

### Graph

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/graph` | 全图（nodes + edges） |

## MCP Server（AI Agent 接入）

`mcp_server.py` 暴露 17 个工具，供 Claude Desktop / Cursor / Hermes 等 AI agent 直接读写知识库。支持两种传输：

| 传输 | 入口 | 适用场景 |
|------|------|----------|
| **stdio** | `python mcp_server.py` | 本地 Claude Desktop / 跨设备 over SSH |
| **Streamable HTTP** | `python mcp_http.py` | 服务端常驻（推荐）：一份进程服务多个客户端 |

> 为什么要有 HTTP 变体：stdio 下**每个 MCP 客户端都会拉起一份** `python mcp_server.py` 进程（本机一度同时有 4 份，各 ~80MB PSS）。HTTP 只有一份常驻，多客户端共享。

### 公开子集端点（`mcp_public.py`，2026-11-20）

`mcp_public.py` 是**只读、按标签过滤**的第二入口，用来把 KB 的一部分
安全地开放给 AI 机器人（比如 QQ 群里给别人问答）。

| 项 | 全量 `kb-mcp` | 公开 `kb-mcp-public` |
|---|---|---|
| 脚本 | `mcp_http.py` → `mcp_server.py` | `mcp_public.py` |
| 工具数 | 17（读 + 写） | 8（**只读**） |
| 过滤 | 无 | 强制 `#public` 标签 |
| 宿主端口 | `127.0.0.1:8092` | `127.0.0.1:8100` |

公开端点的工具都带 `public_` 前缀：`public_search` / `public_get_page` /
`public_list_pages` / `public_get_tags` / `public_get_pages_by_tag` /
`public_get_recent_pages` / `public_recently_changed` / `public_get_backlinks`。

隔离三原则：

1. **SQL 层白名单**，不是 prompt 约束。每条查询都追加
   `AND p.id IN (SELECT source_id FROM refs WHERE kind='tag' AND lower(target_name)='public')`
2. **无写工具** —— 越权也改不了 KB
3. **统一话术** —— 私有页和不存在页都返回 `Page 'x' not found`，堵存在性探测

**元数据也要过滤**：`public_get_page` 的 `links` / `backlinks` 字段做了同样的
公开子查询 —— 曾有私有页名从 `links` 泄露出去（`树莓-小组进阶` 链向 4 个私有页）。
内容过滤之外，links/backlinks/tags 每个都要过一遍。

只读性在连接层强制（`mode=ro` URI + `PRAGMA query_only=ON`）。
⚠️ `data/` **不能**挂 `:ro`：KB 是 WAL 模式，SQLite 打开 WAL 库必须能写 `-shm`，
只读挂载会直接 `unable to open database file`。

**在网页里给某页正文加 `#public` → 公开端点下一次请求立刻可见**
（写入时 `routers/api.py` / `mcp_server.py::_sync_refs` 都会重算 `refs`）。

标签名可用环境变量 `KB_PUBLIC_TAG` 改（compose 里固定为 `public`）。

### 必须 `stateless_http=True`（2026-11-20 踩的坑）

两个端点都在 `mcp.run(...)` 里传了 `stateless_http=True`：

```python
mcp.run(transport="http", host=host, port=port, path=path, stateless_http=True)
```

**不传会出事**：FastMCP 默认有状态，服务端给每个客户端发 `mcp-session-id`，
之后每个请求都要带它。服务端一重启，客户端手里的旧 id 就换来
`404 Session not found` → AstrBot 包成 `McpError("Session terminated")`，
而它的重连逻辑只认 `anyio.ClosedResourceError`，**不重连** →
工具永久坏掉，必须手动重启 AstrBot。

即「改 KB 侧任何东西都要连带重启机器人」，耦合很蠢。

改 stateless 后：`initialize` 不返回 session-id，带垃圾 id 或不带 id 都返回 200。
回归测试：只重启 `kb-mcp-public`、不重启 AstrBot，公开工具成功 7 次 0 失败。

这两个端点纯只读/无会话状态，stateless 完全安全。

```sh
# 首次部署：复用现有镜像，避免在手机上重建 449MB
docker tag kb-docker-kb-mcp kb-docker-kb-mcp-public
docker compose up -d --no-build kb-mcp-public
```

### 工具清单

| 类别 | 工具 | 说明 |
|------|------|------|
| 读 | `search(query)` | FTS 全文搜索（jieba 分词 + 名称相关度重排 + 内容摘要片段，省一次 get_page） |
| 读 | `get_page(name)` | JSON 返回：`content` 独立字段 + tags/links/backlinks/properties，可安全回喂 `update_page` |
| 读 | `list_pages()` | 所有页面名 |
| 读 | `get_recent_pages(limit)` | 最近更新页面 |
| 读 | `recently_changed(since)` | 某时间点之后改动的页面（增量同步：`2026-10-25` 或带时分秒） |
| 读 | `get_tags()` | 所有标签 + 计数 |
| 读 | `get_pages_by_tag(tag)` | 按标签查页面 |
| 读 | `get_backlinks(name)` | 反向链接（含引用原文行） |
| 写 | `create_page(name, content)` | 创建页面 |
| 写 | `update_page(name, content)` | 更新页面（整页覆盖） |
| 写 | `rename_page(old, new)` | 原子改名 + 重写入链 |
| 写 | `delete_page(name)` | 删除（版本快照保留，可恢复） |
| 行级 | `append_to_page(name, content)` | 追加写入页尾（自动补换行，避免全文覆盖） |
| 行级 | `append_to_journal(content, date?)` | 追加到日记页（默认今天，不存在则创建）——AI 记录当下的一步调用 |
| 行级 | `delete_lines(name, start_line, end_line)` | 按行号区间删除（1-based 含端点，返回被删行供核对） |
| 保险 | `get_page_versions(name)` | 版本历史（已删除页面也可查） |
| 保险 | `restore_page_version(name, id)` | 恢复旧版本 |

### stdio（Claude Desktop 等本地客户端）

`claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "kb": {
      "command": "python3",
      "args": ["/path/to/kb/mcp_server.py"],
      "env": { "KB_DB_PATH": "/path/to/kb/data/kb.db" }
    }
  }
}
```

> ⚠️ MCP SDK 只继承白名单环境变量（PATH、HOME 等），`KB_DB_PATH` **必须在客户端配置里显式设置**，否则回退到 `<脚本目录>/data/kb.db`。

### Streamable HTTP（服务端常驻）

```bash
python mcp_http.py            # 默认 0.0.0.0:8081/mcp/
# KB_MCP_HOST / KB_MCP_PORT / KB_MCP_PATH 可覆盖
```

客户端配置：

```yaml
mcp_servers:
  kb:
    url: http://127.0.0.1:8092/mcp/
    timeout: 120
    connect_timeout: 60
    enabled: true
```

> ⚠️ MCP 端点**不鉴权**，所以必须绑 `127.0.0.1` 或经 SSH/受控代理访问——直接暴露到 tailnet 等于把 KB 读写开放给所有设备。跨设备接入方式见 [`MCP_REMOTE.md`](MCP_REMOTE.md)。

## 启动

### 本地

```bash
pip install fastapi uvicorn aiosqlite
python3 -m uvicorn main:app --host 0.0.0.0 --port 8080
```

### Docker Compose

```yaml
services:
  kb:
    build:
      context: .
      args:
        KB_UID: ${KB_UID:-1000}
        KB_GID: ${KB_GID:-1000}
        PIP_INDEX_URL: ${PIP_INDEX_URL:-https://mirrors.ustc.edu.cn/pypi/simple}
    container_name: kb
    ports:
      - "127.0.0.1:8080:8080"
    volumes:
      - ./data:/app/data
    restart: unless-stopped
    environment:
      - KB_DB_PATH=/app/data/kb.db
      # 容器必须跑在用户时区，否则 glibc 回落 UTC，SQLite 写入的
      # localtime 会是 UTC 时刻，而浏览器按本地渲染 → 全站时间戳差 8 小时
      - TZ=Asia/Shanghai
      - KB_IP_WHITELIST=1
      - KB_ALLOWED_CIDRS=100.64.0.0/10,127.0.0.0/8,172.17.0.0/16,172.22.0.0/16,::1/128,fd7a:115c:a1e0::/48
      - KB_TRUSTED_PROXIES=127.0.0.0/8,::1/128,172.16.0.0/12
      # 自动备份（默认开启，data/backups/ 保留 30 份）
      # - KB_BACKUP_KEEP=30

  # MCP server（Streamable HTTP）：一份进程服务多个客户端。
  # 端点不鉴权 → 只绑 127.0.0.1。
  kb-mcp:
    build:
      context: .
      args:
        KB_UID: ${KB_UID:-1000}
        KB_GID: ${KB_GID:-1000}
    container_name: kb-mcp
    command: ["python3", "/app/mcp_http.py"]
    ports:
      - "127.0.0.1:8092:8081"
    volumes:
      - ./data:/app/data
    restart: unless-stopped
    environment:
      - KB_DB_PATH=/app/data/kb.db
      - TZ=Asia/Shanghai
```

```bash
# 容器以非 root 运行，uid 必须与 data/ 属主一致，否则写不进 kb.db
KB_UID=$(id -u) KB_GID=$(id -g) docker compose up -d --build

docker compose logs -f        # 查看日志
docker logs kb --tail 20      # 查看容器日志
```

数据库 `./data/kb.db` 挂载到宿主机，重建容器数据不丢；两个服务共享同一份 SQLite（WAL 模式支持多进程并发读写）。

> 容器使用 `USER ${KB_UID}:${KB_GID}` 降权运行（Dockerfile）。uid 不匹配时，
> 启动自检会直接报错退出并提示正确命令，不会等到首次保存才报
> “attempt to write a readonly database”。

### 时区（重要）

数据库存的是**无时区的本地时刻**（`datetime('now','localtime')`），前端按浏览器本地渲染。因此**进程时区必须与用户时钟一致**：

```python
import timeutil   # noqa: F401 — import 即固定时区
```

`timeutil.py` 在 import 时设置 `TZ` 并调 `time.tzset()`，让 Python 与 SQLite 的 `localtime` 一致；默认 `Asia/Shanghai`，可用 `KB_TZ` 覆盖。

各入口（`database.py` / `export.py` / `import_logseq.py` / `mcp_server.py`）都 import 了它。容器里还需 `TZ=Asia/Shanghai`（compose 已配）——**两者缺一不可**：
- 缺 `TZ`：容器 glibc 回落 UTC → 写入的本地时刻差 8 小时
- 缺 `import timeutil`：即使 `TZ` 正确，进程内 SQLite 连接的 `localtime` 也可能不跟随

实测：缺 `TZ` 时 SQLite 写 `06:53`，`import timeutil` 后写 `14:53`（= 真实 CST）。

> 端口绑 `127.0.0.1` 而非 `0.0.0.0`：nginx 从本机反代，避免直接暴露后被
> 伪造 `X-Forwarded-For` 绕过 IP 白名单。

### nginx 反向代理

**生产环境（fajita）**：Tailscale Serve → nginx :8081 → Docker :8080

```nginx
# API 路径：剥掉 /kb 前缀
location /kb/api/ {
    proxy_pass http://127.0.0.1:8080/api/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;
}

# 页面路径：不剥前缀，前端 detectBase() 自动处理
location /kb/ {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header Accept-Encoding "";
    proxy_buffering off;
    add_header Cache-Control "no-store" always;
    expires off;
}
```

> ⚠️ 不要用 `sub_filter` 重写 HTML/JS——前端 `detectBase()` 已自动处理 `/kb/` 前缀。
> ⚠️ 不要用 `proxy_pass http://kb:8080/;`（尾斜杠会剥掉前缀，API 请求会 404）。

**子域名部署**

```nginx
server {
    server_name kb.example.com;
    location / {
        proxy_pass http://kb:8080;
    }
}
```

### IP 白名单（内网保护）

应用内置 IP 白名单中间件，默认只允许 Tailscale 网段和本机访问，外部 IP 返回 403：

| 环境变量 | 默认值 | 说明 |
|----------|--------|------|
| `KB_IP_WHITELIST` | `1` | 设为 `0` 关闭（本地开发） |
| `KB_ALLOWED_CIDRS` | `100.64.0.0/10,127.0.0.0/8,::1/128,fd7a:115c:a1e0::/48` | 放行网段（逗号分隔） |

- `100.64.0.0/10` = Tailscale CGNAT 网段；`fd7a:115c:a1e0::/48` = Tailscale IPv6 ULA
- 反向代理后自动读 `X-Forwarded-For` 第一跳作为真实客户端 IP
- MCP Server / CLI / export.py 直连 SQLite，不走 HTTP，不受影响
- 被拦截时：API 返回 JSON 403，页面返回中文提示页

### 备份

**自动备份（内置）**：应用启动 60 秒后做第一次快照，之后每 24 小时一次；用 `VACUUM INTO` 原子快照，服务运行中可安全执行，不需要停机。文件在 `<data>/backups/kb-YYYYMMDD-HHMMSS.db`，按时间排序保留最新 N 份。

| 环境变量 | 默认值 | 说明 |
|----------|--------|------|
| `KB_BACKUP_ENABLED` | `1` | 设 `0` 关闭 |
| `KB_BACKUP_DIR` | `<data>/backups` | 快照目录 |
| `KB_BACKUP_KEEP` | `30` | 保留份数 |

手动备份（临时另存一份时）：

```bash
# 直接复制 SQLite 文件（WAL 模式下先 checkpoint）
sqlite3 data/kb.db "PRAGMA wal_checkpoint"
cp data/kb.db backup/kb-$(date +%Y%m%d).db
```

## 技术栈

| 层 | 技术 |
|----|------|
| 后端 | Python 3.11+, FastAPI, aiosqlite |
| 前端 | Vanilla JS (ES2020+), CodeMirror 5.65.7, markdown-it 13.0.2, Frappe Gantt 0.6.1, Mermaid 9.4.3（均自托管 `static/vendor/`，无 CDN） |
| 数据库 | SQLite 3.35+ (WAL mode, FTS5 trigram) |
| 服务器 | Uvicorn (ASGI) |

### 前端依赖已 vendored（无 CDN）

所有前端库都在 `static/vendor/` 下，由本应用自己提供，**不请求任何外部 CDN**：

```
static/vendor/
  codemirror/   codemirror.min.{js,css} dracula.min.css markdown.min.js
                closebrackets matchbrackets active-line
  markdown-it.min.js
  frappe-gantt/ frappe-gantt.min.{js,css}
```

原因：CDN 一旦不可达（离线 / 内网 / 墙），`<script>` 会报 `window.markdownit is not a function` 并**中断整个内联脚本**，页面直接白屏且无任何提示。现在客户端网络受限也能正常使用。

`templates/index.html` 头部有一段 bootstrap，先用 `document.write` 注入带部署前缀的资源标签（`{'<prefix>'}/static/vendor/...`），并把结果存入 `window.__KB_BASE__` 供主脚本复用，避免前端重复推导前缀。

后端 `main.py` 有一段中间件把 `/<prefix>/static/...` 重写为 `/static/...`，所以子域名与路径前缀两种部署都能拿到资源，**无需额外的 nginx location**。

> 升级依赖：从 CDN 下载新版本覆盖 `static/vendor/` 下同名文件即可。

### PWA（可安装 + 离线可用）

依赖全部本地化后，离线只差一层缓存：

| 文件 | 作用 |
|------|------|
| `static/manifest.webmanifest` | 应用清单（名称/图标/独立窗口） |
| `static/sw.js` | Service Worker，预缓存应用外壳 |
| `static/icons/icon-{192,512}.png` + `icon-maskable-512.png` | 图标 |

**缓存策略**：

| 请求 | 策略 | 理由 |
|------|------|------|
| `/api/*` | **不介入** | 数据必须实时，缓存一条旧笔记比请求失败更糟 |
| 页面导航 | 网络优先 → 缓存的 `index.html` 兜底 | 在线拿最新，离线仍能打开 |
| `/static/*` | 缓存优先 | vendored 资源除非改版本号否则不变 |

离线时页面底部会出现横幅提示“仅显示已缓存内容”，不会静默空白。

> `sw.js` 和 `manifest.webmanifest` 由 `main.py` 在**应用根路径**提供（不是 `/static/`）：
> Service Worker 的作用域由其自身 URL 推导，manifest 的 `start_url` / `scope` /
> 图标路径也都是相对 manifest 解析。放在根路径后，`/` 与 `/kb/` 两种部署都
> 无需改 nginx、也无需 `Service-Worker-Allowed` 响应头。
>
> 改动了外壳内容后需 **递增 `sw.js` 里的 `VERSION`**，否则客户端继续用旧 HTML。

## 路线图

### 已完成

- [x] 侧边栏收窄 + 展开按钮
- [x] 深浅主题切换
- [x] 移动端适配（触摸事件 + 响应式布局：抽屉侧边栏、编辑/预览切换、FAB 保存、触摸图谱交互）
- [x] 引用补全增强（上下键导航、失焦安全）
- [x] 编辑器同步滚动 + 拖拽分界线
- [x] 所有页面浏览 + 筛选
- [x] 搜索结果按相关度排序 + 高亮
- [x] 任务管理（甘特图 + 列表 + 日期范围筛选）
- [x] Docker 部署方案
- [x] 性能优化（列表渲染、日期格式化、HTML 转义）
- [x] 日记编辑器升级 CodeMirror（复用 initCM）
- [x] 知识图谱缩放/平移/节点拖动（原生 SVG，无需库）
- [x] 重命名事务（`PATCH /rename` + refs 冲突预处理）
- [x] 导入/导出（zip + JSON + CLI）
- [x] 页面历史（自动快照 + 恢复 + 回收站）
- [x] MCP Server（17 个工具：读/写/行级修改/版本恢复闭环）
- [x] 命令面板 `Ctrl+K`（混合搜索 + 前缀指令 + 快速捕获）
- [x] hover 链接预览（内容卡片 + 一键创建缺失页）
- [x] `#` 标签补全（与 `[[` 补全同交互）
- [x] URL 路由（刷新不丢位置 + nginx 双模式兼容）
- [x] 视图数据缓存（60s TTL + 写失效，切换秒开）
- [x] TODO 交互化（勾选完成 + 循环滚动 + 统计筛选 + 快速添加）
- [x] FTS 搜索优化（jieba 分词 + OR 组合查询 + LIKE 降级，改善 CJK 短查询）
- [x] 前端依赖自托管（vendor，零 CDN 依赖）
- [x] PWA（可安装 + Service Worker 离线外壳 + 离线提示）
- [x] 容器降权运行（非 root，uid 可通过 build args 对齐）
- [x] 容器时区固定（`TZ` + `timeutil.py`，避免时间戳差 8 小时）
- [x] MCP Streamable HTTP 传输（`mcp_http.py`，一份进程服务多个客户端）
- [x] 标签解析边界修正（URL 片段不算标签 + 前后端 CJK 规则对齐）
- [x] refs 一致性（改名只改 link、删页级联、孤儿 tag 不计入列表）
- [x] 单元测试（32 例：解析边界 / FK 级联 / 改名 / 孤儿 ref）
- [x] 公开只读子集 MCP 端点（8 个 `public_*` 工具 / SQL 层 `#public` 白名单 / 只读连接）
- [x] MCP HTTP `stateless_http=True`（服务端重启不再让客户端永久 404）
- [x] 页面总数不受 `/api/pages` 的 500 上限影响（`/api/pages/count` + offset 分页）
- [x] 分屏（`:vsplit` / `Ctrl-w v` / `Ctrl-w w` / `Ctrl-w c`，两栏各自独立的脏状态与撤销栈）
- [x] 甘特图拖拽写回任务页（`on_date_change` → 只改 `start:` / `due:`，行变过就拒写）
- [x] vim 语义差分（对真 nvim 0.12.2 跑 318 例按键序列，全文与光标全一致）
- [x] 命令面板 `Ctrl+K`（模糊匹配页名 + 插件命令 + ex 命令，Tab 切分组）
- [x] Markdown 斜杠菜单（`/h1` `/list` `/todo` `/code` `/bold` …，22 条命令）
- [x] MCP 错误路径全部 `raise ToolError`（协议层 `isError=true`，客户端能识别失败）

### 待办

#### 体验优化

| 优化 | 影响 | 复杂度 |
|------|------|--------|
| ~~无认证~~：IP 白名单已实现（Tailscale + 本机放行） | 安全 | ✅ |
| ~~移动端适配~~：触摸事件 + 响应式布局（抽屉侧边栏 + 编辑/预览切换 + FAB 保存 + 触摸图谱） | 移动 | ✅ |
| ~~PWA~~：离线访问 + 添加到主屏幕（已实现，依赖全本地化） | 离线 | ✅ |

#### 功能增强

| 优化 | 影响 | 复杂度 |
|------|------|--------|
| **block reference**：`((uuid))` 支持 | 功能 | 高 |
| ~~FTS 优化~~：jieba 分词 + OR 组合查询 + LIKE 降级 | 搜索 | ✅ |

#### 架构演进

| 优化 | 影响 | 复杂度 |
|------|------|--------|
| **多用户**：`users` 表 + JWT | 多租户 | 高 |
| **插件系统**：slash commands 注册制 | 可扩展性 | 中 |
| **实时协同**：WebSocket + Yjs/OT | 协作 | 高 |

## 导入 Logseq 数据

```bash
LOGSEQ_DIR=/path/to/logseq python import_logseq.py
```

全量重建：先删库 → 重新初始化 → 逐页解析写入。

## License

MIT
