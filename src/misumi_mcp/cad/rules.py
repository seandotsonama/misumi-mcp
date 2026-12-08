"""在子行程中執行 CADENAS 的規則 JS。

規則檔是外部來源的程式碼，只在 `cad.rules_worker` 子行程的 JS 引擎中執行：V8 的崩潰、卡住或
記憶體暴增只影響子行程，不影響 MCP server。子行程的協定與限制見 `rules_worker`。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from misumi_mcp.cad.models import RuleEngineUnavailable, RuleEvaluationFailed, RulesFormatChanged
from misumi_mcp.config import Settings

# 父行程等回應的寬限（加在 `rules_eval_timeout_seconds` 之上），也是關閉 stdin 後等子行程自己結束
# 的上限。
RULES_KILL_GRACE_SECONDS = 2.0
# 父行程讀取子行程單行回應的上限。
_LINE_LIMIT_BYTES = 1024 * 1024

_WORKER_MODULE = "misumi_mcp.cad.rules_worker"


class RuleSession(Protocol):
    """一個子行程的規則計算；任何失敗之後不能再使用。"""

    async def load_service(self, source: str) -> None:
        """載入 `find_type_service.js`；標記找不到時 raise `RulesFormatChanged`。"""
        ...

    async def find_type(self, part_number: str) -> str | None:
        """型號的型別；`findType` 沒有結果時 None。"""
        ...

    async def lookup(self, lookup_source: str, type_: str) -> tuple[str, str] | None:
        """型別的 `(prj, 規則檔名)`；型別不在 `LOOKUP` 中時 None。"""
        ...

    async def run_rule(
        self, rule_source: str, part_number: str, type_: str, prj: str
    ) -> dict[str, str]:
        """算出 vars（依規則的順序）。"""
        ...


class RuleEvaluator:
    """每個 `session()` 啟動一個短命的子行程。"""

    def __init__(self, settings: Settings, *, engine_module: str = "py_mini_racer"):
        self._trusted_hashes = settings.trusted_rule_hashes
        self._eval_timeout = settings.rules_eval_timeout_seconds
        self._memory_limit_mb = settings.rules_memory_limit_mb
        self._engine_module = engine_module
        self._active = 0
        # 回收工作在自己的 task 中進行，取消不會中斷它；這裡留著參照，避免它在完成前被回收掉。
        self._cleanups: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return self._trusted_hashes is None or bool(self._trusted_hashes)

    @property
    def active_workers(self) -> int:
        """已啟動、尚未確認結束的子行程數。"""
        return self._active

    @asynccontextmanager
    async def session(self) -> AsyncIterator[RuleSession]:
        """啟動子行程並完成握手；引擎無法載入時 raise `RuleEngineUnavailable`。

        離開（正常、例外或取消）一律回收子行程。
        """
        worker = await self._start()
        try:
            yield worker
        finally:
            await asyncio.shield(worker.terminate(graceful=True))

    async def _start(self) -> _WorkerSession:
        if self._trusted_hashes == frozenset():
            raise RuleEngineUnavailable("No CADENAS rule hashes have been approved")
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-m",
                _WORKER_MODULE,
                "--engine",
                self._engine_module,
                "--memory-limit-mb",
                str(self._memory_limit_mb),
                "--eval-timeout",
                str(self._eval_timeout),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_LINE_LIMIT_BYTES,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k in {"SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}
                },
            )
        except OSError as exc:
            raise RuleEngineUnavailable("could not start the rules worker process") from exc
        self._active += 1
        worker = _WorkerSession(process, self._eval_timeout + RULES_KILL_GRACE_SECONDS, self)
        try:
            await worker.handshake()
        except BaseException:
            await asyncio.shield(worker.terminate(graceful=False))
            raise
        return worker

    def _track(self, task: asyncio.Task[None]) -> None:
        self._cleanups.add(task)
        task.add_done_callback(self._cleanups.discard)

    def _worker_ended(self) -> None:
        self._active -= 1


class _Failure(Exception):
    """讀取子行程回應失敗的原因（`RuleEvaluationFailed.reason` 的值）。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _WorkerSession:
    """`RuleSession` 的實作：和子行程以一行一個 JSON 的協定溝通。

    任何失敗（錯誤回應、逾時、子行程結束、協定錯誤）都先殺掉子行程並等它結束，再 raise；之後這個
    session 不能再用。
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        response_timeout: float,
        owner: RuleEvaluator,
    ):
        self._process = process
        self._response_timeout = response_timeout
        self._owner = owner
        self._next_id = 0
        self._closed = False
        self._terminated: asyncio.Task[None] | None = None

    async def handshake(self) -> None:
        reply = await self._receive(self._readline())
        if reply.get("ready") is True:
            return
        if reply.get("ready") is False and reply.get("error") == "engine_unavailable":
            await asyncio.shield(self.terminate(graceful=True))
            raise RuleEngineUnavailable("the JS engine could not be loaded")
        await self._fail(RuleEvaluationFailed("protocol"))

    async def load_service(self, source: str) -> None:
        await self._call("load_service", source=source)

    async def find_type(self, part_number: str) -> str | None:
        result = await self._call("find_type", part_number=part_number)
        if result is None or isinstance(result, str):
            return result
        return await self._protocol_error()

    async def lookup(self, lookup_source: str, type_: str) -> tuple[str, str] | None:
        result = await self._call("lookup", source=lookup_source, type=type_)
        if result is None:
            return None
        if (
            isinstance(result, list)
            and len(result) == 2
            and all(isinstance(item, str) for item in result)
        ):
            return result[0], result[1]
        return await self._protocol_error()

    async def run_rule(
        self, rule_source: str, part_number: str, type_: str, prj: str
    ) -> dict[str, str]:
        result = await self._call(
            "run_rule", source=rule_source, part_number=part_number, type=type_, prj=prj
        )
        if isinstance(result, dict) and all(isinstance(value, str) for value in result.values()):
            return result
        return await self._protocol_error()

    # -- 協定 ---------------------------------------------------------------------

    async def _call(self, op: str, **fields: Any) -> Any:
        if self._closed:
            raise RuleEvaluationFailed("session_closed")
        if op in {"load_service", "lookup", "run_rule"}:
            trusted = self._owner._trusted_hashes
            digest = hashlib.sha256(fields["source"].encode("utf-8")).hexdigest()
            if trusted is not None and digest not in trusted:
                await self._fail(RuleEvaluationFailed("unapproved_rule"))
        self._next_id += 1
        request_id = self._next_id
        line = json.dumps({"id": request_id, "op": op, **fields}).encode("utf-8") + b"\n"
        reply = await self._receive(self._exchange(line))
        if reply.get("id") != request_id:
            await self._fail(RuleEvaluationFailed("protocol"))
        if reply.get("ok") is True:
            return reply.get("result")
        return await self._fail(_error_for(reply))

    async def _exchange(self, line: bytes) -> bytes:
        stdin = self._process.stdin
        assert stdin is not None
        stdin.write(line)
        await stdin.drain()
        return await self._readline()

    async def _readline(self) -> bytes:
        stdout = self._process.stdout
        assert stdout is not None
        try:
            line = await stdout.readline()
        except ValueError:
            # 單行超過上限（asyncio 的 stream 以 ValueError 回報）。
            raise _Failure("protocol") from None
        if not line.endswith(b"\n"):
            # EOF：子行程在回應之前結束（包含寫到一半）。
            raise _Failure("worker_exited")
        return line.rstrip(b"\r\n")

    async def _receive(self, pending: Awaitable[bytes]) -> dict[str, Any]:
        """等一則回應（最多 `response_timeout`）並解析成 JSON 物件；失敗時殺掉子行程再 raise。"""
        try:
            line = await asyncio.wait_for(pending, timeout=self._response_timeout)
            message = json.loads(line)
        except asyncio.TimeoutError:
            reason = "timeout"
        except _Failure as exc:
            reason = exc.reason
        except OSError:
            reason = "worker_exited"
        except ValueError:
            reason = "protocol"
        else:
            if isinstance(message, dict):
                return message
            reason = "protocol"
        return await self._fail(RuleEvaluationFailed(reason))

    async def _fail(self, error: Exception) -> Any:
        """殺掉子行程、等它結束，再 raise；所以 raise 時 `active_workers` 已經扣掉。"""
        await asyncio.shield(self.terminate(graceful=False))
        raise error

    async def _protocol_error(self) -> Any:
        return await self._fail(RuleEvaluationFailed("protocol"))

    # -- 回收 ---------------------------------------------------------------------

    def terminate(self, *, graceful: bool) -> asyncio.Task[None]:
        """確保子行程結束的 task；可重複呼叫，第一次呼叫決定是否先讓子行程自己結束。"""
        self._closed = True
        if self._terminated is None:
            self._terminated = asyncio.ensure_future(self._terminate(graceful))
            self._owner._track(self._terminated)
        return self._terminated

    async def _terminate(self, graceful: bool) -> None:
        process = self._process
        if graceful and process.returncode is None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
                await asyncio.wait_for(process.wait(), timeout=RULES_KILL_GRACE_SECONDS)
            except (asyncio.TimeoutError, OSError):
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        _close_transport(process)
        self._owner._worker_ended()


def _close_transport(process: asyncio.subprocess.Process) -> None:
    """子行程結束後關閉它的 pipe 與 transport；沒有關閉的話，之後被回收時會出 ResourceWarning。"""
    if process.stdin is not None:
        process.stdin.close()
    transport = getattr(process, "_transport", None)
    if transport is not None:
        transport.close()


def _error_for(reply: dict[str, Any]) -> Exception:
    kind = reply.get("error")
    marker = reply.get("marker")
    if kind == "format_changed" and isinstance(marker, str):
        return RulesFormatChanged(marker)
    if kind in ("timeout", "out_of_memory", "js_error"):
        return RuleEvaluationFailed(kind)
    # `bad_request` 與不認得的種類都是協定錯誤。
    return RuleEvaluationFailed("protocol")
