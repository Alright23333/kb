"""SQLite storage engine for the knowledge base.

Model: single-namespace "File-version" like Logseq.
- A page is identified by its `name` only (title = link target = URL key).
- Markdown content is the source of truth; this engine indexes it into
  refs (links + tags) and properties on every write.
"""
import os

import aiosqlite

# Pin the process timezone before any timestamp is written: the DB stores
# naive local times and the front-end shows them as browser-local.
import timeutil  # noqa: F401  — importing pins TZ

DB_PATH = os.environ.get("KB_DB_PATH", "/home/user/services/kb/data/kb.db")

SCHEMA = """
-- Pages: `name` is the single unique key (title = link target = URL key).
CREATE TABLE IF NOT EXISTS pages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
    content    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Refs: unified table for both wiki-links and tags.
-- `kind` is 'link' for [[x]] and 'tag' for #x.
-- `target_name` may not exist as a page yet (unresolved link).
CREATE TABLE IF NOT EXISTS refs (
    source_id   INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    target_name TEXT NOT NULL COLLATE NOCASE,
    kind        TEXT NOT NULL DEFAULT 'link',
    PRIMARY KEY (source_id, target_name, kind)
);
CREATE INDEX IF NOT EXISTS idx_refs_target ON refs(target_name);

-- List views order by updated_at; without this the sort is a full scan.
CREATE INDEX IF NOT EXISTS idx_pages_updated ON pages(updated_at);

-- Properties: key:: value parsed from content (classification/query hooks).
CREATE TABLE IF NOT EXISTS properties (
    page_id INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    key     TEXT NOT NULL,
    value   TEXT,
    PRIMARY KEY (page_id, key)
);

-- Full-text search. trigram tokenizer indexes CJK n-grams; queries shorter
-- than 3 chars fall back to LIKE automatically by SQLite.
CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    name, content,
    content='pages',
    content_rowid='id',
    tokenize='trigram'
);

-- Page versions: snapshot on every content change or delete.
-- Tracked by page NAME (not FK) so versions survive deletion/rename.
CREATE TABLE IF NOT EXISTS page_versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    page_name  TEXT NOT NULL COLLATE NOCASE,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
-- 索引必须与列的排序规则一致（page_name 是 COLLATE NOCASE）。
-- 不带 NOCASE 时 `WHERE page_name = ?` 虽然结果正确（列声明已 NOCASE），
-- 但索引的排序规则对不上，规划器拿不到最优的索引范围扫描。
CREATE INDEX IF NOT EXISTS idx_versions_name ON page_versions(page_name COLLATE NOCASE);

-- Snapshot previous content when it actually changes.
CREATE TRIGGER IF NOT EXISTS pages_version_on_update
AFTER UPDATE OF content ON pages
WHEN old.content != new.content
BEGIN
    INSERT INTO page_versions (page_name, content, created_at)
    VALUES (old.name, old.content, datetime('now', 'localtime'));
END;

-- Snapshot full page before deletion (enables restore).
CREATE TRIGGER IF NOT EXISTS pages_version_on_delete
BEFORE DELETE ON pages
BEGIN
    INSERT INTO page_versions (page_name, content, created_at)
    VALUES (old.name, old.content, datetime('now', 'localtime'));
END;

CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, name, content) VALUES (new.id, new.name, new.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, name, content)
    VALUES ('delete', old.id, old.name, old.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, name, content)
    VALUES ('delete', old.id, old.name, old.content);
    INSERT INTO pages_fts(rowid, name, content) VALUES (new.id, new.name, new.content);
END;
"""


async def get_db() -> aiosqlite.Connection:
    """Return a connection with sane per-connection pragmas.

    journal_mode is persistent in the database file, so it is set once in
    init_db() rather than on every connection. busy_timeout matters because
    the web app and the MCP server write concurrently from separate
    processes; without it SQLite raises 'database is locked' immediately.
    """
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA busy_timeout=5000")
    await db.execute("PRAGMA foreign_keys=ON")
    await db.execute("PRAGMA synchronous=NORMAL")
    return db


async def init_db() -> None:
    """Create the schema if it does not exist yet."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.executescript(SCHEMA)
        await _migrate_versions_index(db)
        await db.commit()


async def _migrate_versions_index(db) -> None:
    """把老库里的 idx_versions_name 换成带 COLLATE NOCASE 的版本。

    SCHEMA 里用的是 `CREATE INDEX IF NOT EXISTS`，对**已存在**的旧索引
    什么都不做 —— 只改 SCHEMA 的话，新库是对的，老库永远修不到。
    这里查一下实际定义，不一致就删了重建（幂等，可以反复跑）。
    """
    try:
        row = await (await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_versions_name'"
        )).fetchone()
    except Exception:
        return
    if not row or not row[0]:
        return
    if "NOCASE" in row[0].upper():
        return
    await db.execute("DROP INDEX IF EXISTS idx_versions_name")
    await db.execute(
        "CREATE INDEX idx_versions_name ON page_versions(page_name COLLATE NOCASE)"
    )
