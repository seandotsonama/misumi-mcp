"""CAD 條款同意紀錄：`terms-us.json` 的唯一擁有者。

同意綁定同意時的 `user_code`：同意是真人的行為，不是 session 的屬性。登出不清除；別的
帳號登入時，`accepted` 回空集合。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType

from misumi_mcp.config import SharedState

_log = logging.getLogger(__name__)


class TermId(str, Enum):
    """需要真人同意的 CAD 條款；值是 `terms-us.json` 中的鍵。"""

    MISUMI_CAD = "misumi_cad"
    CADENAS = "cadenas"
    SMC_EULA = "smc_eula"


@dataclass(frozen=True)
class TermInfo:
    """一份條款在登入頁與錯誤訊息中的呈現。"""

    title: str
    description: str
    url: str  # 官方原文


TERMS_CATALOG: Mapping[TermId, TermInfo] = MappingProxyType(
    {
        TermId.MISUMI_CAD: TermInfo(
            title="MISUMI USA website and CAD terms",
            description="Review MISUMI USA's terms before using downloaded CAD data.",
            url="https://us.misumi-ec.com/service/info/terms/",
        ),
        TermId.CADENAS: TermInfo(
            title="CADENAS 3D CAD model terms of use",
            description="Review these terms when using models supplied by CADENAS PARTcommunity.",
            url="https://www.cadenas.de/terms-of-use-3d-cad-models",
        ),
        TermId.SMC_EULA: TermInfo(
            title="SMC end-user license agreement",
            description="Review the license shown by SMC's CAD service before downloading its models.",
            url="https://webassistants.partcommunity.com/23d-libs/smc_jp_assistant/index.html",
        ),
    }
)


class TermsStore:
    """包一個 `SharedState`（`terms-us.json` 與 `locks/terms-us.lock`）。

    `state` 由 `main` 建立並在結束時關閉。檔案格式：
    `{"<user_code>": {"<term_id>": ISO-8601 UTC, ...}}`。
    """

    def __init__(self, state: SharedState):
        self._state = state

    async def accepted(self, user_code: str) -> frozenset[TermId]:
        """這個帳號已同意的條款。每次都讀檔：另一個行程剛記錄的同意立即生效。"""
        return frozenset(await self.accepted_at(user_code))

    async def accepted_at(self, user_code: str) -> Mapping[TermId, datetime]:
        """這個帳號已同意的條款與同意時間（給登入頁標示日期）。"""
        return _entries(await self._state.read(), user_code)

    async def accept(self, user_code: str, terms: Iterable[TermId], at: datetime) -> None:
        """記錄同意。讀-合併-寫在同一次鎖定呼叫內，同時記錄不會互相覆蓋。"""
        stamp = at.astimezone(timezone.utc).isoformat()
        chosen = [TermId(t).value for t in terms]

        def merge(data: dict | None) -> dict:
            merged = dict(data or {})
            mine = dict(merged.get(user_code) or {})
            for term in chosen:
                mine[term] = stamp
            merged[user_code] = mine
            return merged

        await self._state.update(merge)


def _entries(data: dict | None, user_code: str) -> dict[TermId, datetime]:
    mine = (data or {}).get(user_code)
    if not isinstance(mine, dict):
        return {}
    result: dict[TermId, datetime] = {}
    for key, value in mine.items():
        try:
            term = TermId(key)
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            _log.warning("terms-us.json has an unreadable entry; ignoring it")
            continue
        result[term] = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return result
