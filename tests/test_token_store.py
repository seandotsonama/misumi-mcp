"""TokenStore：session-us.json 的唯一存取點，涵蓋鎖內讀寫、寫入失敗時保留原檔，以及跨行程的可見性。"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

import pytest

from fakes import make_token_store
from fakes.auth_children import save_session_child
from fakes.processes import Child
from misumi_mcp.auth.token_store import StoredSession
from misumi_mcp.config import StateBusy

WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="an open handle makes os.replace fail only on Windows",
)

FIRST_FIELDS = {
    "session_id": "FIXTURE-SESSION-STORE-FIRST",
    "refresh_token_hash": "FIXTURE-REFRESH-STORE-FIRST",
    "expires_at": datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc),
    "user_code": "FIXUSRA",
}
SECOND_FIELDS = {
    "session_id": "FIXTURE-SESSION-STORE-SECOND",
    "refresh_token_hash": "FIXTURE-REFRESH-STORE-SECOND",
    "expires_at": datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc),
    "user_code": "FIXUSRB",
}


@pytest.mark.case("T-62")
@pytest.mark.asyncio
async def test_saved_session_reads_back_identically_inside_and_outside_the_lock(built, settings):
    store = make_token_store(built, settings)
    saved = StoredSession(**FIRST_FIELDS)

    async with store.locked() as txn:
        await txn.save(saved)
        assert txn.current == saved, "the lock did not show the session it had just saved"

    assert await store.snapshot() == saved, "a later read returned different content"


@pytest.mark.case("T-62")
@WINDOWS_ONLY
@pytest.mark.asyncio
async def test_failed_save_leaves_the_previous_session_file_byte_for_byte(built, settings):
    store = make_token_store(built, settings)
    original = StoredSession(**FIRST_FIELDS)
    async with store.locked() as txn:
        await txn.save(original)
    before = settings.session_path.read_bytes()

    # 另一個程式開著狀態檔時，Windows 上的 os.replace 會失敗；有限重試之後寫入必須放棄。
    holder = settings.session_path.open("rb")
    try:
        with pytest.raises(StateBusy):
            async with store.locked() as txn:
                await txn.save(StoredSession(**SECOND_FIELDS))
    finally:
        holder.close()

    assert settings.session_path.read_bytes() == before, "the failed save altered the session file"
    assert await store.snapshot() == original, "the previous session is no longer readable"


@pytest.mark.case("T-62")
@pytest.mark.asyncio
async def test_deleted_session_reads_as_absent_for_every_reader(built, settings):
    store = make_token_store(built, settings)
    async with store.locked() as txn:
        await txn.save(StoredSession(**FIRST_FIELDS))

    async with store.locked() as txn:
        await txn.delete()

    assert await store.snapshot() is None, "the deleted session is still readable"
    assert await make_token_store(built, settings).snapshot() is None, (
        "a separate store on the same data dir still sees the deleted session"
    )


@pytest.mark.case("T-62")
@pytest.mark.asyncio
async def test_locked_read_shows_the_latest_write_made_by_another_process(built, settings):
    store = make_token_store(built, settings)
    async with store.locked() as txn:
        await txn.save(StoredSession(**FIRST_FIELDS))

    worker = Child(save_session_child, settings.data_dir, dict(SECOND_FIELDS)).start()
    assert await worker.result() == "saved"

    expected = StoredSession(**SECOND_FIELDS)
    async with store.locked() as txn:
        assert txn.current == expected, "the lock showed a stale session written by another process"
    assert await store.snapshot() == expected
