"""跨行程檔案鎖。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from filelock import FileLock, Timeout

from misumi_mcp.config.private_files import private_directory

R = TypeVar("R")


class StateBusy(RuntimeError):
    """資料目錄的鎖在時限內取不到，或狀態檔在有限重試後仍無法取代。"""


async def _finish_future(fut: asyncio.Future[Any]) -> bool:
    """等 executor 上的工作結束，期間的取消不中斷等待。回傳等待期間是否被取消。

    工作本身的例外不在這裡拋出，由呼叫端讀 `fut.result()`。
    """
    cancelled = False
    while not fut.done():
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


class ProcessLock:
    """一把跨行程檔案鎖（filelock）。

    filelock 的鎖屬於取得它的執行緒，在另一個執行緒釋放不會生效，所以取得與釋放一律送到
    這個物件專屬的單執行緒 executor。executor 之前先取得行程內的 asyncio lock：filelock 在同
    一個執行緒上可重入，同一行程的第二個呼叫若直接送進 executor 會立刻成功，兩個呼叫就會
    同時在臨界區內。

    `ephemeral_executor=True` 時 executor 在取得時建立、釋放後關閉（下載目標用，避免執行緒
    隨下載過的目標累積）。
    """

    def __init__(self, lock_path: Path, timeout: float, *, ephemeral_executor: bool = False):
        self._lock_path = Path(lock_path)
        self._timeout = timeout
        self._ephemeral = ephemeral_executor
        self._async_lock = asyncio.Lock()
        self._shared_executor: ThreadPoolExecutor | None = None
        self._active_executor: ThreadPoolExecutor | None = None

    @asynccontextmanager
    async def held(self):
        """持鎖期間可以 await；取得逾時 raise StateBusy。"""
        async with self._async_lock:
            executor = self._open_executor()
            try:
                file_lock = FileLock(str(self._lock_path), timeout=self._timeout)
                await self._acquire(executor, file_lock)
                self._active_executor = executor
                try:
                    yield
                finally:
                    self._active_executor = None
                    await self._submit(executor, file_lock.release)
            finally:
                self._close_executor(executor)

    async def run(self, fn: Callable[[], R]) -> R:
        """單次鎖定呼叫：在 executor 上取得 → fn() → 釋放。"""
        async with self._async_lock:
            executor = self._open_executor()
            try:
                return await self._submit(executor, self._locked_call, fn)
            finally:
                self._close_executor(executor)

    async def run_held(self, fn: Callable[[], R]) -> R:
        """在 `held()` 持有的鎖之下，於同一個 executor 上執行 fn。"""
        executor = self._active_executor
        if executor is None:
            raise RuntimeError("run_held() 只能在 held() 之內呼叫")
        return await self._submit(executor, fn)

    def close(self) -> None:
        """關閉常駐的 executor（結束行程時呼叫）。"""
        if self._shared_executor is not None:
            self._shared_executor.shutdown(wait=False)
            self._shared_executor = None

    def _open_executor(self) -> ThreadPoolExecutor:
        if self._ephemeral:
            return ThreadPoolExecutor(max_workers=1, thread_name_prefix=self._lock_path.stem)
        if self._shared_executor is None:
            self._shared_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=self._lock_path.stem
            )
        return self._shared_executor

    def _close_executor(self, executor: ThreadPoolExecutor) -> None:
        if self._ephemeral:
            executor.shutdown(wait=False)

    def _acquire_sync(self, file_lock: FileLock, acquired: list[bool]) -> None:
        private_directory(self._lock_path.parent.parent)
        private_directory(self._lock_path.parent)
        try:
            file_lock.acquire()
        except Timeout:
            raise StateBusy(
                f"timed out after {self._timeout:g}s waiting for lock {self._lock_path.name}"
            ) from None
        acquired.append(True)

    def _locked_call(self, fn: Callable[[], R]) -> R:
        file_lock = FileLock(str(self._lock_path), timeout=self._timeout)
        self._acquire_sync(file_lock, [])
        try:
            return fn()
        finally:
            file_lock.release()

    async def _acquire(self, executor: ThreadPoolExecutor, file_lock: FileLock) -> None:
        acquired: list[bool] = []
        try:
            await self._submit(executor, self._acquire_sync, file_lock, acquired)
        except asyncio.CancelledError:
            # _submit 已等到取得結束；取得成功的鎖要在同一個 executor 上釋放，
            # 否則它會沒有人持有也沒有人釋放。
            if acquired:
                await self._submit(executor, file_lock.release)
            raise

    async def _submit(self, executor: ThreadPoolExecutor, fn: Callable[..., R], *args: Any) -> R:
        """在 executor 上執行 fn。被取消時仍等 fn 結束再重新拋出取消。"""
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(executor, fn, *args)
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            await _finish_future(fut)
            raise
