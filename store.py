"""Local subscriptions, observation cursors, and durable announcement delivery."""

from __future__ import annotations

import json
import sqlite3
import time


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS subscription (
                uid TEXT NOT NULL, target TEXT NOT NULL,
                live INTEGER NOT NULL, end INTEGER NOT NULL, dynamic INTEGER NOT NULL,
                PRIMARY KEY (uid, target)
            );
            CREATE TABLE IF NOT EXISTS cursor (
                uid TEXT NOT NULL, stream TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (uid, stream)
            );
            CREATE TABLE IF NOT EXISTS creator (
                uid TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS template (
                kind TEXT PRIMARY KEY, settings TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, uid TEXT NOT NULL, target TEXT NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                FOREIGN KEY (uid, target) REFERENCES subscription(uid, target) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS outbox_by_target ON outbox (target, id);
            CREATE TABLE IF NOT EXISTS receipt (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
                status TEXT NOT NULL, at REAL NOT NULL, images INTEGER NOT NULL
            );
        """)

    def close(self):
        self.db.close()

    def subscriptions(self) -> list[dict]:
        rows = self.db.execute("""
            SELECT subscription.*, creator.name, creator.avatar FROM subscription
            LEFT JOIN creator USING (uid) ORDER BY length(subscription.uid), subscription.uid, target
        """)
        return [dict(uid=row["uid"], target=row["target"], live=bool(row["live"]),
                     end=bool(row["end"]), dynamic=bool(row["dynamic"]),
                     name=row["name"] or "", avatar=row["avatar"] or "") for row in rows]

    def has_subscription(self, uid: str, target: str) -> bool:
        return self.db.execute("SELECT 1 FROM subscription WHERE uid=? AND target=?", (uid, target)).fetchone() is not None

    def profile_complete(self, uid: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM creator WHERE uid=? AND name <> '' AND avatar <> ''", (uid,)
        ).fetchone() is not None

    def incomplete_profiles(self) -> list[str]:
        return [row[0] for row in self.db.execute("""
            SELECT DISTINCT subscription.uid FROM subscription LEFT JOIN creator USING (uid)
            WHERE COALESCE(creator.name, '') = '' OR COALESCE(creator.avatar, '') = ''
        """)]

    def remember_profile(self, uid: str, data: dict):
        name = str(data.get("name") or "").strip()
        if name == uid:
            name = ""
        avatar = str(data.get("avatar") or "").strip()
        if not name and not avatar:
            return
        if not self.db.execute("SELECT 1 FROM subscription WHERE uid=? LIMIT 1", (uid,)).fetchone():
            return
        with self.db:
            self.db.execute("""
                INSERT INTO creator VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    name=COALESCE(NULLIF(excluded.name, ''), creator.name),
                    avatar=COALESCE(NULLIF(excluded.avatar, ''), creator.avatar)
                WHERE (excluded.name <> '' AND excluded.name <> creator.name)
                    OR (excluded.avatar <> '' AND excluded.avatar <> creator.avatar)
            """, (uid, name, avatar))

    def _watchers(self, uid: str) -> tuple[bool, bool]:
        row = self.db.execute(
            "SELECT max(live OR end), max(dynamic) FROM subscription WHERE uid=?", (uid,)
        ).fetchone()
        return bool(row[0]), bool(row[1])

    def set_subscription(self, uid: str, target: str, settings: tuple[bool, bool, bool] | None):
        with self.db:
            before = self._watchers(uid)
            if settings is None:
                self.db.execute("DELETE FROM subscription WHERE uid=? AND target=?", (uid, target))
                self.db.execute("""
                    DELETE FROM creator WHERE uid=? AND NOT EXISTS (SELECT 1 FROM subscription WHERE uid=?)
                """, (uid, uid))
            else:
                self.db.execute("""
                    INSERT INTO subscription VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(uid, target) DO UPDATE SET live=excluded.live,
                        end=excluded.end, dynamic=excluded.dynamic
                """, (uid, target, *settings))
                disabled = [(uid, target, kind) for kind, active in zip(("live", "end", "dynamic"), settings)
                            if not active]
                self.db.executemany("DELETE FROM outbox WHERE uid=? AND target=? AND kind=?", disabled)
            after = self._watchers(uid)
            changed = [(uid, kind) for kind, previous, current in zip(("live", "dynamic"), before, after)
                       if previous != current]
            self.db.executemany("DELETE FROM cursor WHERE uid=? AND stream=?", changed)

    def watched_uids(self, stream: str) -> list[str]:
        query = (
            "SELECT DISTINCT uid FROM subscription WHERE live OR end" if stream == "live"
            else "SELECT DISTINCT uid FROM subscription WHERE dynamic"
        )
        return [row[0] for row in self.db.execute(query)]

    def _cursor(self, uid: str, stream: str) -> str | None:
        row = self.db.execute("SELECT value FROM cursor WHERE uid=? AND stream=?", (uid, stream)).fetchone()
        return row[0] if row else None

    def _set_cursor(self, uid: str, stream: str, value: str):
        self.db.execute("""
            INSERT INTO cursor VALUES (?, ?, ?) ON CONFLICT(uid, stream) DO UPDATE SET value=excluded.value
        """, (uid, stream, value))

    def _enqueue(self, uid: str, kind: str, event: dict):
        # kind is an internal constant; do not accept it from a request body.
        column = {"live": "live", "end": "end", "dynamic": "dynamic"}[kind]
        self.db.execute(f"""
            INSERT INTO outbox(uid, target, kind, payload)
            SELECT uid, target, ?, ? FROM subscription WHERE uid=? AND {column}
        """, (kind, json.dumps(event, ensure_ascii=False), uid))

    def observe_live(self, results: dict[str, dict]):
        queued = False
        with self.db:
            for uid, event in results.items():
                active = event.get("active")
                if not isinstance(active, bool) or not self._watchers(uid)[0]:
                    continue
                value = "on" if active else "off"
                previous = self._cursor(uid, "live")
                if previous == value:
                    continue
                self._set_cursor(uid, "live", value)
                if previous is not None:
                    self._enqueue(uid, "live" if active else "end", event)
                    queued = True
        return queued

    def observe_dynamics(self, uid: str, items: list[dict]):
        if not self._watchers(uid)[1]:
            return False
        previous = self._cursor(uid, "dynamic")
        unique = {}
        for item in items:
            item_id = str(item.get("id", ""))
            if 0 < len(item_id) <= 30 and item_id.isascii() and item_id.isdecimal():
                unique.setdefault(int(item_id), item)
        highest = max(unique, default=0)
        if previous is not None and highest <= int(previous):
            return False
        with self.db:
            self._set_cursor(uid, "dynamic", str(highest))
            if previous is not None:
                for item_id in sorted(unique):
                    if item_id > int(previous):
                        self._enqueue(uid, "dynamic", unique[item_id])
        return previous is not None

    def templates(self, defaults: dict) -> dict:
        result = {kind: settings.copy() for kind, settings in defaults.items()}
        for row in self.db.execute("SELECT * FROM template"):
            if row["kind"] in result:
                result[row["kind"]] = json.loads(row["settings"])
        return result

    def set_template(self, kind: str, settings: dict):
        with self.db:
            self.db.execute("""
                INSERT INTO template VALUES (?, ?) ON CONFLICT(kind) DO UPDATE SET settings=excluded.settings
            """, (kind, json.dumps(settings, ensure_ascii=False)))

    def pending(self) -> int:
        return self.db.execute("SELECT count(*) FROM outbox").fetchone()[0]

    def ready(self, now: float) -> list[dict]:
        rows = self.db.execute("""
            SELECT candidate.* FROM outbox AS candidate WHERE candidate.due <= ?
                AND NOT EXISTS (SELECT 1 FROM outbox AS older
                                WHERE older.target=candidate.target AND older.id<candidate.id)
            ORDER BY candidate.id LIMIT 6
        """, (now,))
        return [dict(row) for row in rows]

    def is_pending(self, message_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM outbox WHERE id=?", (message_id,)).fetchone() is not None

    def _record(self, kind: str, target: str, status: str, images: int, now: float):
        self.db.execute("INSERT INTO receipt(kind,target,status,at,images) VALUES (?,?,?,?,?)",
                        (kind, target, status, now, images))
        self.db.execute("DELETE FROM receipt WHERE id NOT IN (SELECT id FROM receipt ORDER BY id DESC LIMIT 20)")

    def finish(self, notice: dict, result: dict, now: float):
        with self.db:
            attempts = notice["attempts"] + 1
            status = result["status"]
            if status == "failed" and attempts < 6:
                due = now + 15 * 2 ** (attempts - 1)
                self.db.execute("UPDATE outbox SET attempts=?, due=? WHERE id=?", (attempts, due, notice["id"]))
                status = "retry"
            else:
                self.db.execute("DELETE FROM outbox WHERE id=?", (notice["id"],))
            self._record(notice["kind"], notice["target"], status, result["images"], now)

    def record_trial(self, kind: str, target: str, result: dict):
        with self.db:
            self._record(kind, target, "test_" + result["status"], result["images"], time.time())

    def recent(self) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "SELECT kind,target,status,at,images FROM receipt ORDER BY id DESC LIMIT 20"
        )]
