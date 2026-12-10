"""唯一的對外 HTTP 出口。

固定 header、節流、bot 封鎖辨識與每主機冷卻、錯誤分類、串流下載都在這裡；其他模組不直接
使用 aiohttp。
"""

from __future__ import annotations

import asyncio
import contextvars
import json as jsonlib
import logging
import os
import re
import time
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

from misumi_mcp.api.errors import (
    Blocked,
    BlockKind,
    DeadlineExceeded,
    UpstreamError,
)
from misumi_mcp.api.network_policy import PublicResolver, validate_download_url
from misumi_mcp.api.throttle import Throttle
from misumi_mcp.config import Clock, Settings, SharedState, StateBusy

_log = logging.getLogger(__name__)

# 固定的真實瀏覽器 User-Agent；不能含 HeadlessChrome 這類會被 Akamai 擋下的特徵。
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
ACCEPT_LANGUAGE = "en-US"

_CLOUDFLARE_MARKERS = (
    "cdn-cgi/challenge-platform",
    "cf-browser-verification",
    "cf_chl_opt",
    "just a moment...",
    "attention required! | cloudflare",
)
_ERROR_BODY_PEEK_BYTES = 64 * 1024
_DEADLINE_TOLERANCE_SECONDS = 0.05
_DOWNLOAD_CHUNK_BYTES = 64 * 1024

QueryValue = str | int | float
Query = Mapping[str, QueryValue] | Sequence[tuple[str, QueryValue]]


@dataclass(frozen=True)
class HttpRequest:
    """一個對外請求。`json` 與 `form` 最多給一個。"""

    method: str
    url: str
    query: Query | None = None
    json: Any = None
    form: Mapping[str, str] | None = None
    headers: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if self.json is not None and self.form is not None:
            raise ValueError("an HttpRequest takes either json or form, not both")


@dataclass(frozen=True)
class HttpResponse:
    """一個回應；非 2xx 的狀態碼也照實回傳，由呼叫端依端點判斷意義。"""

    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str = ""

    def text(self) -> str:
        charset = "utf-8"
        match = re.search(r"charset=([^;\s]+)", self.headers.get("Content-Type", ""), re.I)
        if match:
            charset = match.group(1).strip("\"'")
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return jsonlib.loads(self.body)

    @property
    def location(self) -> str | None:
        """`Location` header；轉址不被跟隨，CADENAS／SMC 的 302 就是結果。"""
        return self.headers.get("Location")


class HttpClient:
    """所有對外請求的出口。"""

    def __init__(self, settings: Settings, throttle: Throttle, state: SharedState, clock: Clock):
        self._connect_timeout = settings.http_connect_timeout_seconds
        self._total_timeout = settings.http_total_timeout_seconds
        self._block_cooldown = settings.block_cooldown_seconds
        self._use_env_proxy = settings.use_env_proxy
        self._allow_private_network = settings.allow_private_network
        self._throttle = throttle
        self._state = state
        self._clock = clock
        self._session: aiohttp.ClientSession | None = None
        # 期限以 task 為單位：並行的工具呼叫各在自己的 task 中，彼此的期限互不影響。
        self._deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
            "misumi_mcp_http_deadline", default=None
        )

    async def request(self, req: HttpRequest) -> HttpResponse:
        """送出一個請求。逾時與連線失敗 raise UpstreamError，不重試。

        HTML 的 403 是 bot 保護的封鎖頁（raise Blocked 並讓主機進入冷卻）；其他 403 是
        UpstreamError，不冷卻。US Akamai 的 HTTP 200 JSON rejection 也會觸發冷卻。
        其他狀態碼照實回傳，由呼叫端依端點判斷意義。
        """
        host = _host_of(req.url)
        path = urlsplit(req.url).path
        await self._admit(host)
        kwargs = self._proxy_kwargs(req.url, host)
        if req.json is not None:
            kwargs["json"] = req.json
        elif req.form is not None:
            kwargs["data"] = dict(req.form)
        timeout = self._timeout(total_is_remaining=False)
        started = time.perf_counter()
        try:
            async with self._http().request(
                req.method,
                req.url,
                params=_query_pairs(req.query),
                headers=self._headers(req.headers),
                allow_redirects=False,
                timeout=timeout,
                **kwargs,
            ) as resp:
                body = await resp.read()
                response = HttpResponse(
                    status=resp.status, headers=resp.headers.copy(), body=body, url=req.url
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise self._failed("request", host, path, started, self._timeout_error(host)) from exc
        except (aiohttp.ClientError, OSError) as exc:
            error = UpstreamError(host, None, f"request failed: {type(exc).__name__}")
            raise self._failed("request", host, path, started, error) from exc
        _log.debug(
            "request host=%s path=%s status=%s elapsed_ms=%d",
            host,
            path,
            response.status,
            (time.perf_counter() - started) * 1000,
        )
        if _is_akamai_rejection(response):
            raise await self._record_block(host, BlockKind.AKAMAI)
        if response.status == 403:
            forbidden = await self._forbidden(host, response.headers, body)
            if isinstance(forbidden, Blocked):
                raise forbidden
            raise self._failed("request", host, path, started, forbidden)
        return response

    async def download(self, url: str, dest: Path, *, max_bytes: int) -> Path:
        """串流下載到 `dest`；只在 `within()` 內使用，總時間上限是範圍的剩餘時間。

        超過 `max_bytes` 時 raise UpstreamError，且不留下目的檔。403 的分類同 `request`。
        """
        if not self._allow_private_network:
            validate_download_url(url)
        host = _host_of(url)
        path = urlsplit(url).path
        await self._admit(host)
        kwargs = self._proxy_kwargs(url, host) if self._allow_private_network else {}
        timeout = self._timeout(total_is_remaining=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(dest.name + ".part")
        started = time.perf_counter()
        written = 0
        try:
            async with self._http().get(
                url,
                headers=self._headers(None),
                allow_redirects=False,
                timeout=timeout,
                **kwargs,
            ) as resp:
                if resp.status == 403:
                    head = await resp.content.read(_ERROR_BODY_PEEK_BYTES)
                    raise await self._forbidden(host, resp.headers, head)
                if resp.status != 200:
                    raise UpstreamError(host, resp.status, "unexpected status for download")
                if resp.content_length is not None and resp.content_length > max_bytes:
                    raise UpstreamError(host, resp.status, "download exceeds the size limit")
                with partial.open("wb") as out:
                    async for chunk in resp.content.iter_chunked(_DOWNLOAD_CHUNK_BYTES):
                        written += len(chunk)
                        if written > max_bytes:
                            raise UpstreamError(
                                host, resp.status, "download exceeds the size limit"
                            )
                        out.write(chunk)
            os.replace(partial, dest)
        except Blocked:
            raise
        except UpstreamError as exc:
            raise self._failed("download", host, path, started, exc) from None
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise self._failed("download", host, path, started, self._timeout_error(host)) from exc
        except (aiohttp.ClientError, OSError) as exc:
            error = UpstreamError(host, None, f"download failed: {type(exc).__name__}")
            raise self._failed("download", host, path, started, error) from exc
        finally:
            _remove_quietly(partial)
        _log.debug(
            "download host=%s path=%s status=200 bytes=%d elapsed_ms=%d",
            host,
            path,
            written,
            (time.perf_counter() - started) * 1000,
        )
        return dest

    def within(self, deadline: float) -> AbstractAsyncContextManager[None]:
        """範圍內的請求共用一個期限（`Clock.monotonic` 的時間點）。

        一般請求的總時間上限取 `http_total_timeout_seconds` 與剩餘時間中較短的一個，下載就是剩餘時間；
        剩餘時間用完時不送出請求，直接 raise DeadlineExceeded。巢狀時取較早的期限。
        """
        return self._within(deadline)

    @asynccontextmanager
    async def _within(self, deadline: float):
        current = self._deadline.get()
        token = self._deadline.set(deadline if current is None else min(current, deadline))
        try:
            yield
        finally:
            self._deadline.reset(token)

    def without_deadline(self) -> AbstractContextManager[None]:
        """範圍內不受任何期限限制；給不屬於呼叫者期限的背景工作（session 續期）使用。"""
        return self._without_deadline()

    @contextmanager
    def _without_deadline(self) -> Iterator[None]:
        token = self._deadline.set(None)
        try:
            yield
        finally:
            self._deadline.reset(token)

    async def close(self) -> None:
        """關閉底層的 aiohttp session；由 `main` 在結束時呼叫。"""
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    # -- 送出前的檢查 ---------------------------------------------------------

    async def _admit(self, host: str) -> None:
        """依序檢查期限、主機封鎖、節流時段；全部通過才可以送出。"""
        self._check_deadline()
        await self._check_not_blocked(host)
        slot = await self._throttle.reserve()
        deadline = self._deadline.get()
        if deadline is not None:
            wait = slot - self._clock.now().timestamp()
            if wait > 0 and self._clock.monotonic() + wait >= deadline:
                raise DeadlineExceeded("the throttle slot falls after the deadline")
        await self._throttle.wait_until(slot)
        self._check_deadline()
        # 排隊等待期間，同一行程的其他請求或其他行程可能已經寫入封鎖；送出前再確認一次。
        await self._check_not_blocked(host)

    def _check_deadline(self) -> None:
        deadline = self._deadline.get()
        if deadline is not None and self._clock.monotonic() >= deadline:
            raise DeadlineExceeded()

    def _timeout(self, *, total_is_remaining: bool) -> aiohttp.ClientTimeout:
        """這個請求的逾時。

        一般請求取 `http_total_timeout_seconds` 與期限剩餘時間中較短的一個；
        `total_is_remaining` 時（下載）總時間就是剩餘時間，連線上限不變。
        """
        total = self._total_timeout
        deadline = self._deadline.get()
        if deadline is not None:
            remaining = deadline - self._clock.monotonic()
            total = remaining if total_is_remaining else min(total, remaining)
        return aiohttp.ClientTimeout(total=total, connect=min(self._connect_timeout, total))

    def _timeout_error(self, host: str) -> Exception:
        """逾時在期限已過（或只差一點點）時算 DeadlineExceeded，否則是對方太慢。

        asyncio 的計時器可能比預定時間早一個時鐘解析度（Windows 約 15.6 ms）觸發，
        所以剩餘時間在容許範圍內也視為期限已到。
        """
        deadline = self._deadline.get()
        if (
            deadline is not None
            and self._clock.monotonic() >= deadline - _DEADLINE_TOLERANCE_SECONDS
        ):
            return DeadlineExceeded()
        return UpstreamError(host, None, "timed out")

    @staticmethod
    def _failed(op: str, host: str, path: str, started: float, error: Exception) -> Exception:
        """記錄一個失敗的請求或下載（只有主機、路徑、耗時與原因），回傳原本的例外。"""
        _log.warning(
            "%s failed host=%s path=%s elapsed_ms=%d reason=%s",
            op,
            host,
            path,
            (time.perf_counter() - started) * 1000,
            error,
        )
        return error

    async def _forbidden(
        self, host: str, headers: Mapping[str, str], body: bytes
    ) -> Blocked | UpstreamError:
        """403 的處理：HTML 是 bot 封鎖（主機冷卻），其他是一般的 UpstreamError。"""
        kind = _block_kind(headers, body)
        if kind is not None:
            return await self._record_block(host, kind)
        return UpstreamError(host, 403, "forbidden")

    def _proxy_kwargs(self, url: str, host: str) -> dict[str, Any]:
        """依環境的 proxy 設定決定這個請求的 proxy。

        session 維持 `trust_env=False`（不讀 .netrc），proxy 自己從環境解析：
        `getproxies()` 取得設定，`proxy_bypass` 遵守 NO_PROXY。
        """
        if not self._use_env_proxy:
            return {}
        parts = urlsplit(url)
        proxy_url = urllib.request.getproxies().get(parts.scheme)
        if not proxy_url or urllib.request.proxy_bypass(parts.netloc.rpartition("@")[2]):
            return {}
        proxy = URL(proxy_url)
        if proxy.scheme not in ("http", "https"):
            raise UpstreamError(
                host,
                None,
                f"proxy scheme {proxy.scheme} from the system proxy settings is not supported; "
                "only HTTP proxies are",
            )
        kwargs: dict[str, Any] = {"proxy": proxy.with_user(None)}
        if proxy.user:
            kwargs["proxy_auth"] = aiohttp.BasicAuth(proxy.user, proxy.password or "")
        return kwargs

    # -- 封鎖 -----------------------------------------------------------------

    async def _check_not_blocked(self, host: str) -> None:
        data = await self._state.read() or {}
        until = _parse_time((data.get("blocked_until") or {}).get(host))
        if until is not None and until > self._clock.now():
            kind = (data.get("blocked_kind") or {}).get(host, BlockKind.AKAMAI.value)
            raise Blocked(host, _known_kind(kind), until)

    async def _record_block(self, host: str, kind: BlockKind) -> Blocked:
        """把主機的冷卻寫進共用狀態，讓所有行程都停止對它發出請求。"""
        now = self._clock.now()
        until = now + timedelta(seconds=self._block_cooldown)

        def add_cooldown(data: dict | None) -> dict:
            state = dict(data or {})
            blocked = {
                h: value
                for h, value in (state.get("blocked_until") or {}).items()
                if (parsed := _parse_time(value)) is not None and parsed > now
            }
            kinds = {h: k for h, k in (state.get("blocked_kind") or {}).items() if h in blocked}
            existing = _parse_time(blocked.get(host))
            if existing is None or existing < until:
                blocked[host] = until.isoformat()
            kinds[host] = kind.value
            state["blocked_until"] = blocked
            state["blocked_kind"] = kinds
            return state

        try:
            await self._state.update(add_cooldown)
        except StateBusy:
            _log.warning("Could not record the block cooldown for %s", host)
        _log.warning(
            "Blocked by %s on %s; cooling down until %s", kind.value, host, until.isoformat()
        )
        return Blocked(host, kind, until)

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # cookie 不保存：登入狀態由 token 承載，請求之間不帶任何隱含狀態。
            connector = (
                None
                if self._allow_private_network
                else aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
            )
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(), connector=connector
            )
        return self._session

    @staticmethod
    def _headers(extra: Mapping[str, str] | None) -> dict[str, str]:
        headers = dict(extra or {})
        for name in [k for k in headers if k.lower() in ("user-agent", "accept-language")]:
            del headers[name]
        headers["User-Agent"] = USER_AGENT
        headers["Accept-Language"] = ACCEPT_LANGUAGE
        return headers


def _host_of(url: str) -> str:
    """冷卻以 host:port 為單位。"""
    return urlsplit(url).netloc.lower()


def _query_pairs(query: Query | None) -> list[tuple[str, str]] | None:
    if query is None:
        return None
    items = query.items() if isinstance(query, Mapping) else query
    pairs: list[tuple[str, str]] = []
    for key, value in items:
        if isinstance(value, bool):
            raise TypeError(f"query value for {key!r} must be str, int or float, not bool")
        pairs.append((key, str(value)))
    return pairs


def _block_kind(headers: Mapping[str, str], body: bytes) -> BlockKind | None:
    """403 的內容是 HTML 時才是 bot 保護的封鎖頁；XML、JSON 或空內容的 403 不是。"""
    head = body.lstrip()[:256].lower()
    is_html = "html" in headers.get("Content-Type", "").lower() or head.startswith(
        (b"<!doctype html", b"<html")
    )
    if not is_html:
        return None
    text = body.decode("utf-8", errors="replace").lower()
    if headers.get("cf-mitigated", "").lower() == "challenge" or any(
        marker in text for marker in _CLOUDFLARE_MARKERS
    ):
        return BlockKind.CLOUDFLARE
    return BlockKind.AKAMAI


def _is_akamai_rejection(response: HttpResponse) -> bool:
    """Recognize the observed US edge rejection, despite its HTTP 200 status.

    Require both the edge server and its JSON envelope. An ordinary vendor
    `not_processed` result must not put the host into cooldown. Never log the
    reference value or the raw response.
    """
    if (
        response.status != 200
        or response.headers.get("Server", "").lower() != "akamaighost"
        or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        != "application/json"
        or len(response.body) > _ERROR_BODY_PEEK_BYTES
    ):
        return False
    try:
        body = response.json()
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(body, dict)
        and body.get("status") == "not_processed"
        and body.get("http_status") == 200
        and isinstance(body.get("reference"), str)
        and bool(body["reference"])
    )


def _remove_quietly(path: Path) -> None:
    """清除暫存檔失敗（例如被其他程式開著）只記 log，不蓋掉原本的錯誤。"""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("Could not remove %s: %s", path.name, type(exc).__name__)


def _known_kind(value: str) -> BlockKind:
    try:
        return BlockKind(value)
    except ValueError:
        return BlockKind.AKAMAI


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
