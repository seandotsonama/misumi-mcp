# MISUMI US integration observations

Observed December 9, 2026 for Issue #3. Only public homepage/frontend assets and
ordinary anonymous catalog/price/CAD metadata requests were read. No account was
created, no password was submitted, no terms were accepted, and no order was placed.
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
Authentication and renewal have not been exercised with a real US account.

The frontend calls `/vona2/pc/system/api/cadDownload` and `cadSupplyInquiry`
**without a trailing slash**, with the existing `brandCode`, `productCode`,
`formatType`, `userId` and subsequent `request_code` shapes. The fork now uses those
US paths and US Origin/Referer headers. The frontend accepts a ready `outPutPath`
or a `receptionCode` for polling. Live CAD generation/download remains unverified
until the user signs in and accepts the applicable terms. No download allowlist
hosts were added as part of the migration.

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
