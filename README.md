# MISUMI US MCP — hardened fork

An MCP server for the [MISUMI US catalog](https://us.misumi-ec.com/): search parts,
read specifications, configure part numbers, check USD prices and availability,
and download supported CAD formats. This fork is based on
[jasoncychueh/misumi-mcp](https://github.com/jasoncychueh/misumi-mcp), originally
written for MISUMI Taiwan. The original MIT license and attribution are retained.

The server uses the site's JSON APIs and client-side throttling. If a service blocks
a request, the server stops and reports the cooldown; it does not bypass challenges.
Passwords are entered by the user on a local sign-in page and never pass through MCP.

## Install this fork

Requires macOS/Linux and Python 3.11+. Read [SECURITY.md](SECURITY.md) for the
security boundaries. The upstream PyPI package does **not** contain the US changes
or this fork's security fixes. Do not install it with `uvx misumi-mcp`.

Clone this fork into a dedicated directory, check out a reviewed commit, then run:

```sh
uv sync --locked --no-dev
uv run --locked --no-dev --project /absolute/path/to/misumi-mcp misumi-mcp
```

For Codex, register the already installed executable from that pinned checkout:

```sh
codex mcp add misumi -- /absolute/path/to/misumi-mcp/.venv/bin/misumi-mcp
```

Restart the MCP connection after changing its configuration. Keeping the installed
checkout separate from a development checkout prevents edits from changing the
running server. Updates require reviewing and explicitly selecting another commit.

## US scope and migration

All production catalog, pricing, authentication and product URLs target MISUMI US.
There is no region switch or fallback to Taiwan. Tool descriptions and the local
sign-in page are in English. Prices include their currency; US responses use USD.
Specifications retain the site's native units, so an inch dimension must not be
silently interpreted as millimeters or vice versa. US specification codes can differ
from Taiwan codes even for the same series; obtain codes from the US tool responses.

US credentials and consent use `session-us.json` and `terms-us.json`, with separate
locks. Legacy `session.json` and `terms.json` are ignored and left untouched even
when `MISUMI_MCP_DATA_DIR` is unchanged. Sign in with a US account and review the US
terms again. Do not copy Taiwan tokens or consent into the US files.

Anonymous US categories, part lookup, configuration, CAD metadata and USD pricing
were verified on December 9, 2026. US sign-in, stored-session validation, CAD consent
and customer pricing were subsequently verified, including token renewal.
Signed-in Chrome successfully downloaded the sample STEP file. Automatic MCP
downloads still receive `not_processed` from the US site's Akamai edge before a
job ticket or file URL is returned. The client uses the canonical trailing-slash
CAD endpoints, recognizes this rejection, applies a host cooldown, and returns
the product link for manual browser download. Automatic CAD remains unresolved.
See [US observations](docs/misumi-us-site-facts.md) for the investigation and limits.

## Tools

| Tool | Purpose | Login needed |
|---|---|---|
| `browse_categories` | Browse the English US category tree | No |
| `search_parts` | Search by keyword, part number, category or specification filters | No |
| `get_series` | Read specifications, choices, native units and numeric ranges | No |
| `resolve_part_number` | Select specifications and obtain a complete part number | No |
| `get_price` | Return currency, unit/quantity prices, shipping days and availability | No; customer pricing needs login |
| `download_cad` | Download SolidWorks or STEP AP214 CAD, or return manual US links | Yes, plus applicable consent |
| `login` | Return a local page for the user to sign in and review terms | — |
| `logout` | Delete the US session and notify MISUMI US | — |
| `get_login_status` | Check the US session, expiration and consent | — |

Typical flow: search → get series → resolve part number → price or CAD.
Unsupported CAD providers return a manual-download result and a US product link.
Automatic CADENAS rule execution remains disabled without independently reviewed
script hashes. RapidDesign and SMC adapters retain automatic download support,
subject to the existing allowlist and account-dependent validation noted above.

## Sign in

1. Ask the agent to call `login` and open the returned local URL.
2. Enter your **MISUMI US** login ID and password in the browser. Review the linked
   terms and select only those you accept; consent can be added later by signing in again.
3. Ask the agent to check `get_login_status`.

The page binds to `127.0.0.1` and uses a random URL identifier. Passwords are forwarded
once over HTTPS to MISUMI US and are not saved or logged. US session/renewal tokens
are saved as plaintext in owner-only files, not encrypted in Keychain. Logout removes
the saved US session; consent remains associated with its account. Multiple local
server processes can share the same private data directory.

## Configuration

All variables are optional. The default data directory on macOS is
`~/Library/Application Support/misumi-mcp`; Linux uses
`$XDG_DATA_HOME/misumi-mcp` or `~/.local/share/misumi-mcp`. Windows is not supported
by this fork's POSIX file-permission policy.

| Variable | Default | Purpose |
|---|---|---|
| `MISUMI_MCP_DATA_DIR` | Platform user-data directory | Private session, consent and throttle state |
| `MISUMI_MCP_DOWNLOADS_DIR` | `<data_dir>/downloads` | Separate CAD output directory |
| `MISUMI_MCP_AUTH_BIND_PORT` | Random local port | Requires AUTH_BASE_URL if set |
| `MISUMI_MCP_AUTH_BASE_URL` | Local loopback URL | Requires AUTH_BIND_PORT if set |
| `MISUMI_MCP_MIN_REQUEST_INTERVAL_SECONDS` | `1.0` | Minimum interval between requests |
| `MISUMI_MCP_HOURLY_REQUEST_CAP` | `300` | Rolling hourly request limit |
| `MISUMI_MCP_BLOCK_COOLDOWN_SECONDS` | `900` | Per-host cooldown after blocking |
| `MISUMI_MCP_CAD_TIMEOUT_SECONDS` | `60` | Total CAD operation deadline |
| `MISUMI_MCP_RULES_MANIFEST` | Unset | Reviewed SHA-256 hashes; absent means no remote rule execution |
| `MISUMI_MCP_RULES_EVAL_TIMEOUT_SECONDS` | `10` | Rule evaluation time limit |
| `MISUMI_MCP_RULES_MEMORY_LIMIT_MB` | `256` | Rule evaluation memory limit |
| `MISUMI_MCP_HTTP_CONNECT_TIMEOUT_SECONDS` | `10` | Connection timeout |
| `MISUMI_MCP_HTTP_TOTAL_TIMEOUT_SECONDS` | `30` | HTTP request timeout |
| `MISUMI_MCP_RESTORE_TIMEOUT_SECONDS` | `15` | Background session restoration timeout |
| `MISUMI_MCP_STATE_LOCK_TIMEOUT_SECONDS` | `90` | Must exceed twice the HTTP timeout plus request interval |
| `MISUMI_MCP_LOG_LEVEL` | `INFO` | Logging to stderr only |

Keep state outside shared, synchronized or agent-accessible workspaces. Downloaded
CAD can use a separate directory. The default loopback login is recommended; remote
relays need HTTPS and a trusted relay. Inherited HTTP proxy settings are ignored.
DNS results must be public. CAD downloads require HTTPS port 443 and an exact
approved hostname; redirects are disabled. New hosts require a reviewed code change.

## Development

```sh
uv sync --locked
uv run --locked ruff check .
uv run --locked pytest -q
```

CI runs lint and offline regression tests on Linux and macOS. Historical Taiwan
response fixtures remain parser regression inputs; they are not used at runtime.
US fixtures and regional isolation tests cover this migration. Live CADENAS tests
remain opt-in via `MISUMI_MCP_TEST_LIVE_RULES=1` and are not part of normal validation.
Automatic upstream PyPI publishing is disabled.

MIT license: [LICENSE](LICENSE).
