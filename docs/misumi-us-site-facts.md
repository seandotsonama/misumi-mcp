# MISUMI US integration observations

Observed December 9, 2026 for Issue #3. Initial checks used public frontend assets
and anonymous catalog/price/CAD metadata requests. Subsequent checks used the US
session and consent established by the user's manual sign-in. No account was
created and no order was placed. Credentials and account identifiers are omitted.
The Taiwan research in `misumi-site-facts.md` remains historical reference material.

## Public frontend configuration

The homepage at https://us.misumi-ec.com/ embeds `window.__APP_CONFIG__`. The inspected
build was `24e6720-GtxOPfHlfEPxdp3strcLe`; its public `_app-74d8981d7c0590f8.js`
contains the request builders. No downloaded JavaScript was executed by this review.

| Setting | Observed value |
|---|---|
| Catalog API | `https://api.us.misumi-ec.com` |
| Pricing microservice | `https://api-us.misumi-ec.com` |
| Token refresh | `https://us.mauth.misumi-ec.com` |
| Site | `https://us.misumi-ec.com` |
| Public catalog application ID | `72c49146-6b86-4155-a63c-499b00972294` |
| Catalog language | `ENG` |
| Price/auth client header | `X-Client-Program: US_EC` |
| Price/auth language header | `X-Language-Code: ENG` |
| Locale/currency | English / USD |

The application ID is a public frontend identifier, not an account secret. Requests
use the existing API shapes with US-specific hosts and parameters. No host fallback
or arbitrary hostname configuration is exposed through environment variables.

## Live anonymous checks

- `category/search`: 13 US roots; first is `mech`, Automation Components.
- `partNumber/suggest` and `type/search`: `SFJ6-100`, series `110302634310`,
  MISUMI brand `MSM1`, English name **Linear Shaft - Straight, Precision**.
- `series/search` and `partNumber/search`: English specification names, `completeFlag=1`
  for SFJ6-100. Diameter code `00000028941` and length code `00000028943` use `mm`.
  These codes differ from the Taiwan data; callers must use the US response codes.
- `sales-price-delivery/check`: USD; the captured quantity-one quote was $4.55.
  This is a test snapshot, not a current price guarantee.
- `cad/preview` for that part and CAD ID `D2`: dynamic 3D, site type `7` (RapidDesign).

`tests/fixtures/us` stores these public response snapshots. Category fields and series
HTML/images were reduced to the fields needed for parser tests; no account data is
included. Native units remain as returned; no unit conversion was introduced.

## Account and CAD boundaries

Static US frontend evidence shows the same `auth/login` body (`loginId`, `password`),
`auth/check`, `auth/logout`, and form-encoded refresh endpoint as the inherited client.
US sign-in, stored-session validation, token renewal, recorded CAD consent and
customer pricing have been verified with the user's US account.

### Successful browser request and remaining MCP failure

A signed-in Chrome download of SFJ6-100 as STEP(AP214) succeeded. The saved
`SFJ6-100_STEP.zip` was 2,455 bytes, containing `SFJ6-100.stp` (10,510 bytes).
STEP opening/closing markers and the part number were verified without executing
or rendering the file. Chrome displayed **Download complete**.

DevTools then captured another successful download:

- POST `cadDownload` returned **308** to the same-host `cadDownload/` URL.
- POST `cadDownload/` returned **200**, `Server: Vercel`, JSON keys `status`,
  `receptionCode`, `outPutPath`, and `status="1"`.
- The file host was `rd-jp-caddata.misumi-ec.com`, already allowed by the hardened
  downloader. No host additions are needed for this sample.
- JSON fields were `brandCode="MSM1"`, `productCode="SFJ6-100"`,
  `formatType="STEP_AP214"`, and `userId` (account value omitted).
- Request headers included `Accept: application/json, text/plain, */*`,
  `Content-Type: application/json`, and US Origin/Referer. There was no
  Authorization header or apparent login-session cookie in the captured request.
  This observation does not establish all requirements of the site's edge.

The public frontend's inquiry uses `cadSupplyInquiry` with `request_code`.
The client now uses explicit trailing-slash CAD paths, consistent with the site's
canonical routing, and the observed Accept header. Arbitrary redirects remain
blocked. The browser's successful response already matches the existing parser.
The previous claim that slashless paths were sufficient was incomplete: Chrome
follows a redirect that the hardened MCP intentionally does not follow.

An authenticated MCP request to the same canonical CAD URL, with the observed
Accept header and existing four-field JSON body, still returned HTTP 200 from
`AkamaiGHost` with `status="not_processed"`, `http_status=200`, and `reference`.
There was no CAD job or file. The exact rejection rule is unknown. This is before
file download, so the download allowlist is not the cause. Changing the URL and
Accept header does **not** fix automatic generation.

The HTTP client now recognizes this specific server/JSON envelope as an edge
rejection and applies the existing shared host cooldown. Other vendor JSON results
remain ordinary responses. CAD tool errors include the US product link and manual
signed-in browser download guidance. No repeated generation or polling is attempted
on rejection; reference values and browser credentials are not included in fixtures
or repository documentation.

Automatic MCP CAD download remains unresolved. Browser success is not MCP success.
No challenge solving, cookie export, proxy change, browser-fingerprint emulation,
direct backend substitution, or relaxation of network controls was introduced.
Further automatic integration needs a supported request mechanism accepted by
MISUMI's US edge; a working browser session alone does not establish that mechanism.

The public frontend also has different CADENAS proxy/orchestration code. We have
not established US compatibility for executing the inherited CADENAS rule workflow.
It remains disabled with the default empty manifest. Do not enable it merely by
reusing Taiwan-approved rule hashes. Unsupported providers and fixed reference
models return manual US product links; the server never falls back to Taiwan.

MISUMI USA's terms page is https://us.misumi-ec.com/service/info/terms/ (the old
`/contents/terms/` address redirects there). The login page links to the official
text; it does not import Taiwan consent or accept terms on the user's behalf.

US sessions and consent use new filenames and locks even when the data directory
is unchanged. The regression suite seeds valid-looking legacy Taiwan state and
fails if US startup/status/logout sends any network request based on that state.
