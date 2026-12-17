"""Lightweight cross-node notification bus backed by PostgreSQL LISTEN/NOTIFY and in-process fanout."""

from __future__ import annotations

from collections import defaultdict
from contextlib import suppress
import json
import logging
import threading
import time
from typing import Any, Callable

from .db_backend import _import_psycopg, is_postgres_url, normalize_postgres_url
from .persistence import database_path, open_database

logger = logging.getLogger(__name__)

CHANNEL_RUN_EVENTS = "tc_studio_run_events"
CHANNEL_RUN_COMMANDS = "tc_studio_run_commands"
CHANNEL_BATCH_EVENTS = "tc_studio_batch_events"
_ALLOWED_CHANNELS = frozenset({
    CHANNEL_RUN_EVENTS,
    CHANNEL_RUN_COMMANDS,
    CHANNEL_BATCH_EVENTS,
})
_MAX_NOTIFY_BYTES = 7500


def _normalize_target(db_path: str | None) -> str:
    return database_path(db_path)


def _compact_notify_payload(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) <= _MAX_NOTIFY_BYTES:
        return encoded
    slim = {
        key: payload[key]
        for key in ("run_id", "task_id", "seq", "cmd", "terminal", "status")
        if key in payload
    }
    return json.dumps(slim, ensure_ascii=False, separators=(",", ":"))


class DbNotificationHub:
    """In-process + PostgreSQL LISTEN/NOTIFY subscriber hub scoped to one DB target."""

    def __init__(self, target: str) -> None:
        self.target = _normalize_target(target)
        self._is_pg = is_postgres_url(self.target)
        self._lock = threading.RLock()
        self._subscribers: dict[str, dict[str, list[Callable[[dict[str, Any]], None]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        self._listener_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._pg_listen_conn: Any | None = None

    def _ensure_pg_listener_locked(self) -> None:
        if not self._is_pg or self._stop_event.is_set():
            return
        if self._listener_thread is not None and self._listener_thread.is_alive():
            return
        thread = threading.Thread(
            target=self._pg_listen_loop,
            name=f"db-notify-listener-{abs(hash(self.target)) % 100000}",
            daemon=True,
        )
        self._listener_thread = thread
        thread.start()

    def _pg_listen_loop(self) -> None:
        dsn = normalize_postgres_url(self.target)
        backoff = 0.5
        psycopg = _import_psycopg()
        while not self._stop_event.is_set():
            conn = None
            try:
                conn = psycopg.connect(dsn, autocommit=True)
                with self._lock:
                    self._pg_listen_conn = conn
                for ch in sorted(_ALLOWED_CHANNELS):
                    conn.execute(f"LISTEN {ch}")
                backoff = 0.5
                while not self._stop_event.is_set():
                    for notify in conn.notifies(timeout=2.0):
                        if self._stop_event.is_set():
                            break
                        ch = str(getattr(notify, "channel", "") or "")
                        raw_payload = str(getattr(notify, "payload", "") or "")
                        if not ch or ch not in _ALLOWED_CHANNELS:
                            continue
                        try:
                            parsed = json.loads(raw_payload) if raw_payload else {}
                        except json.JSONDecodeError:
                            parsed = {}
                        if isinstance(parsed, dict):
                            self.dispatch_local(ch, parsed)
            except Exception as exc:
                if not self._stop_event.is_set():
                    logger.debug("PostgreSQL LISTEN reconnect scheduled: %s", exc)
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 5.0)
            finally:
                with self._lock:
                    if self._pg_listen_conn is conn:
                        self._pg_listen_conn = None
                if conn is not None:
                    with suppress(Exception):
                        conn.close()

    def subscribe(
        self,
        channel: str,
        key: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], None]:
        if channel not in _ALLOWED_CHANNELS:
            raise ValueError(f"Unsupported notification channel: {channel!r}")
        clean_key = str(key or "*")
        with self._lock:
            self._subscribers[channel][clean_key].append(callback)
            self._ensure_pg_listener_locked()

        removed = False

        def _unsubscribe() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            with self._lock:
                listeners = self._subscribers.get(channel, {}).get(clean_key)
                if listeners and callback in listeners:
                    listeners.remove(callback)
                if listeners is not None and not listeners:
                    self._subscribers[channel].pop(clean_key, None)

        return _unsubscribe

    def dispatch_local(self, channel: str, payload: dict[str, Any]) -> None:
        if channel not in _ALLOWED_CHANNELS:
            return
        route_key = str(payload.get("run_id") or payload.get("task_id") or "")
        with self._lock:
            ch_map = self._subscribers.get(channel)
            if not ch_map:
                return
            callbacks: list[Callable[[dict[str, Any]], None]] = []
            if route_key and route_key in ch_map:
                callbacks.extend(ch_map[route_key])
            if "*" in ch_map:
                callbacks.extend(ch_map["*"])

        for cb in callbacks:
            with suppress(Exception):
                cb(payload)

    def close(self) -> None:
        self._stop_event.set()
        with self._lock:
            conn = self._pg_listen_conn
            self._pg_listen_conn = None
            self._subscribers.clear()
        if conn is not None:
            with suppress(Exception):
                conn.close()


_hubs_lock = threading.RLock()
_hubs: dict[str, DbNotificationHub] = {}


def get_notification_hub(db_path: str | None = None) -> DbNotificationHub:
    target = _normalize_target(db_path)
    with _hubs_lock:
        hub = _hubs.get(target)
        if hub is None:
            hub = DbNotificationHub(target)
            _hubs[target] = hub
        return hub


def publish_notification(
    db_path: str | None,
    channel: str,
    payload: dict[str, Any],
) -> None:
    """Broadcast payload to local listeners and via PG NOTIFY when backed by PostgreSQL."""
    if channel not in _ALLOWED_CHANNELS:
        raise ValueError(f"Unsupported notification channel: {channel!r}")
    target = _normalize_target(db_path)
    get_notification_hub(target).dispatch_local(channel, payload)

    if is_postgres_url(target):
        encoded = _compact_notify_payload(payload)
        try:
            connection = open_database(target)
            try:
                connection.execute("SELECT pg_notify(?, ?)", (channel, encoded))
                if getattr(connection, "in_transaction", False):
                    connection.commit()
            finally:
                connection.close()
        except Exception as exc:
            logger.debug("pg_notify failed on %s: %s", channel, exc)


def close_all_notification_hubs() -> None:
    with _hubs_lock:
        hubs = list(_hubs.values())
        _hubs.clear()
    for hub in hubs:
        hub.close()
