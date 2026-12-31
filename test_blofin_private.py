import base64
import hashlib
import hmac
import unittest
from decimal import Decimal

from blofin_private import BloFinPrivateClient, BloFinPrivateAPIError


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers, data, timeout):
        path = "/" + url.split("/", 3)[-1]
        self.calls.append((method, path, headers, data, timeout))
        return FakeResponse(self.routes[path])


def ok(data):
    return {"code": "0", "msg": "success", "data": data}


class BloFinPrivateClientTests(unittest.TestCase):
    def client(self, session):
        return BloFinPrivateClient(
            api_key="api-key",
            api_secret="secret",
            passphrase="passphrase",
            environment="live",
            session=session,
            timestamp_ms=lambda: 1700000000123,
            nonce_factory=lambda: "fixed-nonce",
        )

    def test_signature_matches_documented_algorithm(self):
        path = "/api/v1/account/balance?productType=USDT-FUTURES"
        prehash = path + "GET" + "1700000000123" + "fixed-nonce"
        expected_hex = hmac.new(
            b"secret", prehash.encode(), hashlib.sha256
        ).hexdigest().encode()
        expected = base64.b64encode(expected_hex).decode()
        self.assertEqual(
            BloFinPrivateClient.signature(
                secret="secret",
                request_path=path,
                method="GET",
                timestamp="1700000000123",
                nonce="fixed-nonce",
            ),
            expected,
        )

    def test_balance_is_parsed_and_request_is_signed(self):
        path = "/api/v1/account/balance?productType=USDT-FUTURES"
        session = FakeSession({
            path: ok({
                "ts": "1700000000000",
                "totalEquity": "1010",
                "details": [{
                    "currency": "USDT",
                    "equity": "1005",
                    "balance": "1000",
                    "available": "800",
                    "availableEquity": "805",
                    "frozen": "100",
                    "orderFrozen": "95",
                    "unrealizedPnl": "5",
                    "isolatedEquity": "50",
                    "bonus": "0",
                    "ts": "1700000000000",
                }],
            }),
        })
        snapshot = self.client(session).futures_account_snapshot()
        self.assertEqual(snapshot.total_equity, Decimal("1010"))
        self.assertEqual(snapshot.available_equity, Decimal("805"))
        method, called_path, headers, data, _ = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(called_path, path)
        self.assertEqual(headers["ACCESS-KEY"], "api-key")
        self.assertEqual(headers["ACCESS-TIMESTAMP"], "1700000000123")
        self.assertEqual(headers["ACCESS-NONCE"], "fixed-nonce")
        self.assertTrue(headers["ACCESS-SIGN"])
        self.assertIsNone(data)

    def test_api_key_info_is_parsed(self):
        session = FakeSession({
            "/api/v1/user/query-apikey": ok({
                "uid": "123",
                "apiName": "position-control",
                "readOnly": 1,
                "ips": ["203.0.113.10"],
            })
        })
        info = self.client(session).api_key_info()
        self.assertEqual(info.uid, "123")
        self.assertTrue(info.read_only)
        self.assertEqual(info.bound_ips, ("203.0.113.10",))

    def test_api_errors_do_not_echo_credentials(self):
        session = FakeSession({
            "/api/v1/user/query-apikey": {
                "code": "401",
                "msg": "invalid signature",
                "data": None,
            }
        })
        with self.assertRaises(BloFinPrivateAPIError) as raised:
            self.client(session).api_key_info()
        self.assertNotIn("api-key", str(raised.exception))
        self.assertNotIn("secret", str(raised.exception))

    def test_positions_orders_and_history_use_private_endpoints(self):
        session = FakeSession({
            "/api/v1/account/positions": ok([
                {
                    "positionId": "p1",
                    "instId": "SOL-USDT",
                    "positions": "2",
                    "unrealizedPnl": "3.5",
                }
            ]),
            "/api/v1/trade/orders-pending?limit=100": ok([
                {
                    "orderId": "o1",
                    "instId": "BTC-USDT",
                    "state": "live",
                }
            ]),
            "/api/v1/trade/orders-history?limit=100": ok([
                {
                    "orderId": "o2",
                    "instId": "XRP-USDT",
                    "state": "filled",
                }
            ]),
            "/api/v1/trade/orders-tpsl-pending?limit=100": ok([
                {
                    "tpslId": "tp-pending-1",
                    "instId": "SOL-USDT",
                    "positionSide": "net",
                    "state": "live",
                    "tpTriggerPrice": "180",
                    "slTriggerPrice": "120",
                }
            ]),
            "/api/v1/trade/orders-tpsl-history?limit=100": ok([
                {
                    "tpslId": "t1",
                    "instId": "SOL-USDT",
                    "state": "effective",
                    "type": "tp",
                }
            ]),
            "/api/v1/account/positions-history?limit=100": ok([
                {
                    "historyId": "h1",
                    "instId": "ETH-USDT",
                    "realizedPnl": "4.2",
                }
            ]),
        })
        client = self.client(session)
        self.assertEqual(client.positions()[0]["positionId"], "p1")
        self.assertEqual(client.active_orders()[0]["orderId"], "o1")
        self.assertEqual(client.order_history()[0]["orderId"], "o2")
        self.assertEqual(
            client.active_tpsl_orders()[0]["tpslId"],
            "tp-pending-1",
        )
        self.assertEqual(
            client.tpsl_order_history()[0]["tpslId"],
            "t1",
        )
        self.assertEqual(
            client.position_history()[0]["historyId"], "h1"
        )

    def test_position_history_accepts_begin_filter(self) -> None:
        session = FakeSession({
            (
                "/api/v1/account/positions-history?"
                "begin=1782864000000&limit=100"
            ): ok([
                {
                    "historyId": "h-filtered",
                    "instId": "BTC-USDT",
                }
            ]),
        })
        client = self.client(session)
        rows = client.position_history(begin="1782864000000")
        self.assertEqual(rows[0]["historyId"], "h-filtered")


def test_position_history_updated_since_keeps_newer_trade(self) -> None:
    session = FakeSession({
        "/api/v1/account/positions-history?limit=100": ok([
            {
                "historyId": "btc-20-aug",
                "instId": "BTC-USDT",
                "updateTime": "1787233502000",
                "realizedPnl": "0.27",
            },
            {
                "historyId": "xrp-13-aug",
                "instId": "XRP-USDT",
                "updateTime": "1786642280000",
                "realizedPnl": "-0.25",
            },
        ]),
    })
    client = self.client(session)
    rows = client.position_history(
        updated_since="1786924800000",
        all_pages=True,
    )
    self.assertEqual(
        [row["historyId"] for row in rows],
        ["btc-20-aug"],
    )
    request_paths = [call[1] for call in session.calls]
    self.assertEqual(
        request_paths,
        ["/api/v1/account/positions-history?limit=100"],
    )
    self.assertFalse(
        any("begin=" in path for path in request_paths),
    )

def test_position_history_updated_since_filters_on_update_time(
    self,
) -> None:
    session = FakeSession({
        "/api/v1/account/positions-history?limit=100": ok([
            {
                "historyId": "opened-old-closed-new",
                "instId": "BTC-USDT",
                "createTime": "1786642280000",
                "updateTime": "1787233502000",
            },
        ]),
    })
    client = self.client(session)
    rows = client.position_history(
        updated_since="1786924800000",
        all_pages=True,
    )
    self.assertEqual(len(rows), 1)
    self.assertEqual(
        rows[0]["historyId"],
        "opened-old-closed-new",
    )


def test_set_leverage_normalizes_ui_decimal_to_integer_string(self):
    session = FakeSession({
        "/api/v1/account/set-leverage": ok({
            "leverage": "3",
            "marginMode": "isolated",
            "instId": "XRP-USDT",
            "positionSide": "net",
        })
    })
    self.client(session).set_leverage(
        inst_id="XRP-USDT",
        leverage=Decimal("3.00"),
        margin_mode="isolated",
        position_side="net",
    )
    _method, _path, _headers, body, _timeout = session.calls[0]
    self.assertIn('"leverage":"3"', body)
    self.assertNotIn('"leverage":"3.0"', body)
    self.assertNotIn('"positionSide"', body)

def test_set_leverage_rejects_fractional_multiplier(self):
    session = FakeSession({})
    with self.assertRaises(ValueError):
        self.client(session).set_leverage(
            inst_id="XRP-USDT",
            leverage=Decimal("3.5"),
            margin_mode="isolated",
            position_side="net",
        )


if __name__ == "__main__":
    unittest.main()

class BloFinPrivateTradingTests(unittest.TestCase):
    def client(self, session):
        return BloFinPrivateClient(
            api_key="api-key",
            api_secret="secret",
            passphrase="passphrase",
            environment="live",
            session=session,
            timestamp_ms=lambda: 1700000000123,
            nonce_factory=lambda: "fixed-nonce",
        )

    def test_place_order_sends_exchange_fields(self):
        session = FakeSession({
            "/api/v1/trade/order": ok([{
                "orderId": "28150801",
                "clientOrderId": "pc123",
                "code": "0",
                "msg": "",
            }])
        })
        result = self.client(session).place_order(
            inst_id="BTC-USDT",
            margin_mode="cross",
            position_side="net",
            side="buy",
            order_type="limit",
            size="2",
            price="60000",
            reduce_only=False,
            client_order_id="pc123",
            take_profit="65000",
            stop_loss="58000",
            tp_trigger_price_type="mark",
            sl_trigger_price_type="last",
        )
        self.assertEqual(result["orderId"], "28150801")
        method, path, _headers, body, _timeout = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/v1/trade/order")
        self.assertIn('"orderType":"limit"', body)
        self.assertIn('"size":"2"', body)
        self.assertIn('"tpOrderPrice":"-1"', body)
        self.assertIn('"slOrderPrice":"-1"', body)

    def test_cancel_order_uses_private_cancel_endpoint(self):
        session = FakeSession({
            "/api/v1/trade/cancel-order": ok({
                "orderId": "o1", "clientOrderId": "pc1", "code": "0"
            })
        })
        result = self.client(session).cancel_order(order_id="o1", inst_id="BTC-USDT")
        self.assertEqual(result["orderId"], "o1")
        self.assertEqual(session.calls[0][1], "/api/v1/trade/cancel-order")

    def test_position_mode_is_read(self):
        session = FakeSession({
            "/api/v1/account/position-mode": ok({"positionMode": "net_mode"})
        })
        self.assertEqual(self.client(session).position_mode(), "net_mode")
