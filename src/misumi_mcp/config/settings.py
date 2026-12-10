"""設定：環境變數的解析、資料目錄與各項常數。"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_PREFIX = "MISUMI_MCP_"

# 預設值是保守的估計，不是量測出的安全門檻（MISUMI 實際的限速門檻未知）。
DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 1.0
DEFAULT_HOURLY_REQUEST_CAP = 300
DEFAULT_BLOCK_COOLDOWN_SECONDS = 900.0
DEFAULT_CAD_TIMEOUT_SECONDS = 60.0
DEFAULT_RULES_EVAL_TIMEOUT_SECONDS = 10.0
DEFAULT_RULES_MEMORY_LIMIT_MB = 256
DEFAULT_HTTP_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_HTTP_TOTAL_TIMEOUT_SECONDS = 30.0
DEFAULT_RESTORE_TIMEOUT_SECONDS = 15.0
DEFAULT_STATE_LOCK_TIMEOUT_SECONDS = 90.0
DEFAULT_LOG_LEVEL = "INFO"

# 不由環境變數調整的上限。
CAD_TIMEOUT_MAX_SECONDS = 1800.0
ZIP_MAX_TOTAL_BYTES = 500 * 1024 * 1024
ZIP_MAX_FILE_COUNT = 2000
SPEC_ELIMINATION_MAX_INPUTS = 3

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(RuntimeError):
    """環境變數無法組成可用的設定。啟動時應印到 stderr 並以非零狀態結束。"""


@dataclass(frozen=True)
class Settings:
    """不可變的設定，由 `load_settings` 產生。"""

    data_dir: Path
    auth_bind_port: int | None
    auth_base_url: str | None
    min_request_interval_seconds: float
    hourly_request_cap: int
    block_cooldown_seconds: float
    cad_timeout_seconds: float
    rules_eval_timeout_seconds: float
    rules_memory_limit_mb: int
    http_connect_timeout_seconds: float
    http_total_timeout_seconds: float
    restore_timeout_seconds: float
    state_lock_timeout_seconds: float
    log_level: str = DEFAULT_LOG_LEVEL
    # MISUMI_MCP_DOWNLOADS_DIR；None 時下載放在資料目錄下的 downloads/。
    downloads_dir_override: Path | None = None
    # 以下兩個欄位只由程式注入（測試用），不讀環境變數。
    # 主機名稱（小寫）到基底網址；測試把它指向假的上游 server。
    host_overrides: Mapping[str, str] = field(default_factory=dict)
    # 依環境的 proxy 設定（HTTP(S)_PROXY、NO_PROXY）送出請求；False 時一律直連。
    use_env_proxy: bool = False
    # Programmatic test injection only; never read from environment.
    allow_private_network: bool = False
    trusted_rule_hashes: frozenset[str] | None = frozenset()

    @property
    def locks_dir(self) -> Path:
        return self.data_dir / "locks"

    # US-only state names deliberately ignore legacy Taiwan session/term files,
    # including when the user keeps the same MISUMI_MCP_DATA_DIR. Never migrate tokens.
    @property
    def session_path(self) -> Path:
        return self.data_dir / "session-us.json"

    @property
    def terms_path(self) -> Path:
        return self.data_dir / "terms-us.json"

    @property
    def throttle_state_path(self) -> Path:
        return self.data_dir / "throttle_state.json"

    @property
    def downloads_dir(self) -> Path:
        """CAD 檔的下載目錄。可以和資料目錄分開，讓下載的檔案放在 agent 讀得到的位置，
        而登入狀態（session-us.json 等）仍留在資料目錄。"""
        if self.downloads_dir_override is not None:
            return self.downloads_dir_override
        return self.data_dir / "downloads"


def default_data_dir(env: Mapping[str, str]) -> Path:
    """依平台慣例決定資料目錄；不建立目錄。"""
    if sys.platform == "win32":
        base = env.get("LOCALAPPDATA") or env.get("APPDATA") or str(Path.home())
        return Path(base) / "misumi-mcp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "misumi-mcp"
    xdg_data_home = env.get("XDG_DATA_HOME")
    if xdg_data_home:
        return Path(xdg_data_home) / "misumi-mcp"
    return Path.home() / ".local" / "share" / "misumi-mcp"


def load_settings(env: Mapping[str, str]) -> Settings:
    """從環境變數建立設定。

    只設定 MISUMI_MCP_AUTH_BIND_PORT 與 MISUMI_MCP_AUTH_BASE_URL 其中一個時 raise
    ConfigError；state_lock_timeout_seconds 不大於
    2 × (http_total_timeout_seconds + min_request_interval_seconds) 時、cad_timeout_seconds
    大於 CAD_TIMEOUT_MAX_SECONDS 時也 raise ConfigError。
    """
    data_dir_raw = _get(env, "DATA_DIR")
    data_dir = Path(data_dir_raw) if data_dir_raw else default_data_dir(env)
    downloads_raw = _get(env, "DOWNLOADS_DIR")
    downloads_dir = Path(downloads_raw).absolute() if downloads_raw else None

    bind_port = _optional_int(env, "AUTH_BIND_PORT", minimum=1, maximum=65535)
    base_url = _get(env, "AUTH_BASE_URL")
    if (bind_port is None) != (base_url is None):
        raise ConfigError(
            f"{ENV_PREFIX}AUTH_BIND_PORT 與 {ENV_PREFIX}AUTH_BASE_URL 必須一起設定"
            "（真人和 server 不在同一台機器時使用），或兩個都不設定。"
            f"目前只設定了 {ENV_PREFIX}"
            f"{'AUTH_BIND_PORT' if bind_port is not None else 'AUTH_BASE_URL'}。"
        )

    min_interval = _float(
        env, "MIN_REQUEST_INTERVAL_SECONDS", DEFAULT_MIN_REQUEST_INTERVAL_SECONDS, allow_zero=True
    )
    http_total = _float(env, "HTTP_TOTAL_TIMEOUT_SECONDS", DEFAULT_HTTP_TOTAL_TIMEOUT_SECONDS)
    lock_timeout = _float(env, "STATE_LOCK_TIMEOUT_SECONDS", DEFAULT_STATE_LOCK_TIMEOUT_SECONDS)
    lock_floor = 2 * (http_total + min_interval)
    if lock_timeout <= lock_floor:
        raise ConfigError(
            f"{ENV_PREFIX}STATE_LOCK_TIMEOUT_SECONDS（{lock_timeout:g}）必須大於 "
            f"2 × ({ENV_PREFIX}HTTP_TOTAL_TIMEOUT_SECONDS + "
            f"{ENV_PREFIX}MIN_REQUEST_INTERVAL_SECONDS) = {lock_floor:g}，"
            "否則正常的 session 續期期間，等待的一方就會逾時。"
        )

    cad_timeout = _float(env, "CAD_TIMEOUT_SECONDS", DEFAULT_CAD_TIMEOUT_SECONDS)
    if cad_timeout > CAD_TIMEOUT_MAX_SECONDS:
        raise ConfigError(
            f"{ENV_PREFIX}CAD_TIMEOUT_SECONDS 的值 {cad_timeout:g} 不可以大於 "
            f"{CAD_TIMEOUT_MAX_SECONDS:g} 秒（下載的工作目錄要在一小時內一定屬於已結束的行程）。"
        )

    log_level = (_get(env, "LOG_LEVEL") or DEFAULT_LOG_LEVEL).upper()
    if log_level not in _LOG_LEVELS:
        raise ConfigError(
            f"{ENV_PREFIX}LOG_LEVEL 的值 {log_level!r} 不合法，可用：{', '.join(_LOG_LEVELS)}。"
        )

    return Settings(
        data_dir=data_dir,
        auth_bind_port=bind_port,
        auth_base_url=base_url,
        min_request_interval_seconds=min_interval,
        hourly_request_cap=_int(env, "HOURLY_REQUEST_CAP", DEFAULT_HOURLY_REQUEST_CAP),
        block_cooldown_seconds=_float(
            env, "BLOCK_COOLDOWN_SECONDS", DEFAULT_BLOCK_COOLDOWN_SECONDS
        ),
        cad_timeout_seconds=cad_timeout,
        rules_eval_timeout_seconds=_float(
            env, "RULES_EVAL_TIMEOUT_SECONDS", DEFAULT_RULES_EVAL_TIMEOUT_SECONDS
        ),
        rules_memory_limit_mb=_int(env, "RULES_MEMORY_LIMIT_MB", DEFAULT_RULES_MEMORY_LIMIT_MB),
        http_connect_timeout_seconds=_float(
            env, "HTTP_CONNECT_TIMEOUT_SECONDS", DEFAULT_HTTP_CONNECT_TIMEOUT_SECONDS
        ),
        http_total_timeout_seconds=http_total,
        restore_timeout_seconds=_float(
            env, "RESTORE_TIMEOUT_SECONDS", DEFAULT_RESTORE_TIMEOUT_SECONDS
        ),
        state_lock_timeout_seconds=lock_timeout,
        log_level=log_level,
        downloads_dir_override=downloads_dir,
        trusted_rule_hashes=_rule_hashes(env),
    )


def _get(env: Mapping[str, str], name: str) -> str | None:
    """讀 MISUMI_MCP_<name>；未設定或只有空白視為未設定。"""
    raw = env.get(ENV_PREFIX + name)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _float(env: Mapping[str, str], name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = _get(env, name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{ENV_PREFIX}{name} 的值 {raw!r} 不是合法數字。") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ConfigError(f"{ENV_PREFIX}{name} 的值 {raw!r} 必須是有限的數字。")
    if value < 0 or (value == 0 and not allow_zero):
        bound = "不小於 0" if allow_zero else "大於 0"
        raise ConfigError(f"{ENV_PREFIX}{name} 的值 {raw!r} 必須{bound}。")
    return value


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    value = _optional_int(env, name, minimum=1)
    return default if value is None else value


def _optional_int(
    env: Mapping[str, str], name: str, *, minimum: int, maximum: int | None = None
) -> int | None:
    raw = _get(env, name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{ENV_PREFIX}{name} 的值 {raw!r} 不是合法整數。") from None
    if value < minimum or (maximum is not None and value > maximum):
        upper = f" 且不大於 {maximum}" if maximum is not None else ""
        raise ConfigError(f"{ENV_PREFIX}{name} 的值 {raw!r} 必須不小於 {minimum}{upper}。")
    return value


def _rule_hashes(env: Mapping[str, str]) -> frozenset[str]:
    manifest = _get(env, "RULES_MANIFEST")
    if manifest is None:
        return frozenset()
    try:
        hashes = json.loads(Path(manifest).read_text(encoding="utf-8"))
        if not isinstance(hashes, list) or not all(
            isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes
        ):
            raise ValueError("expected a JSON array of lowercase SHA-256 digests")
        return frozenset(hashes)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Invalid RULES_MANIFEST: {exc}") from exc
