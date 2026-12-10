"""登入狀態的唯一擁有者：登入、保存、續期，提供有效的 session 與使用者代碼。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Protocol, TypeVar

from misumi_mcp.api.client import HttpClient
from misumi_mcp.api.errors import (
    ApiError,
    AuthRejected,
    Blocked,
    MisumiMcpError,
    RateLimited,
    UpstreamError,
)
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import SessionToken
from misumi_mcp.api.parsing import DEFAULT_SESSION_SECONDS
from misumi_mcp.auth.terms import TermId, TermsStore
from misumi_mcp.auth.token_store import SessionTxn, StoredSession, TokenStore
from misumi_mcp.config import Clock, Settings, StateBusy, register_redaction

_log = logging.getLogger(__name__)

T = TypeVar("T")

# 距離到期不到這麼多秒時，使用前先續期。
REFRESH_MARGIN_SECONDS = 300
# `auth/login` 對帳密錯誤回的錯誤碼。
_INVALID_CREDENTIAL_CODES = frozenset({"API001100", "API000100"})


class NotLoggedIn(MisumiMcpError):
    """沒有登入，或登入無法續期；需要真人重新登入。"""

    def __init__(self, message: str = "not logged in"):
        super().__init__(message)


class LoginPageUnavailable(MisumiMcpError):
    """本機登入頁無法啟動（例如指定的埠被占用）。"""


@dataclass(frozen=True)
class ValidSession:
    """一個仍然有效的 session。只由 `AuthSession` 建立：使用者代碼只來自有效的登入。"""

    token: SessionToken
    user_code: str
    expires_at: datetime


@dataclass(frozen=True)
class LoggedIn:
    """登入成功；`user_code` 是同一次請求中 `auth/check` 的結果。"""

    user_code: str


@dataclass(frozen=True)
class InvalidCredentials:
    """MISUMI 回應帳號或密碼錯誤。"""


@dataclass(frozen=True)
class Failed:
    """登入沒有完成（連線失敗、被封鎖、MISUMI 回報其他錯誤）；`reason` 可直接顯示給真人。"""

    reason: str


LoginOutcome = LoggedIn | InvalidCredentials | Failed


class LoginState(str, Enum):
    """`AuthSession.status` 的判斷結果。"""

    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    # 已過期，續期沒有完成（連線失敗、逾時、限速或封鎖冷卻）；session-us.json 保留。
    EXPIRED_UNCONFIRMED = "expired_unconfirmed"


@dataclass(frozen=True)
class LoginStatus:
    state: LoginState
    expires_at: datetime | None
    accepted_terms: frozenset[TermId]
    missing_terms: frozenset[TermId]
    # 已同意的條款與同意時間（登入頁用來標示日期）。
    accepted_at: dict[TermId, datetime] = field(default_factory=dict)

    @property
    def logged_in(self) -> bool:
        return self.state is LoginState.LOGGED_IN


class LoginPage(Protocol):
    """本機登入頁；由 `web` 實作、`main` 注入，讓 `login` 工具不必 import `web`。"""

    async def ensure_started(self) -> str:
        """回傳登入頁網址；已啟動就回同一個網址。"""
        ...


class AuthSession:
    """登入狀態的唯一擁有者。"""

    def __init__(
        self,
        api: MisumiApi,
        store: TokenStore,
        terms: TermsStore,
        http: HttpClient,
        settings: Settings,
        clock: Clock,
    ):
        self._api = api
        self._store = store
        self._terms = terms
        self._http = http
        self._restore_timeout = settings.restore_timeout_seconds
        self._clock = clock
        self._renewal: asyncio.Task[ValidSession | None] | None = None
        self._restore_task: asyncio.Task[None] | None = None

    # -- 登入、登出與狀態 -----------------------------------------------------------

    async def login(self, login_id: str, password: str) -> LoginOutcome:
        """把帳密轉送給 MISUMI 一次；兩個請求都成功才保存 session。

        密碼只存在這次呼叫的區域變數，不寫入任何地方。
        """
        try:
            grant = await self._api.auth_login(login_id, password)
            register_redaction(grant.session_id, grant.refresh_token_hash)
            user_code = await self._api.auth_check(grant.session_id)
            register_redaction(user_code)
            session = StoredSession(
                grant.session_id,
                grant.refresh_token_hash,
                self._clock.now() + timedelta(seconds=grant.expires_in or DEFAULT_SESSION_SECONDS),
                user_code,
            )
            async with self._store.locked() as txn:
                await txn.save(session)
        except ApiError as exc:
            if exc.code in _INVALID_CREDENTIAL_CODES:
                _log.info("Login rejected: invalid credentials")
                return InvalidCredentials()
            _log.warning("Login failed: MISUMI reported error %s", exc.code)
            return Failed(f"MISUMI 回報錯誤 {exc.code}：{exc.message}")
        except AuthRejected:
            _log.warning("Login failed: MISUMI rejected the new session")
            return Failed("MISUMI 沒有接受剛取得的登入，請稍後再試。")
        except (MisumiMcpError, StateBusy) as exc:
            _log.warning("Login failed: %s", exc)
            return Failed(str(exc))
        _log.info("Login succeeded")
        return LoggedIn(user_code)

    async def logout(self) -> None:
        """刪除本機保存的登入並通知 MISUMI；通知失敗只記 log，本機登入照樣清除。"""
        async with self._store.locked() as txn:
            stored = txn.current
            if stored is not None:
                await txn.delete()
        if stored is None:
            return
        try:
            await self._api.auth_logout(stored.session_id)
        except (MisumiMcpError, StateBusy) as exc:
            _log.warning("Could not notify MISUMI of the logout: %s", exc)
        _log.info("Logged out")

    async def status(self) -> LoginStatus:
        """目前的登入與條款狀態；與需要登入的工具用同一條判斷。

        距離到期還有 `REFRESH_MARGIN_SECONDS` 秒以上只讀本機檔案；否則經與 `valid_session`
        同一個續期 task 續期（不等背景的 restore）。續期沒有完成（連線失敗、逾時、限速、封鎖，
        或 200 的本文無法辨識）時不 raise，改以重讀的 session 判斷：還沒到期是 `LOGGED_IN`，已過期是
        `EXPIRED_UNCONFIRMED`。`StateBusy`、`OSError` 照舊往外傳。
        """
        stored = await self._store.snapshot()
        if stored is None:
            return await self._login_status(LoginState.LOGGED_OUT, None, None)
        if self._seconds_left(stored) >= REFRESH_MARGIN_SECONDS:
            return await self._login_status(
                LoginState.LOGGED_IN, stored.user_code, stored.expires_at
            )
        try:
            renewed = await self._renew(stored.session_id, force=False)
        except (UpstreamError, RateLimited, Blocked):
            # 續期可能已部分完成（refresh 成功而 check 失敗時，新的 token 與到期時間已寫回），
            # 所以以重讀的 session 為準。
            reread = await self._store.snapshot()
            if reread is None:
                return await self._login_status(LoginState.LOGGED_OUT, None, None)
            state = (
                LoginState.LOGGED_IN
                if self._seconds_left(reread) > 0
                else LoginState.EXPIRED_UNCONFIRMED
            )
            return await self._login_status(state, reread.user_code, reread.expires_at)
        if renewed is None:
            return await self._login_status(LoginState.LOGGED_OUT, None, None)
        return await self._login_status(LoginState.LOGGED_IN, renewed.user_code, renewed.expires_at)

    async def has_stored_session(self) -> bool:
        """本機是否保存了 session；不連線、不續期、不等 restore。

        只回答「這個呼叫要不要以登入身分進行」，不代表登入仍有效：有效性與續期交給
        `with_session`。
        """
        return await self._store.snapshot() is not None

    async def _login_status(
        self, state: LoginState, user_code: str | None, expires_at: datetime | None
    ) -> LoginStatus:
        """組出 `LoginStatus`；條款依該 session 的使用者代碼讀取，登出時是空集合。"""
        if user_code is None:
            return LoginStatus(state, None, frozenset(), frozenset(TermId))
        dates = dict(await self._terms.accepted_at(user_code))
        accepted = frozenset(dates)
        return LoginStatus(state, expires_at, accepted, frozenset(TermId) - accepted, dates)

    async def close(self) -> None:
        """結束前等進行中的續期做完。

        refresh 成功的那一刻舊的 refresh hash 就已失效，續期若在寫回之前被中止，輪替後的 hash
        會遺失。續期有自己的逾時上限，所以這裡的等待是有界的。背景的 restore 不需要等，直接
        放棄；它正在等待的續期由續期 task 自己做完。
        """
        restore, self._restore_task = self._restore_task, None
        if restore is not None and not restore.done():
            restore.cancel()
            await asyncio.wait({restore})
        renewal = self._renewal
        if renewal is not None and not renewal.done():
            await asyncio.wait({renewal})

    # -- 取得有效的 session ----------------------------------------------------------

    async def valid_session(self) -> ValidSession | None:
        """目前有效的 session；沒有登入或續期被 MISUMI 拒絕時回 None。

        距離到期不到 `REFRESH_MARGIN_SECONDS` 秒時先續期。續期遇到網路錯誤時
        raise `UpstreamError`，保存的登入不動。
        """
        await self._after_restore()
        stored = await self._store.snapshot()
        if stored is None:
            return None
        if self._seconds_left(stored) >= REFRESH_MARGIN_SECONDS:
            return self._valid(stored)
        return await self._renew(stored.session_id, force=False)

    async def require_session(self) -> ValidSession:
        """同 `valid_session`，沒有登入或續期失敗時 raise `NotLoggedIn`。"""
        session = await self.valid_session()
        if session is None:
            raise NotLoggedIn()
        return session

    async def with_session(self, op: Callable[[ValidSession], Awaitable[T]]) -> T:
        """用目前的 session 執行 `op`。

        `op` raise `AuthRejected` 時，以被拒絕的 token 為條件續期一次（別人已經續期就直接用
        新的），再重試 `op` 一次。續期失敗或第二次仍被拒絕時 raise `NotLoggedIn`。
        """
        session = await self.require_session()
        try:
            return await op(session)
        except AuthRejected:
            _log.info("The session was rejected; renewing once")
        renewed = await self._renew(session.token, force=True)
        if renewed is None:
            raise NotLoggedIn()
        try:
            return await op(renewed)
        except AuthRejected:
            raise NotLoggedIn("MISUMI rejected the session again after renewal") from None

    # -- 啟動時的 restore -------------------------------------------------------------

    def start_restore(self) -> None:
        """在背景確認保存的登入，不阻塞啟動；需要在執行中的 event loop 內呼叫。

        上限是 `restore_timeout_seconds`。網路錯誤或逾時保留檔案，視為「已登入、尚未確認」，
        之後第一次使用時再確認；MISUMI 拒絕時走與 `with_session` 相同的續期路徑。
        """
        if self._restore_task is None:
            self._restore_task = asyncio.create_task(self._restore())

    async def _restore(self) -> None:
        try:
            await asyncio.wait_for(self._restore_stored(), timeout=self._restore_timeout)
        except asyncio.TimeoutError:
            _log.warning("Session restore timed out; keeping the stored session")
        except (MisumiMcpError, StateBusy) as exc:
            _log.warning("Session restore could not confirm the stored session: %s", exc)

    async def _restore_stored(self) -> None:
        stored = await self._store.snapshot()
        if stored is None:
            return
        register_redaction(stored.session_id, stored.refresh_token_hash, stored.user_code)
        try:
            await self._api.auth_check(stored.session_id)
        except AuthRejected:
            _log.info("The stored session was rejected; renewing it")
            await self._renew(stored.session_id, force=True)
            return
        _log.info("The stored session is still valid")

    async def _after_restore(self) -> None:
        """restore 進行中時，需要登入的動作最多等到它結束（restore 自己有上限）。"""
        task = self._restore_task
        if task is not None and not task.done():
            await asyncio.wait({task})

    # -- 續期 --------------------------------------------------------------------------

    async def _renew(self, stale_token: SessionToken, *, force: bool) -> ValidSession | None:
        """續期，行程內單一飛行；`stale_token` 是觸發續期的那個 token。

        續期由 `AuthSession` 擁有的 task 執行，呼叫者以 `shield` 等待：refresh 成功的那一刻
        舊的 refresh hash 就已失效，呼叫者被取消時 task 仍要做完並寫回，否則共用資料目錄的
        所有行程都會被登出。
        """
        while True:
            task = self._renewal
            joined = task is not None and not task.done()
            if task is None or task.done():
                task = asyncio.create_task(self._renew_in_task(stale_token, force))
                task.add_done_callback(self._renewal_finished)
                self._renewal = task
            result = await asyncio.shield(task)
            # 加入的是別人的 task，而它的結果恰好還是被拒絕的 token 時，自己再續期一次。
            if not joined or not force or result is None or result.token != stale_token:
                return result

    def _renewal_finished(self, task: asyncio.Task[ValidSession | None]) -> None:
        if self._renewal is task:
            self._renewal = None
        if not task.cancelled() and task.exception() is not None:
            _log.warning("Session renewal failed: %s", task.exception())

    async def _renew_in_task(self, stale_token: SessionToken, force: bool) -> ValidSession | None:
        # 續期不屬於呼叫者的 CAD 期限：只受自己的 http_total_timeout_seconds 限制。
        with self._http.without_deadline():
            async with self._store.locked() as txn:
                current = txn.current
                if current is None:
                    return None
                if self._renewed_elsewhere(current, stale_token, force):
                    return self._valid(current)
                return await self._refresh_locked(txn, current)

    async def _refresh_locked(self, txn: SessionTxn, current: StoredSession) -> ValidSession | None:
        """持有 session 鎖時續期：auth_refresh、auth_check、寫回。"""
        # 效期從送出請求前的時刻算起，所以到期時間不會晚於 MISUMI 的計算
        now = self._clock.now()
        try:
            grant = await self._api.auth_refresh(current.refresh_token_hash, now=now)
        except AuthRejected:
            await self._clear_rejected(txn)
            return None
        register_redaction(grant.session_id, grant.refresh_token_hash)
        # 續期回應的 expires_in 一定是剩餘秒數的整數（沒有可用的效期時由 parse_refresh_grant 補預設值）
        expires_at = now + timedelta(seconds=grant.expires_in)
        try:
            user_code = await self._api.auth_check(grant.session_id)
        except AuthRejected:
            await self._clear_rejected(txn)
            return None
        except BaseException:
            # refresh 已經讓舊的 hash 失效；確認失敗（網路錯誤、被取消）時也要把新的 token
            # 寫回，否則所有行程都被登出。使用者代碼沿用同一帳號的舊值。
            await txn.save(
                StoredSession(
                    grant.session_id, grant.refresh_token_hash, expires_at, current.user_code
                )
            )
            # 已確認與未經確認的續期，status() 都是 LOGGED_IN；只有這行 log 能分辨兩者
            _log.warning(
                "Session renewed but not confirmed; the rotated session was saved unconfirmed"
            )
            raise
        register_redaction(user_code)
        renewed = StoredSession(grant.session_id, grant.refresh_token_hash, expires_at, user_code)
        await txn.save(renewed)
        _log.info("Session renewed")
        return self._valid(renewed)

    def _renewed_elsewhere(
        self, current: StoredSession, stale_token: SessionToken, force: bool
    ) -> bool:
        """鎖內重讀的 token 已經不是觸發續期的那個（別人已續期），或不需要再續。"""
        if current.session_id != stale_token:
            return True
        return not force and self._seconds_left(current) >= REFRESH_MARGIN_SECONDS

    @staticmethod
    async def _clear_rejected(txn: SessionTxn) -> None:
        """只有 MISUMI 明確拒絕時才刪除 session-us.json。"""
        await txn.delete()
        _log.warning("MISUMI rejected the session renewal; the stored login was cleared")

    # -- 小工具 ----------------------------------------------------------------------

    def _seconds_left(self, stored: StoredSession) -> float:
        return (stored.expires_at - self._clock.now()).total_seconds()

    @staticmethod
    def _valid(stored: StoredSession) -> ValidSession:
        register_redaction(stored.session_id, stored.refresh_token_hash, stored.user_code)
        return ValidSession(stored.session_id, stored.user_code, stored.expires_at)
