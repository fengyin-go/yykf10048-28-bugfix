"""Durable module records; a write transaction holds its snapshot through validation.

跨模块交接（例如租约撤回把事项交付给死信队列）必须和来源模块的写操作落在
同一个事务里，否则写入对方快照的改动会在提交时被静默丢弃。`edit()` 因此
同时持有所有被读到的模块快照，提交时逐个回写；未改动的模块照常落盘。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module, *related):
        """打开一个覆盖 module 及其交接对象的写事务。

        所有参与模块的快照在事务开始时一次读出，`rows()` 返回同一份可变
        列表，提交时统一回写。这样来源模块和交接对象要么一起成功，要么
        一起不落盘，不会只留下半截交接。
        """
        names = [module, *[name for name in related if name != module]]
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshots = {name: self.read(db, name) for name in names}
            token = self.active.set((db, snapshots))
            try:
                yield
                for name, records in snapshots.items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), name),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, snapshots = active
            if module not in snapshots:
                # 事务中才读到的模块也纳入本次提交，避免交接对象被遗忘。
                snapshots[module] = self.read(db, module)
            return snapshots[module]
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
