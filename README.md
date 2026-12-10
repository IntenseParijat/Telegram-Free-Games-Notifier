# Telegram Free Games Notifier

A multi-store, multi-platform giveaway notifier for Telegram. It discovers time-limited, normally paid full-game offers from PC stores, consoles and mobile storefronts, verifies offers against official store pages where supported, and posts new eligible offers once.

**This is not an Epic-only notifier.** Current discovery includes Steam, Epic Games Store, GOG, itch.io, STOVE, PlayStation, Xbox, Nintendo Switch, Android, iOS and other storefront labels exposed by the configured feeds. Coverage depends on what the upstream sources publish; no single feed provides a complete catalogue of every giveaway.

## What it monitors

| Source | Stores / platforms covered | How offers are discovered and checked |
| --- | --- | --- |
| **FreeGameRadar** | Steam, PlayStation, Xbox | Paginated platform feeds provide discovery. Epic aggregator rows are not treated as proof of an Epic giveaway. |
| **Epic Games Store** | PC, Android and iOS | PC offers come from Epic's official promotions feed. Mobile offers come from Epic's separate storefront Claim feed. Both must show an active zero-price claim and a positive normal price. |
| **GamerPower** | Broad PC, console and mobile store coverage; dedicated GOG, Android and iOS filters | The all-platform `type=game` feed complements store feeds. Records need a positive advertised value, valid claim URL and future expiry. Dedicated filters are also queried for GOG and mobile. |
| **itch.io** | Downloadable PC games | The active-sales index is only candidate discovery. Each game must pass its official `/data.json` price, sale-rate, expiry and downloadable-native-build checks. Configured direct watches are also checked. |
| **STOVE** | STOVE PC games | A third-party price monitor discovers candidate full games. Each candidate is checked against the official STOVE product page for a current 100%-off offer and a positive former price. |
| **RSS / Atom** | Stores and devices represented by the configured feeds | LootScraper and SaveSpawn provide independent discovery. Entries need explicit free/giveaway evidence, a positive normal price, a future expiry and a supported store link. Epic and STOVE entries are rechecked on their official pages. |
| **Direct product watchlist** | Currently configured Epic, STOVE, itch.io and Steam product URLs | Products in `STORE_PRODUCT_WATCHLIST` are rechecked live every scan. A URL in the list never makes an offer eligible by itself. |

### Store and platform notes

- **Steam:** FreeGameRadar and the configured RSS sources can discover offers. The direct watchlist also checks a specific Steam free-to-keep offer. The special DLC exception is restricted to that explicitly configured offer after the official Steam page confirms the price, title, dates and free-to-keep wording; ordinary DLC remains excluded.
- **Epic Games Store:** The official PC promotions feed and separate Android/iOS storefront feed are used. An Epic listing discovered through a third party must be confirmed by Epic before it can be posted. If Epic blocks its product HTML with HTTP 403, the notifier falls back to Epic's public catalogue GraphQL endpoint.
- **GOG:** GamerPower's documented GOG filter is checked independently. The returned record must identify GOG, represent a full game, have a positive normal value, a valid claim redirect and an unexpired end date.
- **itch.io:** A 100%-off label alone is insufficient. The live amount must be exactly zero, the original price must be positive, the sale must be active, and a downloadable native build must be verified. HTML5/browser-only titles and paid discounts such as 90% off are excluded.
- **STOVE:** The price-monitor site is an unofficial discovery aid, not the final authority. Only a candidate whose official STOVE product page currently confirms 100% off can qualify. When STOVE does not publish an expiry timestamp, the notifier does not invent one; it checks the live official price again on later scans.
- **Other storefronts:** The GamerPower all-platform feed and configured RSS feeds may identify Prime Gaming, Ubisoft Connect, EA app, Battle.net, Nintendo Switch, DRM-Free and other labels. These are accepted only when they satisfy the applicable feed eligibility checks. A store appearing in a platform list does not mean every promotion on that store is covered.

## Setup

1. Create a Telegram API application at [my.telegram.org](https://my.telegram.org).
2. Generate a Telethon StringSession (instructions below).
3. Add these repository secrets under **Settings → Secrets and variables → Actions**:

   | Secret | Value |
   | --- | --- |
   | `TELEGRAM_API_ID` | Numeric Telegram API ID |
   | `TELEGRAM_API_HASH` | Telegram API hash |
   | `TELEGRAM_SESSION` | Telethon StringSession |
   | `TELEGRAM_CHANNEL` | Destination channel username or numeric ID, e.g. `@IntenseGaming` |
   | `FREEGAMERADAR_API_KEY` | Optional FreeGameRadar API key |

4. Make the Telegram account used for the session an administrator of the destination channel with permission to post.
5. Review `config.py` and enable GitHub Actions.
6. Use **Actions → Free Game Notifier → Run workflow** for an immediate manual scan.

Optional repository variable: `FREEGAMERADAR_API_LIMIT`. Leave it unset for the default page size (100 with an API key, 25 without one). Set it to `200` only when the FreeGameRadar key is on its Pro tier.

## Generate a Telethon StringSession

A StringSession allows GitHub Actions to authenticate through Telethon without an interactive login on every run.

### Get Telegram API credentials

1. Sign in at [my.telegram.org](https://my.telegram.org).
2. Open **API development tools**.
3. Create an application if necessary.
4. Copy the numeric `api_id` and `api_hash`.

### Generate the session on Windows

Install Telethon:

```powershell
py -m pip install --upgrade pip
py -m pip install --upgrade Telethon
```

Download [generate_string_session.py](https://github.com/IntenseParijat/Telegram-Free-Games-Notifier/blob/main/generate_string_session.py), enter your API ID and API hash, then run:

```powershell
py generate_string_session.py
```

Enter your phone number including country code, the login code sent by Telegram, and your two-step verification password if enabled. Copy the complete StringSession output into the `TELEGRAM_SESSION` repository secret.

A StringSession is effectively a login credential. Never commit it or share it. If it is exposed, revoke the session from Telegram **Settings → Devices / Active Sessions** and generate a replacement.

## Configuration

Edit `config.py`:

| Setting | Default | Purpose |
| --- | --- | --- |
| `SEND_EXISTING_ON_FIRST_RUN` | `True` | On a genuinely new state file, post the current eligible catalogue (`True`) or silently seed it (`False`). |
| `RUN_INTERVAL_HOURS` | `6` | Minimum hours between successful notifier scans. The hourly workflow heartbeat reads this value from `config.py`. |
| `TELEGRAM_CHANNEL_TAG` | `@IntenseGaming` | First footer line. Set to `""` to disable. |
| `TELEGRAM_FOOTER` | `Powered By [Intense Network](t.me/IntenseNetwork)` | Second footer line. Set to `""` to disable. |
| `STORE_PRODUCT_WATCHLIST` | See `config.py` | Official product URLs checked on every actual scan. |
| `FREE_GAME_RSS_FEEDS` | LootScraper and SaveSpawn | Independent RSS/Atom discovery feeds. |
| `DISPLAY_FIELDS` | See `config.py` | Controls which supported metadata fields appear in Telegram captions. |

### First-run behaviour

- `False`: the first complete scan records the current eligible offers as the baseline without posting them.
- `True`: the first complete scan posts currently eligible offers and records them to prevent repeats.

The repository already contains `data/seen_games.json`. It stores offers that have been delivered so they are not reposted. Do not delete or replace it unless you intentionally want to reset duplicate tracking. Changing `SEND_EXISTING_ON_FIRST_RUN` after the state file has been populated does not replay old offers.

### Direct product watches

Add entries to `STORE_PRODUCT_WATCHLIST` when a known promotion is not reliably found by general feeds. Supported store handlers currently include Epic, STOVE, itch.io and Steam. Each handler applies its own official-page checks. Store-specific fields (for example Steam package ID, expected title and offer window, or itch.io native-platform evidence) must be supplied only when they can be verified. A watchlist entry is a discovery aid, not an eligibility override.

### Adding RSS / Atom feeds

Add a feed object with a human-readable `name` and valid HTTP(S) `url` to `FREE_GAME_RSS_FEEDS`. The feed must expose enough information to identify a full game, the store/platform, a positive normal price, a valid store URL and a future expiry, together with explicit free/giveaway wording. Epic and STOVE candidates receive additional official-page verification. RSS data for other supported stores is still treated as discovery evidence and is subject to the feed's own metadata quality; do not add untrusted feeds.

## Automatic timer and recovery

The previous six-hour cron depended on GitHub delivering one scheduled event at each exact six-hour slot. GitHub Actions schedules are best-effort: under platform load, events can be delayed or dropped. The current workflow uses a more resilient two-part timer. Change `RUN_INTERVAL_HOURS` in `config.py` to change the minimum interval between scans:

1. **Hourly heartbeat:** GitHub Actions starts a lightweight workflow check at minute 37 of every UTC hour (minute 7 in India Standard Time).
2. **Six-hour scan guard:** the notifier itself runs only when at least six hours have elapsed since the last successful scan. The timestamp is saved in `data/scheduler_state.json`.

This means the expensive store/API scan remains on a roughly six-hour cadence rather than running every hour. If a scheduled event is missed, the next hourly heartbeat can pick up the overdue scan. The scan timestamp advances only after the notifier step succeeds; failed scans remain due and can be retried on the next heartbeat.

**Manual Run workflow always bypasses the timer guard** and performs a scan immediately. A successful manual scan also resets the six-hour timer. Push-triggered validation does not send Telegram messages unless `RUN_NOTIFIER_ON_PUSH=true` or the commit message contains `[deliver-games]`.

GitHub can still delay or drop scheduled events, so no GitHub-only cron can guarantee an exact execution time. The hourly heartbeat reduces the recovery window; it cannot override a GitHub Actions scheduling outage. Scheduled workflows run from the repository's default branch and the workflow must remain enabled.

## Telegram message format

The default caption order is:

1. Game title
2. Description (when available)
3. Platform
4. Get-the-game claim link
5. Offer expiry (when published)
6. Configured footer lines

The configured footer currently renders as:

```text
@IntenseGaming
Powered By Intense Network
```

The notifier supports plain footer text and Markdown-style links, converting them to Telegram-supported HTML. Category, prices, discount percentages, internal IDs and timestamps are intentionally not displayed by the default `DISPLAY_FIELDS` settings.

For photos, the caption is kept within Telegram's caption limit. If the description is too long, only complete sentences ending in periods are retained; it is not cut mid-sentence. If an image is disabled or cannot be uploaded, the notifier falls back to a text message and applies the text-message length limit.

## Eligibility and duplicate protection

An offer must be a time-limited full game that is currently free to claim/keep and normally had a positive price. The notifier rejects paid discounts, permanent free-to-play titles, free weekends, subscription-only catalogue access, demos, browser-only itch.io games, ordinary DLC, loot, beta access, missing/invalid expiry data where required, and offers that have already expired or have not started.

The only configured exception is an explicitly allowlisted Steam free-to-keep DLC offer, and it must pass the strict official Steam page verifier. That exception does not make other DLC eligible.

When the same campaign arrives from different discovery sources, the notifier merges matching records by normalized title, store family and offer window, preferring higher-trust store data. Mobile offers reported by both Epic and GamerPower are deduplicated by normalized title and expiry, with Android/iOS labels combined where appropriate.

An offer key is written to `data/seen_games.json` only after Telegram confirms that message was sent. The workflow commits changed duplicate state after a run. If a send fails, that offer remains pending for a later run. A partial source scan can still deliver verified offers it found; incomplete source coverage is logged so the next scan can retry.

## Source coverage and reliability details

- **FreeGameRadar pagination:** requests the supported page size for the configured API tier, continues through pages, and detects repeated pages / repeated IDs rather than looping forever.
- **Source isolation:** store feeds are queried independently. A failing source is logged and marked incomplete without preventing other stores from being checked.
- **Official verification:** Epic, STOVE, itch.io and configured direct-watch products have store-specific verification; third-party aggregator entries do not automatically override official store evidence.
- **Retry handling:** transient HTTP failures and rate limits use bounded retries and backoff. Telegram flood waits are handled separately.
- **State safety:** duplicate tracking is written atomically, and the workflow rebases state updates against the latest `main` before pushing to avoid silently overwriting concurrent changes.
- **Run diagnostics:** GitHub Actions logs include source-level counts, rejected-offer reasons, scan completeness and Telegram delivery results.

## Local run

Install dependencies and run the notifier from the repository root:

```powershell
py -m pip install --upgrade pip
py -m pip install --upgrade -r requirements.txt
py notifier.py
```

Set the same environment variables used by GitHub Actions before running locally. Never put Telegram credentials or the StringSession in committed source files.

## Runtime summary

- Scans multiple PC stores, console stores and mobile storefronts; it is not limited to Epic.
- Combines official storefront APIs, FreeGameRadar, GamerPower, itch.io, STOVE, RSS/Atom feeds and configured direct product watches.
- Sends only new eligible offers and stores duplicate keys only after confirmed Telegram delivery.
- Uses an hourly GitHub Actions heartbeat with a six-hour successful-scan interval and an immediate manual-run override.
- Provides bounded retries, rate-limit handling, per-source failure isolation, regression tests and duplicate-state recovery.
