# Position Control Dashboard

A dark green multi-user Python dashboard for conservative position sizing, MariaDB trade storage, Binance Spot price charts, passwordless email login, and automatic stop/target tracking.

## Risk model

```text
realized capital = initial capital + net PnL from closed trades
reserved stop risk = sum of stop risk from pending orders and open trades
sizing capital   = realized capital - open stop risk
new trade risk   = sizing capital * maximum loss percentage
quantity         = new trade risk / absolute(entry - stop)
```

Every pending order and open trade is therefore assumed to hit its stop before
the next position is sized.

## Market and limit orders

The calculator supports two virtual order types:

- **Market** fetches a fresh Binance Spot quote and immediately records the
  position at that price.
- **Limit** stores a pending order at the entered price and reserves its full
  stop risk immediately.

The process-wide backend monitor checks pending orders independently of browser
sessions. A long limit fills when a completed one-minute candle's low reaches
the limit; a short limit fills when its high reaches the limit. The fill is
recorded exactly at the configured limit price. The fill candle is not also
used for SL/TP resolution because OHLC data cannot prove the intraminute event
order. If the service was offline, completed candles are replayed oldest-first
after restart. These are virtual ledger fills and no exchange order is sent.

### Exchange-ready order controls

The calculator also stores BloFin-compatible execution intent:

- `market`, `limit`, `post_only`, `ioc`, and `fok` order types;
- cross or isolated margin;
- one-way or hedge position mode;
- reduce-only intent;
- independent last, mark, or index trigger source for TP and SL;
- client order ID, requested quantity, filled quantity, remaining quantity,
  average fill price, cancellation and rejection metadata.

Post-only orders are rejected when they would immediately take liquidity.
IOC and FOK orders fill completely when currently marketable or are cancelled;
partial order-book execution is deliberately not simulated yet. Pending-order
cancellation preserves an auditable `CANCELLED` ledger row and releases its
reserved risk.

The global header includes a prominent **Paper mode / BloFin real API**
platform toggle immediately to the left of the user email address. Paper Mode
is the default. To select BloFin, save a LIVE connection in
the Account tab and pass **Test connection** first. BloFin mode then replaces
the main fund cards with authenticated futures equity and available-equity
values and uses `availableEquity` for calculator sizing. It never silently
falls back to paper funds after an API failure.

The selected execution mode is stored in the MariaDB `user_settings` row for
that specific user. It is restored on the user's next login and is also used
by Telegram `/portfolio`, `/trades`, and `/status`; one user's selection never
changes another user's dashboard.

This read-only account mode does not enable order submission. The trade domain
continues to reject non-paper execution until the order provider,
reconciliation worker, risk gates, and explicit trading enablement are
implemented.

## Automatic closing

The monitor downloads Binance Spot `1m` candles and evaluates only completed candles. It closes open trades when:

- a long candle low reaches the stop;
- a long candle high reaches the take-profit;
- a short candle high reaches the stop;
- a short candle low reaches the take-profit.

When one candle touches both stop and target, OHLC data cannot reveal the intraminute order. The monitor conservatively records the stop-loss first. Automatic exits are bookkeeping events; this application does not submit exchange orders.

## Install and run

Create the Python environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Create the MariaDB database, schema, and restricted application user using the
local root account:

```powershell
.\.venv\Scripts\python.exe setup_mariadb.py
```

The setup tool prompts for the MariaDB root password without storing it. It
creates `position_control`, creates `position_app` for `127.0.0.1`, grants only
application data privileges, builds all tables, generates an application
password, and writes the connection values to `.env`.

Verify the connection:

```powershell
.\.venv\Scripts\python.exe check_mariadb.py
```

Configure SMTP and `APP_STORAGE_SECRET` in `.env`, then run:

```powershell
.\.venv\Scripts\python.exe dashboard.py
```

Open `http://127.0.0.1:8080/login`. The dashboard process includes the
multi-user automatic trade monitor.

## MariaDB storage model

All live application data is stored in the single MariaDB schema:

- `users` and `magic_links`;
- `accounts`;
- `trades`;
- `capital_transactions`;
- `user_settings`;
- `portfolio_snapshots`.

Every row is associated with a user ID. Email addresses are unique login
identifiers, while trades, settings, capital events, and portfolio samples are
isolated by `user_id`. There are no per-email databases and no live JSON trade
database files.

SQLAlchemy maintains one process-wide pooled engine. The MariaDB application
account is restricted to `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on the
application schema; schema creation remains a root setup operation.

## Migrating previous file-backed data

To import the previous multi-user `data/auth.sqlite3` plus `data/users/*`
files:

```powershell
.\.venv\Scripts\python.exe migrate_file_storage_to_mariadb.py
```

To import one older single-user trade database:

```powershell
.\.venv\Scripts\python.exe migrate_legacy_user.py your@email.com
```

Migration does not delete the source files.

## Dashboard features

- dark mode with green styling;
- realized capital, sizing capital, reserved stop risk and realized PnL;
- interactive candlestick charts;
- `1m`, `5m`, `15m`, `1h`, `4h`, and `1d` chart intervals;
- live ticker price refresh;
- entry, stop and target overlays;
- position preview and trade creation;
- market orders and background-monitored pending limit orders;
- searchable/sortable open and closed trade ledger;
- a dedicated open-positions table directly below the market chart;
- confirmed **Close at market** action on every open virtual position;
- automatic close reason and trigger-candle timestamp.

## Files

- `dashboard.py` — NiceGUI dashboard, authentication, and embedded monitor
- `database.py` — SQLAlchemy engine and MariaDB table definitions
- `mariadb_stores.py` — MariaDB trade, settings, and portfolio repositories
- `auth_store.py` — MariaDB users and single-use magic links
- `user_workspace.py` — per-user MariaDB workspace binding
- `setup_mariadb.py` — one-time root database/user/schema bootstrap
- `check_mariadb.py` — connection and row-count diagnostics
- `shared_market_data.py` — process-wide Binance request coalescing/cache
- `market_data.py` — Binance Spot REST client
- `monitor.py` / `multi_user_monitor.py` — limit-fill and exit monitoring
- `portfolio_history.py` — offline portfolio reconstruction from candle closes
- `trade_manager.py` — position-sizing and trade-domain calculations

## Important limitations

- Binance symbols must exist on Binance Spot, such as `BTCUSDT`.
- Public market-data availability depends on Binance being reachable.
- A candle trigger is not guaranteed to equal a real fill because slippage and
  gaps are not simulated.
- The monitor records exits in MariaDB; it does not place exchange orders.
- Saving BloFin credentials does not enable exchange order placement.
- Keep the NiceGUI application on one worker because the shared market-data
  cache is process-local. MariaDB itself remains the shared durable store.

## Chart zoom behavior

The dashboard refreshes market data every 10 seconds without resetting the
current Plotly zoom or pan position. The viewport resets only when the symbol
or timeframe changes.

## Position previews on the chart

`Calculate and preview` no longer prints the internal Python dictionary.
Instead, it:

- draws entry, stop-loss, and optional take-profit lines;
- shades the risk and reward zones;
- places quantity, notional, risk, leverage, and worst-case capital in an
  information box inside the chart;
- shows the important values as readable cards in the trade form;
- opens the market-chart tab automatically.

The preview remains visible during automatic 10-second candle refreshes and
does not reset the current zoom or pan position.

## Live entry and percentage presets

The new-trade form includes:

- **Use live price**: retrieves the latest Binance Spot price for the entered
  symbol and fills the entry field.
- Stop-loss presets: **0.5%, 1%, 2%, 3%, 5%**
- Take-profit presets: **1%, 2%, 3%, 5%, 10%**

Preset prices are based on the current entry value. For long trades, stops are
below entry and targets are above entry. For short trades, that relationship
is automatically reversed.

## Leverage constraint

The selectable maximum leverage has a minimum valid value of **1x**. Both the
dashboard and calculator backend reject values below 1.

## Manual leverage model

Leverage is now an explicit calculator setting with a minimum of **1x**.

The calculation keeps risk tied to account capital:

```text
risk budget = sizing capital × maximum loss percentage
quantity = risk budget ÷ absolute(entry − stop)
position notional = quantity × entry
required margin = position notional ÷ selected leverage
```

Therefore, changing leverage does **not** multiply the permitted loss. It
changes the collateral required for the same stop-risk-sized position.

Example with 100 USDT capital, 1% risk, entry 60,000, stop 59,000 and 3x:

```text
maximum loss:       1 USDT
quantity:           0.001 BTC
position notional: 60 USDT
selected leverage:  3x
required margin:   20 USDT
```

If the chosen leverage is too low to fund the calculated notional, the preview
shows the minimum required leverage and the trade cannot be opened until the
setting is increased.

## Take-profit return estimate

When a take-profit is entered, the calculator now shows:

- estimated gross profit at TP;
- return on required margin;
- return on sizing capital;
- reward-to-risk ratio;
- projected sizing capital at TP.

The estimate excludes fees, funding, spread, slippage, and tax.

## Live portfolio yield graph

The Trade Ledger page now contains a graph above the trade entries. It combines:

- the realized yield history after closed trades;
- live total portfolio yield, including open positions;
- real-time unrealized PnL for every open symbol.

Open-position prices are retrieved every 10 seconds for the temporary live
endpoint. Independently, the process-wide monitor stores completed-minute
portfolio points and reconstructs missing offline periods from historical
candles. Realized history and persistent minute samples remain available from
MariaDB after logout or restart.

## Candle-only chart scaling

The main market chart calculates its vertical range exclusively from the
loaded candle highs and lows, with 4% padding. Entry, stop-loss and
take-profit overlays no longer affect the scale. Levels outside the current
candle range are clipped until price approaches them.

## Shared ticker selection

The market chart, new-trade calculator, and ledger now use one synchronized
ticker state.

- Committing a ticker on any tab updates every other ticker field.
- Selecting an open-trade overlay selects that trade's ticker globally.
- The ledger includes a **Show on chart** button.
- Changing the ticker clears an incompatible trade overlay or stale
  calculation preview.

## Open positions on the market chart

The main chart automatically draws every open position matching the selected
ticker.

For each position it shows:

- entry, stop-loss, and take-profit lines;
- an entry marker at the opening timestamp;
- quantity and selected leverage;
- live unrealized PnL based on the newest candle price;
- live return on required margin;
- current profit/loss expressed in R;
- aggregate PnL, margin, and stop risk for the ticker.

The open-trade selector now highlights one position with thicker lines; it no
longer controls whether other positions are visible. Chart scaling continues
to use candle highs and lows only.

## Trade lifecycle markers and offline catch-up

The market chart shows trade lifecycle points when they fall inside the loaded
candle window:

- a triangle marks the trade start at `opened_at` and the entry price;
- an X marks the trade end at the actual trigger-candle time and exit price;
- a dotted connector links start to end when both are visible;
- exit hover details show PnL, close reason, automatic/manual source, actual
  close time, and the later detection time when applicable.

The automatic monitor now stores the newest completed 1-minute candle checked
for every open trade. When the application starts after being offline, it
requests all missing 1-minute candles in pages of up to 1000, processes them
oldest-first, and closes the trade on the first historical SL/TP hit.

The candle which was already in progress when a trade was opened is skipped,
because its OHLC values may include movement from before the trade existed. If
a historical candle touches SL and TP, the stop-loss remains the conservative
result.

## Detailed right-side liquidity profile

The main market chart includes a selectable profile on the right side.

### Live order-book mode

This mode fetches the current Binance Spot order book and aggregates up to
1,000 levels into the selected number of price bins. It shows:

- bid and ask quote-notional liquidity;
- bid/ask depth imbalance;
- current spread in price units and basis points;
- the largest visible bid wall and ask wall;
- per-bin bid, ask, and combined notional in the hover details.

This is a live snapshot of resting orders and updates with the normal
10-second dashboard refresh. Order-book liquidity can be cancelled before
execution and should not be treated as guaranteed support or resistance.

### Candle-volume mode

This mode distributes the loaded candles' volume across their high-low price
ranges and displays:

- estimated buy and sell volume;
- point of control (POC);
- 70% value-area high and low (VAH/VAL);
- high-volume nodes and low-volume nodes;
- directional candle-volume delta.

The buy/sell split is inferred from candle direction and is not true aggressor
order flow.

The candlestick y-axis still scales only from candle highs and lows. The
profile, walls, POC, and value-area levels do not alter candle scaling.

## Full-height order-book panel

Live order-book depth no longer has to share the multi-day candle price axis.

The default **Detailed depth** mode:

- gives the right profile an independent price axis;
- derives its range from the actual 1,000-level order-book snapshot;
- centers the panel around the current bid/ask midpoint;
- uses the complete vertical height for the available depth;
- defaults to 30% of chart width;
- keeps candle scaling completely independent.

The **Chart aligned** option remains available when exact vertical alignment
between book levels and candle prices is more important than profile detail.

The profile width can be selected from 22%, 26%, 30%, 34%, or 38%.

## Persistent dashboard preferences

The dashboard stores each user's preferences in the MariaDB `user_settings` table and restores them whenever the application or browser page is opened again.

Saved values include:

- shared ticker;
- timeframe;
- liquidity-profile mode, bin count, visibility, scale, and width;
- active tab;
- highlighted open trade, when it still exists;
- long/short selection;
- entry, stop-loss, and take-profit draft values;
- maximum loss percentage;
- quantity step;
- leverage multiplier.

Temporary chart zoom and unsaved calculation results remain session-only. Live portfolio samples are stored in MariaDB. Use **Reset saved UI** in the header to restore defaults on the
next page reload.

## Price-aligned liquidity ladder

The live order book now always uses the same vertical price axis as the
candlesticks.

- The white **MARK** line is the live bid/ask midpoint.
- Green bid bins are strictly below the mark.
- Red ask bins are strictly above the mark.
- The mark is a hard bin boundary, so a price bin cannot contain both sides.
- Up to 5,000 public Binance depth levels are requested to maximize coverage
  of the visible chart range.
- Bid wall, ask wall, and all order-book levels use their true candle-axis
  price coordinates.
- The candle chart remains scaled from candle highs and lows only.

The horizontal zero line in the profile separates bid depth on the left from
ask depth on the right. The statistics panel reports how much of the visible
chart range is covered by the available order-book snapshot.

## Persistent watchlist

A watchlist is shown above all dashboard tabs and is stored in the user's MariaDB settings row.

Capabilities:

- add a custom Binance Spot ticker;
- add the currently selected ticker;
- remove symbols;
- reorder symbols;
- click a ticker to select it across the chart, calculator, and ledger;
- display live price and 24-hour percentage change;
- display 24-hour high and low;
- show open-trade count and current unrealized PnL per ticker;
- refresh all watchlist values every 10 seconds.

The list supports up to 20 unique symbols. New tickers are validated against
the Binance public 24-hour ticker endpoint before being saved. A missing or
delisted symbol is isolated so it does not prevent other watchlist entries
from refreshing.

## Adaptive price formatting and dashboard unrealized PnL

Prices are now capped to a sensible precision throughout the chart,
liquidity summaries, watchlist, trade markers, and live-price header.

Very small values use zero-count notation instead of scientific notation or
long runs of zeros:

```text
0.000000001     -> 0.0{8}1
0.000000001234  -> 0.0{8}1.234
```

The number in braces is the count of zeros between the decimal point and the
first significant digit.

Price inputs retain up to 16 decimal places so micro-priced assets are not
rounded to zero.

The main account dashboard now also shows a live **Unrealized PnL** card. It
uses the same current mark-price calculation as the ledger and refreshes every
10 seconds.

## Reliable chart-setting persistence

Timeframe, right-profile mode, profile bins, panel width, and liquidity
visibility now listen to Quasar's `update:model-value` event rather than a
generic browser `change` event.

The dashboard also writes the current chart preferences:

- whenever one of those controls changes;
- when a select loses focus;
- once after the page controls are restored;
- during every normal 10-second chart refresh.

Preferences are saved before market-data requests, so a Binance/network error
cannot prevent the UI choices from being stored. A small status line below the
chart reports the most recent settings-save time.

## Trade-duration backgrounds

Every stored trade matching the selected ticker now shades its active interval
on the candlestick time axis.

- Long trades use a subtle green background.
- Short trades use a subtle red background.
- Closed trades shade from `opened_at` to the actual trigger-candle close time
  or manual close time.
- Open trades shade from `opened_at` to the newest loaded candle.
- The highlighted trade uses a slightly stronger tint and dotted border.
- A small label at the top identifies the short trade ID, direction, and
  status.
- Overlapping trades naturally create a slightly brighter combined region.

Each interval is clipped to the currently loaded candle range, so historical
trades cannot stretch or reset the chart's x-axis. The shading belongs only to
the candle panel and does not cover the right-side liquidity profile.

## Plotly trade-window compatibility fix

Trade-duration backgrounds now use an explicit `layout.shape` rectangle with:

```text
xref = x
yref = paper
y0   = 0
y1   = 1
```

This avoids Plotly's `add_vrect` axis-domain rewriting, which could turn
`y domain` into the invalid reference `y domain domain`. The rectangle still
uses the candle time axis horizontally, does not affect candle price scaling,
and remains behind chart traces.

## Order-book overlays clipped to the right panel

The order-book profile still shares the candlestick y-axis, so every liquidity
level remains aligned to its true market price. However, all order-book visual
elements are now horizontally clipped to the profile panel:

- bid and ask bars;
- green/red depth backgrounds;
- the white MARK separator;
- bid-wall and ask-wall lines;
- liquidity annotations and statistics.

The MARK line no longer crosses the candlestick area. A slightly stronger
vertical divider and subtle panel background make the separation clear.
Trade-entry, SL, TP, and lifecycle visuals remain on the candle panel.

## Passwordless email login and per-user data

The dashboard is protected by single-use email links. Users enter an email at
`/login`, receive a short-lived token URL, and are signed in after opening it.

Users and SHA-256 token hashes are stored in MariaDB. Every trade, setting,
capital event, and portfolio sample is linked to the authenticated `user_id`.
Raw email addresses are never used as table names, database names, or file
paths.

Magic links expire after 15 minutes by default, are single-use, and are
rate-limited to one request per minute per email. Browser sessions expire after
30 days by default.

### SMTP setup

Configure the SMTP values in `.env`. `APP_BASE_URL` must be reachable from the
device opening the email. Run `smtp_diagnostics.py` to verify authentication
and TLS before starting the dashboard.

### Automatic monitoring

The embedded background monitor iterates over all initialized MariaDB accounts
every 10 seconds. Each account's SL/TP closure and historical 1-minute catch-up
logic operates on its own rows, while market candles are fetched once per
ticker through the shared market-data hub.

## Email delivery diagnostics

`EMAIL_MODE=console` deliberately does not send external email. The login page
now states the active delivery mode and shows a clickable local login link in
console mode.

For real delivery, configure SMTP in `.env`, then run:

```powershell
.\.venv\Scripts\python.exe smtp_diagnostics.py
```

Every attempt is recorded in `data/email_delivery.log`. A token is revoked
automatically when SMTP delivery fails.

## Account onboarding and capital cash flows

New accounts are redirected to `/setup` and must choose their starting virtual
capital before the dashboard is created.

The **Account** tab supports virtual deposits and withdrawals. These events
change available capital and position sizing, but never change realized PnL.
Withdrawals cannot consume capital reserved by open-trade stop risk.

Portfolio return is calculated as a cash-flow-adjusted time-weighted return,
so deposits are not mistaken for profit and withdrawals are not mistaken for
loss.

## Persistent portfolio graph

Each account has isolated rows in the `portfolio_snapshots` MariaDB table. The
background monitor persists one sample per completed minute while positions
exist. Missing periods are reconstructed from the trade/cash-flow ledger and
historical candles, so recording does not depend on a browser session. The
initial-capital point is always retained.

## Manual market close

Every open row in the Trade Ledger has a **Close at market** button. Opening
the confirmation retrieves a fresh public quote and shows the estimated PnL.
Confirming retrieves the quote again, records that exact price with close reason
`manual_market` and source `dashboard_market_price`, then refreshes capital,
portfolio history, and the ledger. This only closes the virtual journal entry;
it never submits an exchange order.

## Encrypted BloFin API credential vault

The Account tab can store separate BloFin demo and live API credentials. API
key, secret, and passphrase are authenticated-encrypted with Fernet using a key
derived from the server-side `APP_STORAGE_SECRET`. Only a last-four-character
key hint and declared permissions return to the UI; decrypted credentials are
available solely to server-side exchange adapters and never sent to the
browser.

Credential storage has these safeguards:

- `APP_STORAGE_SECRET` must contain at least 32 characters;
- generated local secret files are restricted to mode `0600` where supported;
- browser input fields are password fields and are cleared immediately after
  a successful save;
- `TRANSFER` cannot be selected in the UI;
- storing or replacing credentials always leaves `trading_enabled = false`;
- removal requires an explicit confirmation and deletes all ciphertext;
- changing `APP_STORAGE_SECRET` makes existing credentials undecryptable.

Install the new table before starting this release:

```bash
sudo mariadb position_control < add_exchange_connections.sql
```

Use a BloFin demo READ-only, IP-bound key first. The **Test connection** action
authenticates against BloFin, checks API-key information, reads the futures
balance, records the verification time, and displays available equity. It does
not submit exchange orders or enable trading.

To use the live account as the calculator's capital source:

1. Save credentials with environment **Live account**.
2. Press **Test connection** on the saved LIVE connection.
3. Select **BloFin real API** from the header switch immediately left of the
   user email address.

The dashboard then displays BloFin total equity as **Portfolio value**, plus
available equity, cash
balance, order-frozen margin, and unrealized PnL. Position sizing uses BloFin
`availableEquity`; the virtual ledger is not subtracted from or combined with
the exchange balance. Switching back to Paper Mode restores paper-ledger
metrics and sizing.

The platform selection applies to the complete account view. In BloFin Mode:

- paper positions, orders, PnL, chart overlays, and equity snapshots are not
  rendered;
- open positions come from `/api/v1/account/positions`;
- active orders come from `/api/v1/trade/orders-pending`;
- recent realized position history comes from
  `/api/v1/account/positions-history`;
- the performance graph contains only BloFin `totalEquity` samples collected
  while the web session is active;
- virtual deposit, withdrawal, correction, deletion, and market-close controls
  are hidden or rejected.

Switching back to Paper Mode restores the unchanged virtual database. The two
data providers are never added together.

## Shared market-data hub

All dashboards and automatic trade monitors use one process-wide
`SharedMarketData` instance. Identical concurrent requests are coalesced, and
short-lived data is cached by symbol and request type.

For example, 100 users viewing `BTCUSDT` during the same refresh window reuse:

- one current-candle request per timeframe;
- one order-book request;
- one last-price request;
- one 24-hour ticker snapshot.

The multi-user exit monitor groups open trades by ticker, prefetches the full
missing completed-1m range once from the earliest user checkpoint, and then
replays that shared candle range against each user's private trade database.
Long historical ranges can still require multiple Binance pages because the
exchange limits each response to 1000 candles.

This cache is shared inside one Python process. Keep NiceGUI on one worker. A
multi-worker or multi-server deployment should move the hub to Redis or a
central WebSocket market-data service.

## Windows connection-reset message

A browser tab, proxy, or network adapter can abruptly close a socket and cause
Windows Proactor asyncio to print `WinError 10054`. The dashboard continues
running. A narrow exception filter now suppresses only that known
`_call_connection_lost` disconnect message; all other asyncio exceptions are
still reported.

## Correcting an open trade from the ledger

The **Trade ledger** tab contains an **Edit open trade** card. Select an open
trade and correct its entry, stop loss, or take profit.

The trade side and quantity are preserved. The application recalculates:

- notional value;
- stop distance and stop-risk amount;
- actual risk percentage;
- required margin and minimum leverage;
- take-profit PnL and reward-to-risk estimates.

Each correction is appended to `metadata.edit_history` in the trade payload,
including the old values, new values, timestamp, and correction reason.

Closed trades are deliberately read-only because changing a closed entry would
alter realized PnL and historical account equity. Changing an open SL or TP
resets its monitor checkpoint so completed candles are replayed against the
corrected levels.

## AcidByte logo, favicon, and donation footer

The dashboard uses the original branding asset names:

```text
assets/acid-byte-logo.png
assets/acid-byte-icon.png
```

The full logo is displayed at the upper-left of the main dashboard and the
icon is used as the browser favicon. When either original asset is missing,
the interface uses a compact built-in `AB` fallback instead of showing a
broken image.

The bottom of the dashboard contains this ETH/BNB EVM coffee donation address:

```text
0x2dda5d9966dca1fb1cbf087296d3921626e553a6
```

A copy button writes the address to the browser clipboard.

## Browser favicon refresh

The AcidByte favicon is served directly from the supplied PNG:

```text
/assets/acid-byte-icon.png?v=3
```

The page declares both `rel="icon"` and `rel="shortcut icon"` with
`type="image/png"`. The version suffix prevents browsers from reusing the
previous cached favicon.

## Login-page disclaimer

The login page displays a visible disclaimer explaining that:

- the platform does not provide financial, investment, tax, or legal advice;
- Paper Mode records virtual activity and never submits an exchange order;
- BloFin Real API Mode is separately enabled and may submit, cancel, or close
  real orders with real gains, losses, fees, funding, and liquidation risk;
- saving credentials does not enable trading;
- users must protect their API keys, review orders, and monitor BloFin directly;
- exchange, network, market-data, API, software, and reconciliation failures
  can affect real execution.

## Native NiceGUI PNG favicon

The supplied PNG is configured through NiceGUI itself:

```python
ui.run(
    title="Position Control",
    favicon=str(ACIDBYTE_ICON_FILE),
    ...
)
```

This prevents NiceGUI's default tab icon from overriding custom HTML favicon
tags. The file remains:

```text
assets/acid-byte-icon.png
```

## Clean production login UI

Operational email details are not exposed to visitors. The login page no
longer displays SMTP host, port, encryption mode, delivery-log paths, or
console diagnostics.

Visitors only see:

- a neutral confirmation after requesting a login link;
- a generic retry message when delivery fails;
- the legal disclaimer.

NiceGUI's framework reconnect overlay is hidden so infrastructure status
messages are not shown in the public interface. Server-side logging and email
delivery diagnostics remain available to administrators.

## Disclaimer acceptance and liability

By logging in or enabling an API connection, the user accepts responsibility
for the platform's use, trading decisions, orders, losses, damages, tax
obligations, and other consequences. The disclaimer states that AcidByte does
not guarantee availability, execution, profitability, data accuracy, or loss
prevention and is not liable for the user's decisions, actions, exchange
activity, or resulting losses.

## Reliable MariaDB trade ledger

The Trade Ledger now refreshes the user's MariaDB repository before rendering.
This makes trades created, edited, or resolved by another browser session or
the background SL/TP scanner visible without requiring a new login.

The previous AG Grid ledger was replaced with NiceGUI's native QTable. The
table has:

- an explicit total/open-trade counter;
- a clear empty state;
- sortable columns;
- pagination;
- horizontal scrolling for all price, risk, and PnL fields.

## Weekly and monthly Market Chart timeframes

The Market Chart timeframe selector now includes:

```text
1w
1M
```

`1w` uses Binance weekly candles and `1M` uses Binance calendar-month candles.
Both selections are stored per user and restored after login or page reload.

## Automatic refresh only

Manual **Refresh now** and **Refresh ledger** buttons have been removed.

The dashboard continues to:

- refresh live market, portfolio, watchlist, chart, and ledger data every
  10 seconds;
- populate the ledger automatically when its panel is initialized;
- update after trade creation, correction, deposit, withdrawal, and automatic
  SL/TP resolution.

## Fixed portfolio chart ranges

The portfolio-performance chart includes these fixed range buttons:

```text
1D  1W  1M  6M  1Y  4Y  ALL
```

The buttons only change the visible time window. Raw completed-minute samples
remain in MariaDB. For browser performance, older display buckets retain their
first, last, minimum, and maximum return/PnL points. Plotly's existing
`uirevision` keeps the selected range stable while live data is refreshed.

## Telegram trade notifications

Users can connect a private Telegram chat from the **Account** tab. The
dashboard creates a short-lived, single-use deep link. Opening the link and
pressing **Start** links that Telegram chat to the logged-in account.

When trade alerts are enabled, Telegram monitors both sources independently:

- paper limit fills and paper TP/SL closures;
- real BloFin filled orders and triggered BloFin TP/SL orders.

The selected display mode does not disable alerts from the other source. Both
outboxes deduplicate events and retry failed deliveries.

After linking:

- the bot sends an automatic message when a virtual trade reaches stop loss;
- the bot sends an automatic message when a virtual trade reaches take profit;
- notifications work while the user is logged out;
- users can disable notifications, send a test, or disconnect;
- `/status` and `/disconnect` are supported in the private bot chat.

Trade-close events use a MariaDB outbox. Missing SL/TP notifications are
reconstructed from closed trades after a restart, and failed sends remain
pending for retry.

BloFin history is baselined on first activation so existing historical orders
are not sent as new alerts. Subsequent exchange events are stored in
`telegram_exchange_outbox` before delivery.

### Existing MariaDB installation

Run the migration as root before starting the new application version:

```bash
sudo mariadb position_control < add_telegram_tables.sql
sudo mariadb position_control < add_telegram_blofin_alerts.sql
```

### Bot configuration

Create the bot with `@BotFather`, then add this to `.env`:

```env
TELEGRAM_BOT_TOKEN=123456789:replace_with_real_token
TELEGRAM_BOT_USERNAME=YourPositionControlBot
```

Do not include `@` in `TELEGRAM_BOT_USERNAME`.

Verify the token:

```bash
.venv/bin/python telegram_diagnostics.py
```

Restart the application after changing `.env`.

## Telegram command menu and account onboarding

The bot provides a persistent button menu for every interaction. Linked users
can request the selected Paper/BloFin portfolio status, list the selected
source's open positions, inspect the selected mode and connection status, open
the website, view help, donate, or disconnect Telegram. Alert preferences and
test delivery are intentionally omitted from the compact keyboard; they remain
available through the Account page and slash commands.

Commands are also available:

```text
/portfolio
/trades
/alerts_on
/alerts_off
/test
/status
/website
/help
/disconnect
```

A Telegram user without a linked Position Control account can press **Create /
log in** or use `/register`. The bot asks for an email address and sends the
same secure, short-lived magic login link used by the website. Opening that
email link verifies the account and securely connects the private Telegram chat
to that user. The bot never links a chat merely from an entered email address;
email-link verification must complete first.

Users who have verified an account but have not entered starting capital are
sent to the website setup page before portfolio and trade commands become
available.

## Telegram donation button

The persistent Telegram menu includes a **☕ Donate** button for both linked
and unlinked users. The equivalent command is:

```text
/donate
```

The bot displays the AcidByte ETH/BNB EVM address as copyable code:

```text
0x2dda5d9966dca1fb1cbf087296d3921626e553a6
```

It also provides Etherscan and BscScan buttons for independent address
verification. Users are reminded to select the correct EVM network and verify
the address before sending.

## Deleting trades and cash-flow entries

Users can permanently delete open or closed trades from the **Trade ledger**.
Deleting an open trade releases its reserved stop risk. Deleting a closed
trade reverses its net PnL from realized capital and realized PnL.

The **Deposits / Withdrawals** table begins with an immutable **Initial
capital** row, followed by all virtual deposits and withdrawals in
chronological order. Users can delete a deposit or withdrawal through a
confirmation dialog. Account totals and later running balances are rebuilt
automatically. A deletion is blocked when it would make capital zero/negative
or consume capital reserved for open-trade stop risk.

Portfolio samples from the affected event onward are removed so the chart does
not retain values from deleted history. No database migration is required.


## Telegram price-level alerts

Telegram-connected users can create one-shot market-price alerts from the Market Chart or the bot. Alerts run in the background while the user is offline and are independent of the Paper/BloFin trade-notification toggle.

Bot commands:

```text
/alerts
/alert BTCUSDT above 70000
/alert BTCUSDT below 60000 Buy-zone reminder
/delalert 1a2b3c4d
/rearm 1a2b3c4d
```

The monitor checks live prices every five seconds by default and also inspects one-minute candle highs/lows after the alert-creation minute, reducing the chance of missing a short-lived level touch between polls. Each alert fires once until re-armed.

Existing MariaDB installations must run:

```bash
sudo mariadb position_control < add_price_alerts.sql
```
## BloFin LIVE order execution

BloFin Real API mode can submit real futures orders when all gates are open:

1. the LIVE API key is saved and authenticated;
2. the key has READ + TRADE permission and no TRANSFER permission is needed;
3. the VPS IP addresses are bound at BloFin;
4. `BLOFIN_LIVE_TRADING_SERVER_ENABLED=1` is set in `.env`;
5. the user enables **REAL BloFin order placement** in Account;
6. the user selects **BloFin real API** and confirms each individual order.

Supported live actions are Market, Limit, Post-only, IOC and FOK orders, attached market TP/SL, Cross/Isolated intent, One-way/Hedge position-side validation, leverage setting, active-order cancellation, and full market close using a reduce-only order. Position Control converts calculator base quantity to BloFin contract size using the exchange instrument metadata before submission.

Existing installations must run:

```bash
sudo mariadb position_control < add_exchange_orders.sql
```

The `exchange_orders` table is a local audit record; the BloFin account remains authoritative for positions, active orders, fills, fees and PnL.

## BloFin live runtime fixes

Live leverage values are normalized to BloFin's whole-number API format before
`POST /api/v1/account/set-leverage`. For example, the NiceGUI value `3.00` is
sent as `"3"`.

The real-trading enable switch also keeps its asynchronous callback inside the
NiceGUI client context; it no longer detaches `ui.notify()` and refresh calls
into a background task with an empty slot stack.

## BloFin TP/SL chart overlays

BloFin mode now retrieves `GET /api/v1/trade/orders-tpsl-pending` during the
normal account refresh. Active TP and SL trigger prices are matched to the
exchange position by instrument and `positionSide` and rendered on the Market
Chart. Trigger source (LAST/MARK/INDEX) is included in the label.

## BloFin Telegram TP/SL classification

BloFin TP/SL Telegram notifications use completed futures order history as the
authoritative source. `orderCategory=tp` produces a take-profit alert and
`orderCategory=sl` produces a stop-loss alert, regardless of whether realized
PnL is positive or negative.

This fixes profitable stop exits such as a short whose stop was moved beyond
break-even. Dedicated TP/SL history remains a conservative compatibility
fallback and is never guessed when both TP and SL trigger fields are present.

## Account history date filter and client-safe timers

The Account tab includes a per-user **From date** filter. Paper capital history
is filtered locally. BloFin position history sends the selected date to
`/api/v1/account/positions-history` using the exchange `begin` timestamp and
paginates older result pages when required.

Dashboard refresh timers are rooted directly on the NiceGUI page client.
Repeating timers are deactivated when the browser disconnects, reactivated on
reconnect, and cancelled when the client is deleted. One-shot timers are
cancelled on disconnect. This prevents timers from retaining deleted tab or
refreshable-component slots.

## Account history filter v13

The account-history date is stored in the existing per-user MariaDB
`user_settings` JSON row. Each user therefore keeps an independent filter
across logout, restart, and different browser sessions.

For BloFin, the selected date is sent to
`GET /api/v1/account/positions-history` through the exchange `begin` filter.
The returned exchange rows are rendered directly; the UI no longer applies a
second `updateTime` filter that could accidentally remove a valid history row.
Paper cash-flow history continues to use the local date filter.

## Account history filter v14

BloFin date filtering is based on the position-history `updateTime` value,
which is the same timestamp displayed in AcidByte's **Updated** column.

When a date is selected, AcidByte paginates
`GET /api/v1/account/positions-history` newest-first using `historyId`/`after`
and filters those records locally by `updateTime`. It deliberately does not
send BloFin's `begin` parameter for this UI filter. This correctly handles a
position opened before the selected date but closed/updated after it.

`account_history_from` remains in the existing per-user MariaDB settings JSON,
so each account remembers its own date across logout, restart and browsers.

## Mode-separated portfolio history v15

The Portfolio Performance chart now follows the same per-user **From date**
setting as Account History.

- Paper mode renders only the virtual ledger and MariaDB paper portfolio
  snapshots at or after the selected date.
- BloFin mode renders only BloFin position-history events plus BloFin live
  account-equity samples.
- The two sources are never combined in one figure.

BloFin does not expose historical `totalEquity` snapshots through position
history, so the pre-live BloFin curve is reconstructed from the exchange
`realizedPnl + fee` deltas and anchored to the current exchange realized
equity. The current BloFin `totalEquity` remains the live endpoint. This
reconstruction is deliberately labelled in the chart and does not use any
Paper balance or Paper snapshot.

When **All history** is selected, BloFin position history is paginated instead
of silently stopping at the newest 100 records.

## Portfolio chart display switch v16

Portfolio Performance now has a per-user display switch:

- **Portfolio size**: USDT equity/portfolio value.
- **% gain since start**: percentage change relative to the first available
  portfolio point inside the saved **From date** range. That first point is
  always 0.00%.

The setting is stored as `portfolio_chart_mode` in the existing per-user
settings JSON and therefore survives logout, restart and different browsers.

The display switch does not change data ownership. Paper mode renders only
Paper portfolio history/live equity; BloFin mode renders only BloFin
history/live equity. Sources are never mixed.
