"""Security regression tests use local files, synthetic JS, and mocked DNS only."""

import hashlib
import json
import os
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiohttp.resolver import ThreadedResolver

from fakes import make_state
from misumi_mcp.api.errors import UpstreamError
from misumi_mcp.api.network_policy import PublicResolver, validate_download_url
from misumi_mcp.cad.models import RuleEngineUnavailable, RuleEvaluationFailed
from misumi_mcp.cad.rules import RuleEvaluator
from misumi_mcp.config import ConfigError, load_settings


async def test_state_private_even_with_permissive_umask(tmp_path, monkeypatch):
    state = make_state(tmp_path / "state", "session-us.json", "session-us.lock")
    original_replace = os.replace
    modes = []

    def observe(src, dst):
        modes.append(os.stat(src).st_mode & 0o777)
        return original_replace(src, dst)

    monkeypatch.setattr(os, "replace", observe)
    mask = os.umask(0)
    try:
        await state.update(lambda _: {"session_id": "synthetic-secret"})
        path = tmp_path / "state" / "session-us.json"
        assert modes == [0o600]
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert (path.parent / "locks").stat().st_mode & 0o777 == 0o700
        path.chmod(0o644)
        assert await state.read() == {"session_id": "synthetic-secret"}
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(mask)
        state.close()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
async def test_state_refuses_linked_files(tmp_path, link):
    victim = tmp_path / "victim"
    victim.write_text('{"secret": "untouched"}')
    state = make_state(tmp_path / "state", "session-us.json", "session-us.lock")
    path = tmp_path / "state" / "session-us.json"
    if link == "symlink":
        path.symlink_to(victim)
    else:
        os.link(victim, path)
    try:
        with pytest.raises(OSError):
            await state.read()
        assert victim.read_text() == '{"secret": "untouched"}'
    finally:
        state.close()


@pytest.mark.parametrize(
    "url",
    [
        "http://rd-jp-caddata.misumi-ec.com/a.zip",
        "https://127.0.0.1/a.zip",
        "https://169.254.169.254/a.zip",
        "https://rd-jp-caddata.misumi-ec.com.evil.test/a.zip",
        "https://rd-jp-caddata.misumi-ec.com@evil.test/a.zip",
        "https://user:password@rd-jp-caddata.misumi-ec.com/a.zip",
        "https://rd-jp-caddata.misumi-ec.com:8443/a.zip",
        "file:///etc/passwd",
        "https://rd-jp-caddata.misumi-ec.com/a.zip#fragment",
    ],
)
def test_untrusted_download_destinations_rejected(url):
    with pytest.raises(UpstreamError):
        validate_download_url(url)


def test_known_download_destination_allowed():
    validate_download_url("https://rd-jp-caddata.misumi-ec.com/prod/a.zip?signature=abc")


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "fc00::1"])
async def test_dns_rebinding_to_private_address_rejected(monkeypatch, ip):
    monkeypatch.setattr(ThreadedResolver, "resolve", AsyncMock(return_value=[{"host": ip}]))
    resolver = PublicResolver()
    try:
        with pytest.raises(OSError, match="non-public"):
            await resolver.resolve("rd-jp-caddata.misumi-ec.com")
    finally:
        await resolver.close()


async def test_public_dns_result_retained(monkeypatch):
    addresses = [{"host": "1.1.1.1"}]
    monkeypatch.setattr(ThreadedResolver, "resolve", AsyncMock(return_value=addresses))
    resolver = PublicResolver()
    try:
        assert await resolver.resolve("approved.test") is addresses
    finally:
        await resolver.close()


async def test_rules_disabled_without_manifest(tmp_path):
    rules = RuleEvaluator(load_settings({"MISUMI_MCP_DATA_DIR": str(tmp_path)}))
    with pytest.raises(RuleEngineUnavailable, match="approved"):
        async with rules.session():
            pytest.fail("worker must not start")
    assert rules.active_workers == 0


SERVICE = """/*! jQuery v synthetic */
/**** */
function findType(pn) { return 'TYPE'; }
if (window.HOSTNAME !== undefined) { onPN(); }"""
LOOKUP = "var LOOKUP = {TYPE: ['metric/demo/part.prj', 'rule']};"
RULE = "var m = {run: function(){}, build: function(){return {vars: {L: '10'}}}};"


@pytest.mark.parametrize("tamper", [None, "load_service", "lookup", "run_rule"])
async def test_only_approved_script_bytes_reach_engine(tmp_path, tamper):
    settings = replace(
        load_settings({"MISUMI_MCP_DATA_DIR": str(tmp_path)}),
        trusted_rule_hashes=frozenset(
            hashlib.sha256(s.encode()).hexdigest() for s in [SERVICE, LOOKUP, RULE]
        ),
    )
    rules = RuleEvaluator(settings)

    async def run():
        async with rules.session() as worker:
            await worker.load_service(SERVICE + (" " if tamper == "load_service" else ""))
            assert await worker.find_type("PART") == "TYPE"
            assert await worker.lookup(LOOKUP + (" " if tamper == "lookup" else ""), "TYPE")
            assert await worker.run_rule(
                RULE + (" " if tamper == "run_rule" else ""), "PART", "TYPE", "metric/demo/part.prj"
            ) == {"L": "10"}

    if tamper:
        with pytest.raises(RuleEvaluationFailed, match="unapproved_rule"):
            await run()
    else:
        await run()
    assert rules.active_workers == 0


def test_manifest_validation_and_safe_defaults(tmp_path):
    manifest = tmp_path / "rules.json"
    manifest.write_text(json.dumps([hashlib.sha256(SERVICE.encode()).hexdigest()]))
    settings = load_settings({"MISUMI_MCP_RULES_MANIFEST": str(manifest)})
    assert len(settings.trusted_rule_hashes) == 1
    assert not settings.allow_private_network
    assert not settings.use_env_proxy
    manifest.write_text('["invalid"]')
    with pytest.raises(ConfigError):
        load_settings({"MISUMI_MCP_RULES_MANIFEST": str(manifest)})
