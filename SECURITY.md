# Security boundaries of this fork

The fork hardens upstream commit cc060abd9af5bcd018c26f95ec2e1b38b17d1fd1.
It does not establish that every dependency or downloaded CAD document is safe.

## Local credentials

State and lock directories are owned by the current user and restricted to mode
0700. Existing state files are restricted to 0600 when read; writes use exclusive
0600 temporary files and atomic replacement. Symlinked state paths and files with
multiple hard links are rejected. Existing directories must belong to the caller.
Use a dedicated, private data directory, never a shared or synchronized folder.

Session and renewal tokens remain plaintext JSON, not Keychain-encrypted. These
permissions protect against other OS accounts, not administrators, malware or AI
tools running as the same user, or unrestricted backups. Keep the data directory
outside the agent's accessible workspace; use MISUMI_MCP_DOWNLOADS_DIR for CAD output.
This implementation requires POSIX permissions and fails closed on Windows.

## Downloaded JavaScript

Without an approval manifest, automatic CADENAS rule execution is disabled and
models use a manual-download response. RapidDesign and SMC do not require those
rules and retain automatic downloads.

MISUMI_MCP_RULES_MANIFEST may point to a local JSON array of lowercase SHA-256
hashes. Approve a hash only after independently reviewing the corresponding script.
The hash covers the exact UTF-8 encoding of the source text, before transformation
or evaluation. Every service, lookup and rule script is checked before being sent
to the worker; changed or unknown scripts fail closed. Never automatically accept
new hashes after an upstream change. No production scripts are approved by this PR.

Approved scripts still execute in V8 with resource limits and without Python
callbacks. The worker receives a minimal environment, without inherited credentials.
It is not an OS sandbox: a V8 escape remains a risk. Use OS isolation if enabling
reviewed external rules on a sensitive machine.

## Network policy

CAD downloads accept HTTPS port 443 only, with no userinfo or fragment, from:

- rd-jp-caddata.misumi-ec.com
- misumi-configurator-jp.partcommunity.com
- webassistants.partcommunity.com

Redirects remain disabled. DNS results are checked by the connector's resolver,
which passes the checked addresses to the connection. Private, reserved and multicast
addresses are rejected. All production requests use direct connections, ignoring
inherited proxies. New vendor download hosts require a reviewed code change.

## Installation and dependencies

Use Python 3.11+ and a reviewed commit of this fork with `uv sync --locked` and
`uv run --locked --project /absolute/path/to/checkout misumi-mcp`. Do not use
`uvx misumi-mcp`: that installs upstream, not this fork. filelock is updated to
4.3.3, and the committed lockfile pins resolved dependencies. Locking does not
prevent dependency vulnerabilities; re-audit before dependency upgrades.

The upstream tag-triggered PyPI publisher is removed. CI performs lint and offline
tests, with read-only repository permissions, on macOS and Linux.

## Tests and remaining limits

Tests use synthetic JavaScript and fake local HTTP servers. Private-network and
unrestricted-script injection exists only in programmatically constructed test
settings; environment configuration cannot enable it. Live CADENAS fixtures require
explicit MISUMI_MCP_TEST_LIVE_RULES=1, including when cached. Do not enable that switch
as part of normal validation.

US catalog queries, configuration, CAD metadata and anonymous USD prices were checked
on December 9, 2026. US login and customer pricing were subsequently validated;
token renewal and successful CAD downloads remain unverified. The sample STEP
request returned `not_processed` before any file URL was available. Remote
login relays remain an advanced feature: use HTTPS and a trusted relay; the inherited
HTTP relay option is not suitable for credentials. The safest setup is the default
loopback login page. CAD files should still be treated as untrusted documents.

## US migration

Production requests use MISUMI US. `session-us.json` / `terms-us.json` and separate
locks isolate US accounts from legacy Taiwan state, including with a shared data
directory. Legacy files are never imported or deleted. Existing download-host and
public-address restrictions are unchanged. CADENAS remains disabled by default;
US compatibility of the inherited rule workflow has not been established. Do not
reuse a Taiwan approval manifest as evidence of US CAD compatibility.
