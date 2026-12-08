"""CADENAS 的規則 JS：第三方程式碼，不放進 repo，測試時從 CADENAS 下載到本機快取。

repo 只保留我們自己整理的資料：`tests/fixtures/cadenas/vona/lookup/`（只留三個樣本的對應）與
`expected_vars.json`。`find_type_service.js` 與三個規則檔第一次需要時從 CADENAS 的公開靜態
路徑下載到 `tests/.cadenas-cache/vona/`（已列入 .gitignore），之後重複使用。

下載不到（沒有網路、對方回非 200）時，需要這些檔案的測試略過，其他測試不受影響。
CADENAS 更新了這些檔案時，刪掉快取資料夾即可重新下載。
"""

from __future__ import annotations

import os
import urllib.request
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent.parent
REPO_VONA = TESTS_DIR / "fixtures" / "cadenas" / "vona"
CACHE_VONA = TESTS_DIR / ".cadenas-cache" / "vona"
SOURCE_ROOT = "https://misumi-configurator-jp.partcommunity.com/23d-libs/misumi_schematic/vona/"

# 從 CADENAS 下載的檔案（相對於 vona/）。
DOWNLOADED = (
    "find_type/find_type_service.js",
    "rules/metric/34_cylinders/mgclf_asmtab.prj.js",
    "rules/metric/29_springs/c_vur.prj.js",
    "rules/metric/29_springs/c_um.prj.js",
)
_TIMEOUT_SECONDS = 30
_USER_AGENT = "misumi-mcp-tests"


def _download(rel: str, target: Path) -> None:
    request = urllib.request.Request(SOURCE_ROOT + rel, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        data = response.read()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.{os.getpid()}.part")
    partial.write_bytes(data)
    partial.replace(target)


def ensure_downloaded() -> None:
    if os.environ.get("MISUMI_MCP_TEST_LIVE_RULES") != "1":
        pytest.skip("Live CADENAS scripts require explicit opt-in", allow_module_level=True)
    """缺少的檔案從 CADENAS 下載；下載不到時略過目前的測試（或整個模組）。"""
    for rel in DOWNLOADED:
        target = CACHE_VONA / rel
        if target.is_file():
            continue
        try:
            _download(rel, target)
        except OSError as exc:
            pytest.skip(
                f"CADENAS rule files are not in the repo and could not be downloaded "
                f"({rel}: {exc})",
                allow_module_level=True,
            )


def vona_path(rel: str) -> Path:
    """vona/ 下某個檔案的本機路徑：下載的在快取，其他在 repo。"""
    if rel in DOWNLOADED:
        ensure_downloaded()
        return CACHE_VONA / rel
    return REPO_VONA / rel


def vona_files() -> dict[str, Path]:
    """假服務要提供的全部靜態檔：相對路徑 → 本機路徑。"""
    ensure_downloaded()
    files = {p.relative_to(REPO_VONA).as_posix(): p for p in REPO_VONA.rglob("*") if p.is_file()}
    files.update({rel: CACHE_VONA / rel for rel in DOWNLOADED})
    return files
