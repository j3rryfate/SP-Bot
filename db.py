"""Lightweight SQLite database layer for users, payments, cached tracks, and logs."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA temp_store=FILE;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at INTEGER,
                expires_at INTEGER,
                is_banned INTEGER NOT NULL DEFAULT 0,
                ban_reason TEXT,
                expired_notified INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                file_id TEXT NOT NULL,
                file_type TEXT NOT NULL DEFAULT 'photo',
                caption TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                duration_str TEXT,
                created_at INTEGER NOT NULL,
                reviewed_at INTEGER,
                reviewed_by INTEGER
            );

            CREATE TABLE IF NOT EXISTS tracks (
                spotify_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT,
                duration_sec INTEGER,
                file_id TEXT NOT NULL,
                db_msg_id INTEGER,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                spotify_id TEXT NOT NULL,
                from_cache INTEGER NOT NULL DEFAULT 0,
                downloaded_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
            CREATE INDEX IF NOT EXISTS idx_users_expires ON users(expires_at);
            CREATE INDEX IF NOT EXISTS idx_downloads_user ON downloads(user_id);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- User Helpers ----------

    def upsert_user_profile(
        self, user_id: int, username: Optional[str], first_name: Optional[str]
    ) -> None:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user_id, username, first_name, now),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE users
                    SET username = ?, first_name = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (username, first_name, now, user_id),
                )
            self._conn.commit()

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def is_user_banned(self, user_id: int) -> Tuple[bool, Optional[str]]:
        user = self.get_user(user_id)
        if not user:
            return False, None
        return bool(user["is_banned"]), user.get("ban_reason")

    def get_access_status(self, user_id: int, admin_ids: frozenset[int]) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Return one of: 'admin', 'active', 'banned', 'expired', 'none'."""
        if user_id in admin_ids:
            return "admin", self.get_user(user_id)
        user = self.get_user(user_id)
        if not user:
            return "none", None
        if user["is_banned"]:
            return "banned", user
        expires_at = user.get("expires_at")
        if not expires_at:
            return "none", user
        now = int(time.time())
        if now >= int(expires_at):
            return "expired", user
        return "active", user

    def grant_membership(self, user_id: int, duration_sec: int) -> Tuple[int, int]:
        """
        Grant or extend membership.
        - If currently active (expires_at > now), extends from existing expires_at.
        - Otherwise starts from exact current time (now).
        Returns (joined_at, new_expires_at).
        """
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT joined_at, expires_at FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                joined_at = now
                new_expires = now + duration_sec
                self._conn.execute(
                    """
                    INSERT INTO users (user_id, joined_at, expires_at, is_banned, ban_reason, expired_notified, updated_at)
                    VALUES (?, ?, ?, 0, NULL, 0, ?)
                    """,
                    (user_id, joined_at, new_expires, now),
                )
            else:
                current_exp = row["expires_at"]
                if current_exp and int(current_exp) > now:
                    joined_at = int(row["joined_at"] or now)
                    new_expires = int(current_exp) + duration_sec
                else:
                    joined_at = now
                    new_expires = now + duration_sec
                self._conn.execute(
                    """
                    UPDATE users
                    SET joined_at = ?, expires_at = ?, expired_notified = 0, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (joined_at, new_expires, now, user_id),
                )
            self._conn.commit()
            return joined_at, new_expires

    def kick_user(self, user_id: int) -> bool:
        """Immediately expire user access without banning them (they can re-apply)."""
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                """
                UPDATE users
                SET expires_at = ?, expired_notified = 1, updated_at = ?
                WHERE user_id = ?
                """,
                (now, now, user_id),
            )
            self._conn.commit()
            return True

    def ban_user(self, user_id: int, reason: Optional[str] = None) -> None:
        """Permanently ban user (blocks usage and payment slips)."""
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO users (user_id, is_banned, ban_reason, expires_at, expired_notified, updated_at)
                    VALUES (?, 1, ?, ?, 1, ?)
                    """,
                    (user_id, reason, now, now),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE users
                    SET is_banned = 1, ban_reason = ?, expires_at = ?, expired_notified = 1, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (reason, now, now, user_id),
                )
            self._conn.commit()

    def unban_user(self, user_id: int) -> bool:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                """
                UPDATE users
                SET is_banned = 0, ban_reason = NULL, updated_at = ?
                WHERE user_id = ?
                """,
                (now, user_id),
            )
            self._conn.commit()
            return True

    def get_newly_expired_users(self) -> List[Dict[str, Any]]:
        """Fetch expired users who haven't been notified yet."""
        now = int(time.time())
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM users
                WHERE is_banned = 0
                  AND expires_at IS NOT NULL
                  AND expires_at <= ?
                  AND expired_notified = 0
                """,
                (now,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_expired_notified(self, user_id: int) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE users SET expired_notified = 1, updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
            self._conn.commit()

    def list_users_summary(self, limit: int = 30) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
        now = int(time.time())
        with self._lock:
            active = self._conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_banned = 0 AND expires_at IS NOT NULL AND expires_at > ?",
                (now,),
            ).fetchone()[0]
            expired = self._conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_banned = 0 AND expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            ).fetchone()[0]
            banned = self._conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_banned = 1"
            ).fetchone()[0]
            total = self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

            rows = self._conn.execute(
                """
                SELECT * FROM users
                ORDER BY
                    is_banned ASC,
                    CASE WHEN expires_at IS NOT NULL AND expires_at > ? THEN 0 ELSE 1 END ASC,
                    expires_at DESC,
                    updated_at DESC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            return (
                {"total": total, "active": active, "expired": expired, "banned": banned},
                [dict(r) for r in rows],
            )

    # ---------- Payments ----------

    def create_payment(
        self,
        user_id: int,
        username: Optional[str],
        first_name: Optional[str],
        file_id: str,
        file_type: str,
        caption: Optional[str],
    ) -> int:
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO payments (user_id, username, first_name, file_id, file_type, caption, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (user_id, username, first_name, file_id, file_type, caption, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_payment(self, payment_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_pending_payments(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM payments WHERE status = 'pending' ORDER BY created_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_recent_pending_payment(self, user_id: int, window_sec: int = 300) -> bool:
        cutoff = int(time.time()) - window_sec
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) FROM payments
                WHERE user_id = ? AND status = 'pending' AND created_at >= ?
                """,
                (user_id, cutoff),
            ).fetchone()
            return bool(row and row[0] > 0)

    def review_payment(
        self,
        payment_id: int,
        status: str,
        reviewed_by: int,
        duration_str: Optional[str] = None,
    ) -> bool:
        """Atomically transition a pending payment to 'approved' or 'rejected'."""
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE payments
                SET status = ?, duration_str = ?, reviewed_at = ?, reviewed_by = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, duration_str, now, reviewed_by, payment_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def count_user_payments(self, user_id: int) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM payments WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
            )

    # ---------- Track Cache & Download Logs ----------

    def get_cached_track(self, spotify_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracks WHERE spotify_id = ?", (spotify_id,)
            ).fetchone()
            return dict(row) if row else None

    def save_cached_track(
        self,
        spotify_id: str,
        title: str,
        artist: str,
        album: Optional[str],
        duration_sec: Optional[int],
        file_id: str,
        db_msg_id: Optional[int],
    ) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tracks (spotify_id, title, artist, album, duration_sec, file_id, db_msg_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(spotify_id) DO UPDATE SET
                    file_id = excluded.file_id,
                    db_msg_id = excluded.db_msg_id,
                    created_at = excluded.created_at
                """,
                (spotify_id, title, artist, album, duration_sec, file_id, db_msg_id, now),
            )
            self._conn.commit()

    def delete_cached_track(self, spotify_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM tracks WHERE spotify_id = ?", (spotify_id,))
            self._conn.commit()

    def log_download(self, user_id: int, spotify_id: str, from_cache: bool) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO downloads (user_id, spotify_id, from_cache, downloaded_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, spotify_id, 1 if from_cache else 0, now),
            )
            self._conn.commit()

    def count_user_downloads(self, user_id: int) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM downloads WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
            )

    def get_stats(self) -> Dict[str, int]:
        now = int(time.time())
        with self._lock:
            return {
                "users_total": self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "users_active": self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE is_banned = 0 AND expires_at IS NOT NULL AND expires_at > ?",
                    (now,),
                ).fetchone()[0],
                "users_expired": self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE is_banned = 0 AND expires_at IS NOT NULL AND expires_at <= ?",
                    (now,),
                ).fetchone()[0],
                "users_banned": self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE is_banned = 1"
                ).fetchone()[0],
                "payments_pending": self._conn.execute(
                    "SELECT COUNT(*) FROM payments WHERE status = 'pending'"
                ).fetchone()[0],
                "tracks_cached": self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],
                "downloads_total": self._conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0],
            }
