"""資料目錄中的共用 JSON 狀態檔。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from misumi_mcp.config.locks import ProcessLock, StateBusy
from misumi_mcp.config.private_files import private_directory, read_private

# os.replace 遇到 PermissionError 時的重試等待（秒）。
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4)

_log = logging.getLogger(__name__)


class StateTxn(Protocol):
    """`SharedState.locked()` 持鎖期間的讀寫介面。"""

    data: dict | None

    async def write(self, data: dict | None) -> None:
        """在鎖的 executor 上寫入（暫存檔 + os.replace）；None 表示刪除檔案。"""
        ...


class _Txn:
    def __init__(self, state: SharedState, data: dict | None):
        self._state = state
        self.data = data

    async def write(self, data: dict | None) -> None:
        await self._state._lock.run_held(lambda: self._state._write_sync(data))
        self.data = data


class SharedState:
    """資料目錄中的一個 JSON 狀態檔加上它的 ProcessLock。

    讀取也在鎖內：Windows 上另一個行程開著目標檔讀取時，`os.replace` 會以 PermissionError
    失敗，所以本專案的行程不會在別人寫入時開著檔案。
    """

    def __init__(self, path: Path, lock_path: Path, lock_timeout: float):
        self._path = Path(path)
        self._lock = ProcessLock(Path(lock_path), lock_timeout)

    def locked(self) -> AbstractAsyncContextManager[StateTxn]:
        """持鎖跨越 await；進入時在鎖內讀取目前內容。"""
        return self._locked()

    @asynccontextmanager
    async def _locked(self):
        async with self._lock.held():
            data = await self._lock.run_held(self._read_sync)
            yield _Txn(self, data)

    async def update(self, fn: Callable[[dict | None], dict | None]) -> dict | None:
        """單次鎖定呼叫：讀 → fn → 寫，回傳寫入的內容。

        fn 在鎖的執行緒上執行，應該是快速的純函式。fn raise 時不寫入，例外原樣傳出；
        fn 回傳 None 時刪除檔案。
        """
        return await self._lock.run(lambda: self._update_sync(fn))

    async def read(self) -> dict | None:
        """單次鎖定呼叫的讀取；檔案不存在或無法解析時回傳 None。"""
        return await self._lock.run(self._read_sync)

    def close(self) -> None:
        self._lock.close()

    def _update_sync(self, fn: Callable[[dict | None], dict | None]) -> dict | None:
        new = fn(self._read_sync())
        self._write_sync(new)
        return new

    def _read_sync(self) -> dict | None:
        try:
            private_directory(self._path.parent)
            raw = read_private(self._path)
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            _log.warning("State file %s is not valid JSON; treating it as empty", self._path.name)
            return None
        if not isinstance(data, dict):
            _log.warning(
                "State file %s is not a JSON object; treating it as empty", self._path.name
            )
            return None
        return data

    def _write_sync(self, data: dict | None) -> None:
        if data is None:
            self._with_retry(self._delete_file)
            return
        private_directory(self._path.parent)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        fd, name = tempfile.mkstemp(prefix=self._path.name + ".", suffix=".tmp", dir=self._path.parent)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            self._with_retry(lambda: os.replace(tmp, self._path))
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _delete_file(self) -> None:
        self._path.unlink(missing_ok=True)

    def _with_retry(self, op: Callable[[], None]) -> None:
        """防毒軟體等外部程式可能短暫開著檔案；PermissionError 時有限重試，仍失敗就 StateBusy。"""
        for delay in (*_REPLACE_RETRY_DELAYS, None):
            try:
                op()
                return
            except PermissionError as exc:
                if delay is None:
                    raise StateBusy(
                        f"state file {self._path.name} is held open by another program"
                    ) from exc
                time.sleep(delay)
