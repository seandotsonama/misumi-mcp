"""所有層共用的錯誤型別。

HTTP 層的錯誤分類只在這裡定義一次；上層（`MisumiApi`、`AuthSession`、`CadService`、
`tools`）只認這些型別，不看原始的 HTTP 狀態碼。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any


class MisumiMcpError(Exception):
    """本專案各層預期內的錯誤的共同基底。"""


class BlockKind(str, Enum):
    """bot 保護的種類。"""

    AKAMAI = "akamai"
    CLOUDFLARE = "cloudflare"


class Blocked(MisumiMcpError):
    """An edge rejection; no requests go to this host during its cooldown."""

    def __init__(self, host: str, kind: BlockKind | str, until: datetime):
        self.host = host
        self.kind = BlockKind(kind)
        self.until = until
        super().__init__(
            f"{host} blocked the request ({self.kind.value}) until {until.isoformat()}"
        )


class RateLimited(MisumiMcpError):
    """滾動一小時的請求數已達上限；`retry_at` 之後才可以再送。"""

    def __init__(self, retry_at: datetime):
        self.retry_at = retry_at
        super().__init__(f"hourly request cap reached; retry at {retry_at.isoformat()}")


class UpstreamError(MisumiMcpError):
    """對方服務的問題：連線失敗、逾時、非預期的狀態碼，或服務自己回報失敗。"""

    def __init__(self, host: str, status: int | None, detail: str):
        self.host = host
        self.status = status
        self.detail = detail
        suffix = f" (status {status})" if status is not None else ""
        super().__init__(f"{host}{suffix}: {detail}")


class DeadlineExceeded(MisumiMcpError):
    """`HttpClient.within` 範圍的期限已到。"""

    def __init__(self, message: str = "deadline exceeded"):
        super().__init__(message)


class ApiError(MisumiMcpError):
    """MISUMI 回應的 `errorList` 中的錯誤。"""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class AuthRejected(MisumiMcpError):
    """MISUMI 拒絕請求中的 session（例如 `API000100`，或價格 API 回 401）。"""

    def __init__(self, message: str = "session rejected by MISUMI"):
        super().__init__(message)


class SpecInputError(MisumiMcpError):
    """agent 給的規格輸入不能用；`problem` 區分原因，`fields` 是附帶的結構化欄位。

    `problem` 與 `fields` 的欄位名稱是工具回應的契約：

    - `unknown_spec`：`spec_code`、`spec_codes`
    - `invalid_value`：`spec_code`、`value`、`choices`
    - `ambiguous_value`：`spec_code`、`value`、`candidates`
    - `out_of_range`：`spec_code`、`value`、`ranges`（逐一排除時另有 `depends_on`）
    - `not_applied`：`spec_code`、`value`、`ranges`
    - `no_match`：`specs`、`choices`
    """

    def __init__(self, problem: str, message: str, fields: Mapping[str, Any]):
        self.problem = problem
        self.message = message
        self.fields = dict(fields)
        super().__init__(message)
