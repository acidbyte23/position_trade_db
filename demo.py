import json
from pathlib import Path

from trade_manager import TradeDatabase


db_file = Path("trade_db.json")
if db_file.exists():
    db_file.unlink()

db = TradeDatabase(
    db_file,
    initial_capital="10000",
    currency="USD",
)

print("OPEN TRADE 1")
trade_1 = db.open_trade(
    symbol="BTCUSDT",
    side="long",
    entry_price="60000",
    stop_loss="59000",
    max_loss_pct="1",
    quantity_step="0.00001",
    leverage="3",
)
print(json.dumps(trade_1, indent=2))

print("\nACCOUNT AFTER OPENING TRADE 1")
print(json.dumps(db.account_summary(), indent=2))

print("\nCALCULATION WHILE TRADE 1 IS STILL OPEN")
calculation_2 = db.calculate_position(
    side="short",
    entry_price="3000",
    stop_loss="3060",
    max_loss_pct="1",
    quantity_step="0.001",
    leverage="3",
)
print(json.dumps(calculation_2, indent=2))
print(
    "\nNotice: sizing_capital is 9900 because the open BTC trade "
    "is assumed to lose its 100 stop risk."
)

print("\nCLOSE TRADE 1 AT A PROFIT")
closed_trade_1 = db.close_trade(
    trade_1["id"],
    exit_price="63000",
    fees="5",
)
print(json.dumps(closed_trade_1, indent=2))

print("\nACCOUNT AFTER CLOSING TRADE 1")
print(json.dumps(db.account_summary(), indent=2))

print("\nNEXT CALCULATION USES UPDATED REALIZED CAPITAL")
calculation_3 = db.calculate_position(
    side="long",
    entry_price="100",
    stop_loss="98",
    max_loss_pct="1",
    quantity_step="0.01",
)
print(json.dumps(calculation_3, indent=2))
