"""Real Lua quote evidence through desktop parsing, history and candles."""
import json
import unittest

import app_ui
import desktop
import market_history
import test_transport
import test_market_lua


@unittest.skipUnless(test_market_lua.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class PriceEvidenceTests(unittest.TestCase):
    def quote(self, sellers):
        raw = test_transport.QueryBackoffIntegrationTests().lua_snapshot('''
local r=rule({minSellers=%d,minQuantity=50,filterEnabled=true})
DB.config.rules={r}
market({row(60,28,1),row(60,18,1,{"player"},18),row(60,7,1),row(70,100,3)},r)
''' % sellers)
        return desktop.parse_snapshot(json.dumps(raw))["items"][0]

    def test_proven_lower_bound_becomes_real_price_candle(self):
        item = self.quote(1)
        self.assertEqual(item["priceStatus"], "valid")
        self.assertEqual(item["priceSellersLowerBound"], 1)
        self.assertFalse(item["sellerCountKnown"])
        point = market_history._point(item, 1000)
        restored = market_history._point(json.loads(json.dumps(point)), 1000)
        candle = app_ui.build_candles([restored], 900, 1100, 180)[0]
        self.assertEqual((candle["open"],candle["close"],candle["samples"]), (60,60,1))
        self.assertFalse(restored["sellerCountKnown"])

    def test_insufficient_bound_does_not_select_higher_quote_or_candle(self):
        item = self.quote(2)
        self.assertEqual(item["priceStatus"], "unknown")
        point = market_history._point(item, 1000)
        self.assertFalse(point["valid"])
        self.assertEqual(app_ui.build_candles([point],900,1100,180), [])


if __name__ == "__main__":
    unittest.main()
