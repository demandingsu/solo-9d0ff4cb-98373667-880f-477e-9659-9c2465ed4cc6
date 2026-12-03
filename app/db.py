"""SQLite 连接与表结构。

四张核心表：
- frames        当前单镜头的画格（稳定 ID，调序只改 position；换图改 sha/path）
- orders        补拍单
- order_items  补拍单的每个目标格，含开单时目标原格快照与逐格补拍照
- order_refs    每个目标在开单瞬间的紧邻前/后格快照（边界格记录为 NULL）
"""
from __future__ import annotations

import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id           TEXT PRIMARY KEY,
    position     INTEGER NOT NULL UNIQUE,
    orig_name    TEXT NOT NULL,
    image_path   TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    width        INTEGER NOT NULL DEFAULT 0,
    height       INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    -- 竖屏取景：主体框（像素坐标，可空）、换图后待重新确认、此格之后是否允许换构图
    subject_x      INTEGER,
    subject_y      INTEGER,
    subject_w      INTEGER,
    subject_h      INTEGER,
    subject_stale  INTEGER NOT NULL DEFAULT 0,
    cut_after      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'confirmed')),
    created_at          TEXT NOT NULL,
    confirmed_at        TEXT,
    last_check_at       TEXT,
    last_conflict_json  TEXT
);

CREATE TABLE IF NOT EXISTS order_items (
    id                    TEXT PRIMARY KEY,
    order_id              TEXT NOT NULL
                          REFERENCES orders(id) ON DELETE CASCADE,
    seq                   INTEGER NOT NULL,
    target_frame_id       TEXT NOT NULL,
    target_name           TEXT NOT NULL DEFAULT '',
    target_position       INTEGER NOT NULL,
    target_snapshot_path  TEXT NOT NULL,
    target_sha256         TEXT NOT NULL,
    replacement_path      TEXT,
    replacement_sha256    TEXT,
    replacement_name      TEXT,
    uploaded_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id, seq);

CREATE TABLE IF NOT EXISTS order_refs (
    id             TEXT PRIMARY KEY,
    item_id        TEXT NOT NULL
                   REFERENCES order_items(id) ON DELETE CASCADE,
    role           TEXT NOT NULL CHECK (role IN ('prev', 'next')),
    ref_frame_id   TEXT,
    ref_position   INTEGER,
    snapshot_path  TEXT,
    ref_sha256     TEXT,
    UNIQUE (item_id, role)
);
CREATE INDEX IF NOT EXISTS idx_order_refs_item ON order_refs(item_id);

-- 竖屏取景：全镜头共用一组裁窗像素尺寸（单行 id=1）
CREATE TABLE IF NOT EXISTS portrait_settings (
    id                       INTEGER PRIMARY KEY CHECK (id = 1),
    crop_w                   INTEGER NOT NULL,
    crop_h                   INTEGER NOT NULL,
    updated_at               TEXT NOT NULL,
    last_attempt_at          TEXT,
    last_attempt_fingerprint TEXT,
    last_conflict_json       TEXT
);

-- 竖屏取景的成功排布结果；page 只认最新一条，并用 fingerprint 判断是否过期
CREATE TABLE IF NOT EXISTS portrait_plans (
    id            TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    crop_w        INTEGER NOT NULL,
    crop_h        INTEGER NOT NULL,
    fingerprint   TEXT NOT NULL,
    cut_count     INTEGER NOT NULL,
    segments_json TEXT NOT NULL
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(str(current_app.config["DB_PATH"]))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        try:
            db.close()
        except sqlite3.Error:
            pass


def init_db() -> None:
    db = get_db()
    db.executescript(SCHEMA)
    _migrate_columns(db)
    db.commit()


def _migrate_columns(db: sqlite3.Connection) -> None:
    """为旧数据目录补齐新增列（CREATE TABLE IF NOT EXISTS 不会改已有表）。"""
    existing = {row["name"] for row in db.execute("PRAGMA table_info(frames)")}
    additions = {
        "subject_x": "INTEGER",
        "subject_y": "INTEGER",
        "subject_w": "INTEGER",
        "subject_h": "INTEGER",
        "subject_stale": "INTEGER NOT NULL DEFAULT 0",
        "cut_after": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, decl in additions.items():
        if name not in existing:
            db.execute(f"ALTER TABLE frames ADD COLUMN {name} {decl}")
