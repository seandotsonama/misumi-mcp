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
US sign-in, stored-session validation, recorded CAD consent and customer pricing
have since been verified with the user's US account. Token renewal remains unverified.

The frontend calls `/vona2/pc/system/api/cadDownload` and `cadSupplyInquiry`
**without a trailing slash**, with the existing `brandCode`, `productCode`,
`formatType`, `userId` and subsequent `request_code` shapes. The fork now uses those
US paths and US Origin/Referer headers. The frontend accepts a ready `outPutPath`
or a `receptionCode` for polling. The authenticated CAD attempt failed as detailed
below; successful generation/download remains unverified. No download allowlist
hosts were added as part of the migration. A body containing `userId` does not prove
that the US service needs no browser session or other request context. The inherited
client sends no cookies or Authorization header to this same-origin endpoint.

### CAD failure investigation

- The normal Chrome product page for SFJ6-100 eventually loaded its CAD format
  selector, including STEP(AP214). Chrome was signed out and displayed an email
  field and reCAPTCHA notice for the guest download flow. No guest submission was
  made; this does not establish whether a signed-in browser download works.
- An ordinary POST to `/vona2/pc/system/api/cadFormatList` returned HTTP 308 to
  `/vona2/pc/system/api/cadFormatList/`. An explicit request to that same-host
  canonical path returned HTTP 200 from `Vercel` with a format list confirming
  `STEP_AP214` and `SW`. Automatic redirect following remained disabled.
- A signed-in MCP STEP request to `cadDownload` returned HTTP 200, JSON
  `status=not_processed`, embedded `http_status=200`, and a `reference` field.
  There was no `receptionCode` or `outPutPath`. The reference value was not logged.
- A diagnostic request to `cadDownload/` produced the same response, with
  `Server: AkamaiGHost`. Changing the trailing slash did not solve the failure;
  no production routing change was made on that basis.
- This points to rejection at the site's edge or behind it before a CAD job/file
  is returned. The response does not reveal the exact rule or establish whether
  missing browser context, service policy, or another upstream condition caused it.
  No file download was attempted, so this failure is not from the hardened
  download-host allowlist. The format code is confirmed by the live format list.

After the user signed in to the US website, the same Chrome product page successfully
generated and downloaded STEP(AP214). The download was `SFJ6-100_STEP.zip` (2,455
bytes), containing `SFJ6-100.stp` (10,510 bytes). The STEP opening/closing markers and
matching part number were verified without executing or rendering the file. Chrome
also displayed Download complete. This confirms that this account, part and format
can download through the normal signed-in website.

At the same time, the MCP reported `logged_in=true` with no missing CAD terms, but
its STEP request still returned `not_processed`. Browser and MCP sessions are
separate. This narrows the remaining issue to the MCP request path/context; it does
not establish which missing header, session requirement or edge policy is responsible.
Successful browser download is not validation of automatic MCP CAD downloads.

Keep the existing network and credential boundaries; do not treat
`not_processed` as success or work around a challenge. No challenge-solving,
cookie transfer, proxy change, or direct backend substitution was attempted.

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
