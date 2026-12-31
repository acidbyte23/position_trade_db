# BloFin Private API Integration Plan

## 1. Goal and non-goals

The goal is to connect Position Control to BloFin futures safely, beginning
with read-only demo access, progressing to demo order execution, and enabling
live trading only after reconciliation and safety gates have been proven.

This integration must never:

- convert an existing virtual trade into a real order automatically;
- enable trading merely because credentials were saved;
- request or use `TRANSFER` permission;
- place a second order because a network retry timed out;
- let candle simulation overwrite exchange-confirmed order or position state;
- expose decrypted credentials to the browser, logs, Telegram, or API output.

## 2. Current baseline

Already available:

- public BloFin instruments, candles, order book, last price and mark price;
- virtual Market, Limit, Post-only, IOC and FOK order intent;
- cross/isolated, one-way/hedge, reduce-only and trigger-source fields;
- pending, open, cancelled, rejected and closed ledger states;
- encrypted BloFin demo/live credential storage;
- authenticated REST signing, API-key verification, and read-only futures
  balance display;
- a Paper/BloFin selector which uses BloFin `availableEquity` for sizing after
  a successful live connection test;
- a server-side `trading_enabled = false` default;
- Telegram notification outbox;
- multi-user MariaDB storage and background monitoring.

Still required:

- private positions, active orders, history, and continuous reconciliation;
- continuous verification freshness, revocation, and trading-permission
  enforcement;
- exchange-order, fill, position and balance tables;
- private WebSocket processing;
- REST reconciliation and restart recovery;
- demo order placement/cancellation/closing;
- live-trading safety gates and step-up approval.

## 3. Operating modes

Every order must have an immutable execution mode:

```text
virtual
blofin_demo
blofin_live
```

Rules:

- Existing records default to `virtual`.
- Virtual orders continue using the candle monitor.
- BloFin demo/live orders use only BloFin order and fill events as execution
  authority.
- A record can never change from demo to live after creation.
- The UI must show the mode beside every order, position and confirmation.

## 4. Architecture

### 4.1 Provider boundary

Create an exchange-neutral interface:

```python
class ExchangeExecutionProvider(Protocol):
    def verify_connection(self) -> ConnectionVerification: ...
    def account_snapshot(self) -> AccountSnapshot: ...
    def instruments(self) -> list[ExchangeInstrument]: ...
    def place_order(self, command: PlaceOrderCommand) -> OrderAck: ...
    def cancel_order(self, command: CancelOrderCommand) -> OrderAck: ...
    def close_position(self, command: ClosePositionCommand) -> OrderAck: ...
    def place_tpsl(self, command: TpslCommand) -> OrderAck: ...
    def active_orders(self) -> list[ExchangeOrderSnapshot]: ...
    def order_history(self, cursor: str | None) -> HistoryPage: ...
    def trade_history(self, cursor: str | None) -> HistoryPage: ...
    def positions(self) -> list[ExchangePositionSnapshot]: ...
```

Implementations:

```text
VirtualExecutionProvider
BlofinDemoExecutionProvider
BlofinLiveExecutionProvider
```

Demo and live use the same code with different immutable base URLs.

### 4.2 Services

```text
blofin_private_client.py       Signing, REST requests and response validation
blofin_private_websocket.py    Login, heartbeat, subscriptions and reconnect
exchange_execution.py          Command validation and idempotent submission
exchange_reconciliation.py     REST truth comparison and repair
exchange_event_processor.py    Order/fill/position/account event application
exchange_risk.py               Pre-trade and account-wide safety limits
exchange_models.py             Normalized provider-independent types
```

The dashboard calls the execution service, never the BloFin client directly.

## 5. Database changes

### 5.1 Extend `exchange_connections`

Add:

```text
connection_status
verified_permissions
account_uid
connection_error
last_verified_at
last_rest_sync_at
last_websocket_event_at
demo_trading_enabled
live_trading_enabled
suspended_at
suspension_reason
```

Connection statuses:

```text
saved
verifying
verified_read_only
verified_trade
invalid
suspended
revoked
```

### 5.2 `exchange_orders`

```text
id
user_id
connection_id
execution_mode
local_trade_id
client_order_id
exchange_order_id
instrument_id
side
position_side
margin_mode
order_type
reduce_only
requested_price
requested_contracts
filled_contracts
remaining_contracts
average_fill_price
state
tp/sl fields
submitted_at
acknowledged_at
completed_at
last_exchange_update_at
last_error_code
last_error_message
version
```

Unique constraints:

```text
(connection_id, client_order_id)
(connection_id, exchange_order_id)
```

### 5.3 `exchange_fills`

One row per BloFin trade execution:

```text
id
exchange_order_id
exchange_trade_id
price
contracts
base_quantity
fee
fee_currency
realized_pnl
filled_at
```

`(connection_id, exchange_trade_id)` must be unique so WebSocket and REST
cannot insert the same fill twice.

### 5.4 Snapshot and audit tables

```text
exchange_positions
exchange_balances
exchange_events
exchange_sync_state
exchange_command_outbox
```

`exchange_events` stores redacted inbound/outbound metadata, never headers,
signatures, secrets or passphrases.

## 6. Authentication client

Private REST requests require server-side construction of:

```text
ACCESS-KEY
ACCESS-SIGN
ACCESS-TIMESTAMP
ACCESS-NONCE
ACCESS-PASSPHRASE
```

Requirements:

- decrypt credentials only for the duration of one server-side operation;
- canonicalize the exact query string and compact JSON body before signing;
- generate a unique cryptographic nonce per request;
- use UTC milliseconds;
- enforce connect/read timeouts;
- retry only safe reads automatically;
- never blindly retry order creation with a new `clientOrderId`;
- redact request headers and bodies from errors and logs;
- parse BloFin error codes into stable internal error categories.

## 7. Connection verification

The Account UI receives a **Test connection** action.

Verification sequence:

1. Decrypt credentials server-side.
2. Read API-key information when available.
3. Read futures balance.
4. Read position mode and margin settings.
5. Read active positions and active orders.
6. Record verified permissions and account identity.
7. Compare the configured environment with the responding endpoint.
8. Leave trading disabled.

The UI receives only:

```text
verified/failed
demo/live
READ/TRADE capability
masked API-key hint
account currency
last verification time
redacted failure reason
```

## 8. Idempotent order lifecycle

Submission sequence:

1. Validate authenticated user and fresh step-up authorization.
2. Validate connection, execution mode and trading switches.
3. Load current BloFin instrument constraints.
4. Validate tick size, contract lot, minimum/maximum size and leverage tier.
5. Apply local risk limits.
6. Generate one `clientOrderId`.
7. Commit a `pending_submission` order and command-outbox row.
8. Background worker claims the command with a database lock.
9. Submit to BloFin using the stored `clientOrderId`.
10. Persist BloFin `orderId` and acknowledgement.
11. If the HTTP result is unknown, query by client ID before any retry.
12. Apply WebSocket/REST fills idempotently.

State mapping:

```text
pending_submission
submitted
live
partially_filled
filled
cancel_pending
cancelled
partially_cancelled
rejected
unknown_requires_reconciliation
```

## 9. WebSocket and reconciliation

Private channels:

- orders;
- algo orders;
- positions;
- account.

Worker behavior:

- authenticate after every connection;
- subscribe only after login succeeds;
- send heartbeat and detect stale connections;
- reconnect with capped exponential backoff and jitter;
- persist the last event time;
- treat events as at-least-once delivery;
- deduplicate by exchange IDs and update times;
- run full REST reconciliation after every reconnect;
- periodically reconcile even while WebSocket is healthy.

Reconciliation compares:

```text
local active orders vs BloFin active orders
local cumulative fills vs BloFin trade history
local positions vs BloFin positions
local balance/equity vs BloFin account balance
```

Any unexplained mismatch suspends new submissions but continues read-only
synchronization and alerts the user/admin.

## 10. Risk and safety gates

All gates must pass:

```text
EXCHANGE_EXECUTION_WORKER_ENABLED
EXCHANGE_DEMO_TRADING_ALLOWED
EXCHANGE_LIVE_TRADING_ALLOWED
connection.trading_enabled
user live-trading approval
fresh email or Telegram step-up approval
connection verified with TRADE permission
WebSocket/REST reconciliation healthy
market data fresh
instrument live
order within risk limits
```

Initial limits:

- maximum order notional;
- maximum leverage;
- maximum risk per trade;
- maximum aggregate open-stop risk;
- maximum active order count;
- maximum daily realized loss;
- maximum allowed quote age;
- maximum reconciliation age;
- reduce-only enforcement for close commands;
- server-wide emergency kill switch.

Live trading must fail closed: an unavailable dependency blocks new orders but
must not block cancellation or reduce-only emergency closure.

## 11. UI plan

### Account

```text
Credentials saved
Test connection
Connection status
Verified permissions
Last REST sync
Last WebSocket event
Enable demo trading
Enable live trading
Suspend connection
Remove credentials
```

Live enablement requires a confirmation showing limits and a fresh email or
Telegram approval.

### Global mode control and calculator

The global header has a prominent platform toggle immediately to the left of
the logged-in user email address:

```text
Paper mode | BloFin real API
```

It must fail closed. Paper is the default, and a BloFin selection is reverted
unless the private execution provider is installed, the live connection is
verified, the server permits live execution, the user connection has trading
enabled, reconciliation is healthy, and step-up approval is fresh.

Internally, retain an immutable execution destination:

```text
Virtual
BloFin Demo
BloFin Live
```

The final confirmation shows:

- destination and environment;
- instrument and side;
- contracts and base-asset equivalent;
- price/order type;
- margin mode, position mode and leverage;
- reduce-only status;
- TP/SL and trigger sources;
- maximum loss and portfolio risk after submission;
- estimated fees and funding warning.

### Orders and positions

Separate tables:

```text
Active orders
Open exchange positions
Order history
Fill history
Reconciliation status
```

Exchange-confirmed and virtual records must be visually distinct.

### Disclaimer and confirmation

The login disclaimer, Account connection notice, and final order confirmation
must distinguish Paper Mode from BloFin Real API Mode. They must explain that:

- paper orders are virtual and never reach an exchange;
- real API mode can create real gains, losses, fees, funding and liquidation;
- saving credentials alone does not enable trading;
- market volatility, slippage, liquidity, API errors, stale data, outages,
  software defects and reconciliation failures can affect execution;
- users must secure keys, review orders and monitor BloFin directly;
- no availability, execution, profitability or loss-prevention guarantee is
  provided.

## 12. Telegram events

Add idempotent event types:

```text
exchange_order_submitted
exchange_order_rejected
exchange_order_partially_filled
exchange_order_filled
exchange_order_cancelled
exchange_position_closed
exchange_connection_suspended
exchange_reconciliation_failed
daily_loss_limit_reached
```

Messages must identify `DEMO` or `LIVE` prominently and never contain account
credentials or unredacted API errors.

## 13. Delivery phases and acceptance criteria

### Phase A — Read-only private integration

Deliver:

- signed REST client;
- Test connection;
- balance, positions, active orders and history import;
- connection status and redacted audit events.

Accept when:

- invalid signatures expose no secrets;
- demo and live cannot be confused;
- repeated synchronization is idempotent;
- trading remains impossible.

### Phase B — Demo execution

Deliver:

- command outbox;
- demo place/cancel/close;
- exchange orders and fills;
- private WebSocket workers;
- restart reconciliation;
- Telegram order events.

Accept when automated tests prove:

- a timeout cannot duplicate an order;
- partial fills aggregate exactly once;
- cancel/fill races converge to BloFin truth;
- restarts recover all missed fills;
- local position and balance match demo BloFin.

### Phase C — Advanced demo behavior

Deliver:

- attached TP/SL;
- trigger/algo orders;
- post-only, IOC and FOK mapping;
- cross/isolated and hedge-mode validation;
- partial close and reduce-only controls;
- fees and funding ledger.

Accept when every calculator option has an exchange round-trip test and an
explicit unsupported combination is rejected before submission.

### Phase D — Live readiness

Deliver:

- server and per-user live switches;
- step-up approval;
- risk limits and daily-loss lock;
- admin health and emergency stop;
- backup/restore and credential-rotation runbooks.

Accept when live submission remains blocked under every failed gate and a
read-only production account can reconcile continuously without errors.

### Phase E — Limited live launch

Launch conditions:

- one internal account;
- minimum practical order size;
- low leverage;
- strict notional/daily-loss caps;
- active monitoring;
- documented rollback and manual BloFin access.

Expand only after an observed stability period and reconciliation review.

## 14. Test matrix

Required tests:

- official signature fixtures and body canonicalization;
- clock skew, duplicate nonce and authentication failures;
- rate limiting and retry behavior;
- instrument rounding and contract/base conversion;
- every order type and rejection path;
- partial fill, cancel race and close race;
- duplicate WebSocket event delivery;
- disconnect/reconnect and missed-event recovery;
- stale market data and stale reconciliation blocks;
- cross/isolated and net/hedge validation;
- risk, leverage, order-count and daily-loss limits;
- credential encryption, wrong key, replacement and removal;
- multi-user isolation;
- demo/live separation;
- Telegram idempotency and redaction;
- kill-switch behavior;
- database migration and rollback.

## 15. Deployment and rollback

Deployment order:

1. Back up MariaDB and `.env` encryption secret.
2. Apply additive exchange schema migration.
3. Deploy code with every execution switch off.
4. Run read-only verification and reconciliation.
5. Enable demo worker only.
6. Run demo acceptance suite.
7. Enable live code path with global live switch still off.
8. Complete security review and limited-launch approval.

Rollback:

- disable global order submission first;
- keep read-only reconciliation running;
- cancel or close directly in BloFin when necessary;
- never roll database state backward while exchange orders are active;
- preserve audit, order and fill rows for investigation.

## 16. Recommended next implementation package

Start with Phase A only:

```text
blofin_private_client.py
exchange_models.py
exchange_connections schema extension
exchange_orders/fills/positions/balances/events tables
Test connection UI
read-only balance/position/order reconciliation
redacted audit logging
```

Phase A provides the account truth and security foundation that every trading
operation depends on, while keeping exchange order placement impossible.
## Implemented live execution test stage

The application now contains the signed private REST execution path for real BloFin LIVE orders. It is protected by the server kill switch, per-user verified-key switch and per-order confirmation. Exchange state remains authoritative and is refreshed through the existing account/position/order/history readers.
