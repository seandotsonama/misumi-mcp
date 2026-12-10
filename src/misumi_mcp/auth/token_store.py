"""`session-us.json` 的唯一存取點。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from misumi_mcp.api.models import SessionToken
from misumi_mcp.config import SharedState, StateTxn

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredSession:
    """`session-us.json` 的內容。"""

    session_id: SessionToken
    refresh_token_hash: str
    expires_at: datetime
    user_code: str


class SessionTxn(Protocol):
    """`TokenStore.locked` 持鎖期間的交易；寫入即時生效。"""

    # 進入時在鎖內讀到的內容；檔案不存在或無法解析時為 None。
    current: StoredSession | None

    async def save(self, session: StoredSession) -> None:
        """即時寫入；`current` 隨之更新。"""
        ...

    async def delete(self) -> None:
        """即時刪除 `session-us.json`；`current` 變為 None。"""
        ...


class TokenStore:
    """包一個 `SharedState`（`session-us.json` 與 `locks/session-us.lock`）。

    `state` 由 `main` 建立並在結束時關閉。
    """

    def __init__(self, state: SharedState):
        self._state = state

    async def snapshot(self) -> StoredSession | None:
        """單次鎖定呼叫的讀取，不持鎖等待網路。

        另一個行程正在續期（持有 session 鎖）時會等到它寫完，所以讀到的是新的 session。
        """
        return _parse(await self._state.read())

    def locked(self) -> AbstractAsyncContextManager[SessionTxn]:
        """持有 session 鎖跨越 await；進入時在鎖內讀取最新內容。"""
        return self._locked()

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[SessionTxn]:
        async with self._state.locked() as txn:
            yield _Txn(txn)


class _Txn:
    def __init__(self, txn: StateTxn):
        self._txn = txn
        self.current = _parse(txn.data)

    async def save(self, session: StoredSession) -> None:
        await self._txn.write(_to_dict(session))
        self.current = session

    async def delete(self) -> None:
        await self._txn.write(None)
        self.current = None


def _to_dict(session: StoredSession) -> dict[str, str]:
    return {
        "session_id": session.session_id,
        "refresh_token_hash": session.refresh_token_hash,
        "expires_at": session.expires_at.astimezone(timezone.utc).isoformat(),
        "user_code": session.user_code,
    }


def _parse(data: dict[str, Any] | None) -> StoredSession | None:
    if data is None:
        return None
    try:
        session_id = data["session_id"]
        refresh_hash = data["refresh_token_hash"]
        user_code = data["user_code"]
        expires_at = datetime.fromisoformat(str(data["expires_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        _log.warning("session-us.json is missing required fields; treating it as logged out")
        return None
    if not all(isinstance(v, str) and v for v in (session_id, refresh_hash, user_code)):
        _log.warning("session-us.json has invalid fields; treating it as logged out")
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return StoredSession(SessionToken(session_id), refresh_hash, expires_at, user_code)
