"""Small, fixed-lifetime budgets shared by all local workers."""

from __future__ import annotations

from contextlib import contextmanager
import time
import uuid

from .store import ExtensionConflict, scope_values


@contextmanager
def work_slot(store, scope, purpose: str, *, ttl: int, global_limit: int = 4, personal_limit: int = 1,
              resource: str | None = None):
    """Never hold a transaction while yielding, and never replay expired work."""
    owner = uuid.uuid4().hex
    target = owner if resource is None else resource
    values = scope_values(scope)
    with store.connection(write=True) as connection:
        now = time.time()
        connection.execute("DELETE FROM extension_leases WHERE purpose=? AND expires_at<=?", (purpose, now))
        if resource is not None and connection.execute(
            "SELECT 1 FROM extension_leases WHERE purpose=? AND issuer=? AND tenant_id=? AND owner_subject=? AND resource=?",
            (purpose, *values, target),
        ).fetchone():
            raise ExtensionConflict("此扩展正在处理，请等待当前操作结束后核对状态")
        total = connection.execute("SELECT count(*) FROM extension_leases WHERE purpose=?", (purpose,)).fetchone()[0]
        personal = connection.execute(
            "SELECT count(*) FROM extension_leases WHERE purpose=? AND issuer=? AND tenant_id=? AND owner_subject=?",
            (purpose, *values),
        ).fetchone()[0]
        if total >= global_limit or personal >= personal_limit:
            raise ExtensionConflict("此类扩展操作已达到并发上限，请等待当前操作结束")
        connection.execute(
            "INSERT INTO extension_leases(issuer,tenant_id,owner_subject,resource,purpose,lease_id,generation,expires_at) "
            "VALUES(?,?,?,?,?,?,1,?)", (*values, target, purpose, owner, now + ttl),
        )

    def check():
        with store.connection() as connection:
            if not connection.execute(
                "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND purpose=? AND lease_id=? AND expires_at>?", (*values, target, purpose, owner, time.time()),
            ).fetchone():
                raise ExtensionConflict("扩展操作额度租约已失效，请重新发起")

    try:
        yield check
    finally:
        with store.connection(write=True) as connection:
            connection.execute(
                "DELETE FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? AND resource=? AND purpose=? AND lease_id=?",
                (*values, target, purpose, owner),
            )
