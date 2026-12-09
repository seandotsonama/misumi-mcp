"""CAD 流程跨元件的型別，以及唯一的型號比對規則。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from urllib.parse import SplitResult, parse_qsl, quote, urlencode, urlsplit

from misumi_mcp.api.errors import Blocked, MisumiMcpError, UpstreamError
from misumi_mcp.api.models import CadInfo, CadRef, SeriesSummary
from misumi_mcp.auth import TermId, ValidSession

MISUMI_PRODUCT_URL = (
    "https://us.misumi-ec.com/vona2/detail/{series}/?ProductCode={pn}&HissuCode={pn}"
)

# 製造商網址只保留這些 query 參數。用允許清單而不是黑名單：之後出現任何帶使用者身分的
# 新參數時，預設就不會外洩。
VENDOR_URL_QUERY_ALLOWLIST = frozenset(
    {"info", "language", "operation", "from", "Maker", "series_cd", "part_no"}
)

_KEPT_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+()-")
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
    | {"COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
)


class CadFormat(str, Enum):
    """agent 可以要求的 CAD 格式；值是工具參數。"""

    SOLIDWORKS = "solidworks"
    STEP_AP214 = "step_ap214"


class ManualReason(str, Enum):
    """需要真人處理的原因；值是工具回應的 `reason`。"""

    CLOUDFLARE_PORTAL = "cloudflare_portal"
    VENDOR_AUTH_REQUIRED = "vendor_auth_required"
    UNSUPPORTED_VENDOR = "unsupported_vendor"
    NO_RULE_FILE = "no_rule_file"
    JS_ENGINE_UNAVAILABLE = "js_engine_unavailable"
    UNAPPROVED_RULES = "unapproved_rules"
    NO_CAD = "no_cad"
    FIXED_REFERENCE_ONLY = "fixed_reference_only"
    UNSUPPORTED_SITE_TYPE = "unsupported_site_type"


@dataclass(frozen=True)
class ManualVerdict:
    """provider 與 registry 的判定。它不知道 `CadRef`，所以沒有 `misumi_url`。"""

    reason: ManualReason
    message: str
    vendor_url: str | None


@dataclass(frozen=True)
class ManualResult:
    """回給 agent 的「需要真人處理」結果。"""

    reason: ManualReason
    message: str
    misumi_url: str
    vendor_url: str | None


@dataclass(frozen=True)
class Supported:
    """`CadProvider.assess` 判定可以自動下載。"""

    provider: str


@dataclass(frozen=True)
class CadAvailability:
    """CAD 能否自動下載：`auto` 時有 `provider`，否則有 `reason`。"""

    auto: bool
    provider: str | None
    reason: ManualReason | None


@dataclass(frozen=True)
class CadJob:
    """一次 CAD 產生；`deadline` 是 `Clock.monotonic()` 基準，整個 CAD 流程共用。"""

    ref: CadRef
    fmt: CadFormat
    info: CadInfo
    session: ValidSession
    work_dir: Path
    deadline: float


@dataclass(frozen=True)
class PartEvidence:
    """CAD 服務或檔案中，說明「產生的是哪個型號」的一筆證據。"""

    source: str  # 例："test.vbs LINA"、"download.xml NB"、"main file"
    part_number: str


@dataclass(frozen=True)
class GeneratedCad:
    """provider 產生的結果：工作目錄中的 zip 與型號證據。"""

    zip_path: Path
    evidence: tuple[PartEvidence, ...]
    root_hint: str | None


@dataclass(frozen=True)
class StagedArchive:
    """已解壓但尚未就位的壓縮檔；全部在最終位置之外的工作目錄中。"""

    part_number: str
    fmt: CadFormat
    work_dir: Path
    zip_path: Path  # 工作目錄中的原 zip
    extract_dir: Path  # 解出的檔案所在的目錄（在 work_dir 內）
    main_file: Path
    files: tuple[Path, ...]  # 全部解出的檔案（不含 zip），依相對路徑排序


@dataclass(frozen=True)
class Downloaded:
    """已就位的下載；路徑都是最終位置的絕對路徑。"""

    part_number: str
    fmt: CadFormat
    provider: str
    main_file: Path
    files: tuple[Path, ...]
    zip_path: Path


# -- 例外 ---------------------------------------------------------------------------
# 欄位是 `tools.errors.error_response` 讀取的結構化資料。


class TermsMissing(MisumiMcpError):
    """缺少必要的 CAD 條款同意；在對任何 CAD 服務發出請求之前就停止。"""

    def __init__(self, missing: frozenset[TermId]):
        self.missing = frozenset(missing)
        super().__init__("missing terms: " + ", ".join(sorted(t.value for t in self.missing)))


class PartNotFound(MisumiMcpError):
    def __init__(self, part_number: str):
        self.part_number = part_number
        super().__init__(f"part number {part_number} not found")


class PartIncomplete(MisumiMcpError):
    """型號不是完整型號（還要選規格）。"""

    def __init__(self, part_number: str, series_code: str):
        self.part_number = part_number
        self.series_code = series_code
        super().__init__(f"part number {part_number} is not complete in series {series_code}")


class AmbiguousSeries(MisumiMcpError):
    """型號屬於多個系列，需要呼叫端指定。"""

    def __init__(self, part_number: str, candidates: tuple[SeriesSummary, ...]):
        self.part_number = part_number
        self.candidates = tuple(candidates)
        super().__init__(
            f"part number {part_number} belongs to several series: "
            + ", ".join(c.series_code for c in self.candidates)
        )


class PageLinkedError(MisumiMcpError):
    """型號確定之後的 CAD 錯誤，附商品頁網址讓真人手動處理。

    產生者（`DownloadArea`、`ensure_same_part`、`RuleEvaluator`、provider）不知道型號頁，以
    `misumi_url=None` raise；`CadService` 在型號確定之後的步驟中統一補上。
    """

    def __init__(self, message: str, misumi_url: str | None = None):
        self.misumi_url = misumi_url
        super().__init__(message)


class PartMismatch(PageLinkedError):
    """產生的型號與要求的不同，或沒有任何證據可以驗證。

    `observed` 是證據中與要求不同的型號（去重，依出現順序）；證據為空時是空 tuple。
    """

    def __init__(self, requested: str, observed: tuple[str, ...], misumi_url: str | None = None):
        self.requested = requested
        self.observed = tuple(observed)
        detail = ", ".join(self.observed) if self.observed else "no evidence"
        super().__init__(f"requested {requested}, observed {detail}", misumi_url)


class ArchiveError(PageLinkedError):
    """不安全或無法辨識的壓縮檔。"""

    def __init__(self, message: str, misumi_url: str | None = None):
        self.message = message
        super().__init__(message, misumi_url)


class RuleEvaluationFailed(PageLinkedError):
    """規則 JS 沒有算出結果。`reason` 是固定的代碼，訊息不含規則值、vars 或 JS 例外的原文。

    `reason`：`timeout`、`out_of_memory`、`js_error`、`worker_exited`、`protocol`、
    `session_closed`。
    """

    def __init__(self, reason: str, misumi_url: str | None = None):
        self.reason = reason
        super().__init__(f"rule evaluation failed: {reason}", misumi_url)


class RulesFormatChanged(PageLinkedError):
    """CADENAS 規則檔的形狀和預期不同（網站改版）。`marker` 是固定的代碼，不含規則內容。

    `marker`：`jquery_banner`、`onpn_autostart`、`lookup`、`build_result`。
    """

    def __init__(self, marker: str, misumi_url: str | None = None):
        self.marker = marker
        super().__init__(f"rules format changed: {marker}", misumi_url)


class RuleEngineUnavailable(MisumiMcpError):
    """JS 引擎無法載入。`CadenasProvider` 把它轉成 `js_engine_unavailable` 的判定，不傳到工具層。"""


class TargetInUse(MisumiMcpError):
    """舊的下載檔案被其他程式鎖住而無法取代。

    `path` 是被鎖住的最終目錄；換回舊目錄也失敗時，是 `.orphaned/` 中保留的舊目錄。
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"download target is in use: {self.path}")


class DownloadDirUnwritable(MisumiMcpError):
    """下載目錄無法建立或寫入。`path` 是設定的下載目錄。"""

    def __init__(self, path: Path, reason: str):
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"download directory is not writable: {self.path} ({reason})")


class CadStepFailed(MisumiMcpError):
    """型號確定之後，CAD 步驟中的 `Blocked` 或 `UpstreamError`，附上商品頁網址讓真人手動下載。"""

    def __init__(self, cause: Blocked | UpstreamError, misumi_url: str):
        self.cause = cause
        self.misumi_url = misumi_url
        super().__init__(str(cause))


# -- 型號比對與命名 ------------------------------------------------------------------


def ensure_same_part(requested: str, evidence: Sequence[PartEvidence]) -> None:
    """所有 provider 共用的型號比對：只去掉前後空白，不轉大小寫。

    沒有任何證據時視為無法驗證，也是錯誤。
    """
    wanted = requested.strip()
    differing = [e.part_number for e in evidence if e.part_number.strip() != wanted]
    if not evidence or differing:
        raise PartMismatch(requested, tuple(dict.fromkeys(differing)))


def part_dir_name(part_number: str) -> str:
    """型號的目錄名：可逆、Windows 合法、不受檔案系統大小寫不分影響。

    只保留 `[A-Z0-9._+()-]`，其他字元（包括小寫字母）以 UTF-8 位元組的 `%XX` 編碼，所以只差大小寫
    的兩個型號不會落在同一個目錄。結尾的 `.` 與空白也編碼；Windows 保留名稱（不論副檔名）加前綴
    `_`（`_` 本身一定會被編碼，所以前綴不會和原本的字元混淆）。
    """
    if not part_number:
        raise ValueError("a part number is required to name its directory")
    name = "".join(
        ch if ch in _KEPT_NAME_CHARS else "".join(f"%{b:02X}" for b in _utf8(ch))
        for ch in part_number
    )
    if name.endswith("."):
        name = name[:-1] + "%2E"
    if name.split(".", 1)[0] in WINDOWS_RESERVED_NAMES:
        name = "_" + name
    return name


def _utf8(ch: str) -> bytes:
    return ch.encode("utf-8", errors="surrogatepass")


def misumi_page_url(ref: CadRef) -> str:
    """MISUMI 的型號商品頁，給真人手動處理用。"""
    part = quote(ref.part_number, safe="-_.~()")
    return MISUMI_PRODUCT_URL.format(series=quote(ref.series_code, safe=""), pn=part)


def manual_result(ref: CadRef, verdict: ManualVerdict) -> ManualResult:
    """補上 `misumi_url`，把判定變成回給 agent 的結果。"""
    return ManualResult(verdict.reason, verdict.message, misumi_page_url(ref), verdict.vendor_url)


def vendor_url_from(info: CadInfo) -> str | None:
    """把製造商網址重新組成可以對外給真人的網址。

    只保留 scheme、host（含埠）、path，以及允許清單中的 query 參數；帳號資訊、fragment 與其他
    所有參數（`vonaid`、`LogID` 等帶使用者身分的值）都被移除。不是 http(s) 網址時回 None。
    """
    parts = _vendor_parts(info)
    if parts is None:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key in VENDOR_URL_QUERY_ALLOWLIST
    ]
    query = f"?{urlencode(kept)}" if kept else ""
    return f"{parts.scheme.lower()}://{netloc}{parts.path}{query}"


def vendor_host(info: CadInfo) -> str | None:
    """製造商網址的主機（小寫，不含埠）；沒有網址、不是 http(s) 或沒有主機時 None。"""
    parts = _vendor_parts(info)
    return parts.hostname if parts is not None else None


def _vendor_parts(info: CadInfo) -> SplitResult | None:
    """製造商網址的原值拆開；沒有網址、不是 http(s) 或沒有主機時 None。"""
    raw = info.vendor_url
    if not raw:
        return None
    try:
        parts = urlsplit(raw.strip())
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return parts
