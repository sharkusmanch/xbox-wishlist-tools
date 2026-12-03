# xbox-wishlist-tools

Turns a public Xbox wishlist into a release calendar: an ICS feed you can subscribe to from any
calendar app, plus plain-text and JSON lists of when each game unlocks.

Each event sits at the exact moment the store says the **wishlisted edition** can be played. Wishlist
a Premium edition and the event is at its early-access unlock; wishlist the Standard edition and it
is at launch. The other editions' times, the Game Pass tiers and the platforms are in the event's
details.

It reads the list anonymously from Microsoft's store endpoints, with nothing but the Python standard
library (plus `tzdata`). It never signs in, never sends credentials and never writes to your
wishlist. It is an unofficial tool, not affiliated with Microsoft.

## Requirements

Python 3.12 or newer. `tzdata` supplies time zones on systems that have no time zone database
(Windows, slim containers):

```sh
pip install -r requirements.txt
```

## Get your wishlist link

The wishlist can be read without signing in only when its visibility is **Public**.

1. Open your wishlist on xbox.com and set its visibility to **Public**.
2. Press **Share** and copy the link. It looks like this (the ID here is made up):

   ```
   https://www.xbox.com/en-US/wishlist/0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0?ocid=example
   ```

The long string after `wishlist/` is the wishlist ID. Give the tool either the whole link or just
the ID; the locale in the path, a trailing slash and everything after the `?` are ignored. The
address you see in the browser (`https://www.xbox.com/en-US/wishlist`) has no ID in it and does not
work: it has to be the link from the Share button.

Treat the link like a key to your list: while the list is Public, anyone who has the ID can read
it. Setting the list back to Private stops that, and with it this tool, which then fails (see
[Failures and warnings](#failures-and-warnings)).

## Usage

```sh
export XBOX_WISHLIST='https://www.xbox.com/en-US/wishlist/<your ID>?ocid=...'
python xwc.py --output-dir output --timezone America/Los_Angeles
```

```
3 items: 1 concrete, 1 released, 0 estimated, 1 unannounced -> output
```

| Option | Default | Meaning |
|---|---|---|
| `--wishlist ID_OR_LINK` | the `XBOX_WISHLIST` environment variable | The wishlist ID or the Share link. One of the two is required. |
| `--output-dir DIR` | `output` | Where the five data files, and `status.json`, are written; created if it does not exist. |
| `--market MARKET` | `US` | The store's market, for the catalog lookups. |
| `--locale LOCALE` | `en-US` | The store's language and region, for titles and store links. |
| `--timezone ZONE` | `UTC` | The time zone of the times written in event descriptions, as an IANA name such as `America/Los_Angeles`. The events themselves are always in UTC. |
| `--include-addons` | off | Put add-ons (DLC) on the calendar too. |

Prefer the environment variable to `--wishlist`: an ID given on the command line is visible in your
shell history and in the process list.

To keep the calendar current, run the tool on a schedule (cron, a systemd timer, a Kubernetes
CronJob) and publish `wishlist.ics` somewhere your calendar app can fetch it by URL. Every 15 minutes
or so is a reasonable rate: a run makes one wishlist request, a few catalog requests (up to 100
products each) and one Game Pass request per game that is not out yet.

## Outputs

Each run writes these five data files, and `status.json`, into the output directory:

| File | Contents |
|---|---|
| `wishlist.ics` | The calendar: one event for each game that has a date. |
| `concrete.txt` | `title`, two tabs and the unlock, one line for each product whose unlock is still to come, sorted by title. |
| `successful.txt` | The same for every product that has a date: concrete, released and estimated. |
| `wishlist.json` | Every product on the list, with what is known about it (also those with no date, and add-ons). |
| `status.json` | The outcome of the latest run, written after the data files: `outcome` (`ok` or `failed`), `error` (the failure's class name, such as `FetchError`, else `null`), `attempt_at` and `generation` (the `generated_at` of the data now in place, `null` if there is none), the times as `YYYY-MM-DDTHH:MM:SSZ`. A failed run changes only this file. It never holds the wishlist ID, a URL or a message. A usage error (status 2) writes nothing. |
| `wishlist.meta.json` | A sidecar for `wishlist.json`: `generated_at` (the run's time, `YYYY-MM-DDTHH:MM:SSZ` in UTC), `count` (the products in it) and `sha256` (of its bytes). It is moved into place after the other four, so a reader that sees a new one finds the rest already updated. |

In the text lists the unlock is `YYYY-MM-DDTHH:MMZ` (UTC) for a moment, and `YYYY-MM-DD` when the
store gives only a day:

```
Example Quest Premium Edition		2027-02-18T16:00Z
```

The lists hold only the title and the unlock, never Game Pass or other details that change often, so
a change between two runs means a game gained a date or its date or time moved. That makes
`concrete.txt` a good target for a change detector. Add-ons are listed like games; only the calendar
leaves them out.

Every product gets one of four kinds, shown as `kind` in the JSON:

| Kind | Meaning |
|---|---|
| `concrete` | The wishlisted edition has an unlock time that is still to come, on something that can be bought or pre-ordered (or, failing that, a confirmed edition or Game Pass date). |
| `released` | The unlock has passed, or the game is on sale now with no usable date. |
| `estimated` | The only date is on a listing that cannot be bought or pre-ordered yet, which may be a placeholder day. |
| `unannounced` | None of the above. There is no event, only the JSON entry. |

## What an event says

- **When.** The moment the store says the wishlisted edition unlocks. An unlock with a time of day
  is a one-hour event that starts at that instant, written in UTC so that your calendar app shows it
  in your own time zone. A day with no time (the store writes it as midnight UTC) is an all-day
  event on that date. Estimates are always all-day.
- **Title.** The store's title, plus ` (Game Pass)` when the game joins a Game Pass tier at its
  launch, and ` (date TBC)` for an estimate.
- **Details.** One fact to a line, absent facts left out: the store link; when the edition
  unlocks; other editions that unlock early (`... early access: ...`); the standard launch, when the
  wishlisted edition comes ahead of it; the Game Pass tiers and when each takes the game in;
  platforms; and `Pre-order`. Times here are in `--timezone`.
- **Identity.** Each event's UID is built from the product ID, so a date that moves updates the
  event in place instead of adding a second one.
- **Which games.** Games that are out stay on the calendar, at the moment the wishlisted edition
  came out, as long as the store still gives a date for it: a game on sale whose store dates are
  all placeholders has no event. Games with no date have no event. Add-ons are left off unless you
  pass `--include-addons`.

An event's details look like this:

```
https://www.xbox.com/en-US/games/store/x/9TEST0000001
Unlocks: Thu 18 Feb 2027, 8:00 AM PST
Standard launch: Tue 23 Feb 2027, 8:00 AM PST
Game Pass — Example Pass Ultimate: Tue 23 Feb 2027, 8:00 AM PST
Platforms: Xbox Series X|S, PC
Pre-order
```

The standard launch is worked out from the game's editions and their licence dates. Early access is
any edition that unlocks before it.

## Failures and warnings

A run either succeeds completely or changes nothing. The exit status is:

| Status | Meaning |
|---|---|
| `0` | The five data files, and `status.json`, were written. |
| `1` | The wishlist or the store could not be read, or the files could not be written. The five data files already in the output directory are left exactly as they were, so a calendar app keeps the last good one. |
| `2` | A usage error: no wishlist given, something that is not a wishlist ID, an unknown time zone. |

Status 1 comes with a message on stderr. It covers a request that still fails after three attempts
(network errors, 429 and 5xx are retried, after 2 s and then 4 s, or the server's `Retry-After` up
to 30 s); a wishlist response of a shape the tool does not know; a list with no products at all (a
cleared list or a glitch in the service must not blank your calendar); a catalog answer that holds
none of the products on the list; and a disagreement between the wishlist and the catalog about
whether a product has a release date and can be bought, which means one of them has changed its
format.

A wishlist that cannot be read answers with HTTP 401, 403 or 404, or with 500 for an ID that is
well formed but names no list. The tool then says to check that the list is Public and that the ID
comes from the Share link. For a 500 it adds that the service itself may be failing.

A gap in the data that costs one game some detail does not fail the run. It is printed to stderr as
a `warning:` line and the game is described with what is left: a product the catalog does not
return is described from the wishlist alone, a game whose base game or editions cannot be found
loses the other-edition details, and a game Game Pass does not know has no Game Pass information.
Messages name product IDs only, never the wishlist ID or a URL, so they are safe to keep in logs.

## Docker

An image is published as `ghcr.io/sharkusmanch/containers/xbox-wishlist-calendar`. It takes the same
options and writes to whatever `--output-dir` names. It runs as UID and GID 10000, so the directory
you mount must be writable by that user, for example after `sudo chown 10000:10000 output`:

```sh
mkdir -p output
docker run --rm \
  -e XBOX_WISHLIST \
  -v "$PWD/output:/output" \
  ghcr.io/sharkusmanch/containers/xbox-wishlist-calendar:latest \
  --output-dir /output --timezone America/Los_Angeles
```

`-e XBOX_WISHLIST` with no value passes on the variable from your shell, so the ID stays off the
command line.

## Private wishlists

**Not implemented.** If the list is private, the anonymous read is refused and the tool stops with
status 1. Reading a private list takes a signed-in Microsoft account. The route below was tried by
hand in October 2026; it is not part of this tool, has no tests here, and is written down so you
know what it involves and which part of the tool it would replace. Only the source of the list
changes: the response has the same shape.

1. **Sign in with your own app.** Register an app in Microsoft Entra ("Personal Microsoft accounts
   only", public client) and run the device-code flow against
   `https://login.microsoftonline.com/consumers/oauth2/v2.0` (`/devicecode`, then `/token`), with the
   scope `XboxLive.signin`, plus `offline_access` for a run nobody attends. The code is entered at
   `https://www.microsoft.com/link`.
2. **Get an Xbox Live user token.** `POST https://user.auth.xboxlive.com/user/authenticate` with the
   header `x-xbl-contract-version: 1` and a body with `RelyingParty` `http://auth.xboxlive.com`,
   `TokenType` `JWT` and `Properties` `{"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
   "RpsTicket": "d=<access token>"}`.
3. **Get an XSTS token for the store.** `POST https://xsts.auth.xboxlive.com/xsts/authorize` with the
   same header and a body with `RelyingParty` **`http://mp.microsoft.com/`**, `TokenType` `JWT` and
   `Properties` `{"UserTokens": ["<user token>"], "SandboxId": "RETAIL"}`. The relying party matters:
   the `http://xboxlive.com` token the Xbox Live APIs use is the wrong audience for the store.
4. **Read the list.** `GET https://emerald.xboxservices.com/xboxcomfd/wishlist/default?locale=en-US&details=true`
   with `Authorization: XBL3.0 x=<userhash>;<XSTS token>` and the same `X-MS-API-Version` and `MS-CV`
   headers as the anonymous read. `default` takes the place of the ID.

If you build it: use your own app registration, never a client ID borrowed from a Microsoft product
and never a scripted password login; keep its tokens in a store of their own, and save each new
refresh token atomically when it is issued, since refresh tokens rotate; keep them out of any
directory you publish; and alert when the sign-in is lost. The store token can also add and remove
wishlist items and change the list's visibility, so treat it as sensitive.

## Limitations

- **No year, quarter or month.** Microsoft stores either an exact instant or a placeholder for "no
  date". A game announced only for "2027" has no date to show: it is `unannounced`, or `estimated`
  when its listing carries a placeholder day. Treat a `(date TBC)` event as a guess.
- **Undocumented services.** The wishlist and Game Pass come from xbox.com's own store API
  (`emerald.xboxservices.com`), and the catalog is Microsoft's Display Catalog. None of it is a
  documented, supported API, and it can change without notice. The tool fails with status 1,
  leaving the last calendar in place, on the changes it checks for: a response of the wrong shape,
  a catalog answer that holds none of the list, or a product the wishlist dates that the catalog
  gives no unlock time or nothing to buy for. A change those checks miss can still put a wrong date
  on the calendar.
- **One market tested.** It was written and checked against the US store (`US`, `en-US`). Other
  markets and locales are passed through to the services, but dates, editions and availability vary
  by market and nothing here checks them.
- **One list per run**, read-only.

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

The tests run offline against invented products. CI runs them on Python 3.12 and 3.14.

## Licence

MIT. See `LICENSE`.
