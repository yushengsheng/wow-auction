"""Real Lua quote evidence through desktop parsing, history and candles."""
import json
import unittest

from wow_auction.ui.auction_market_ui import aggregate_candles, normalise_samples
import wow_auction.desktop as desktop
import wow_auction.storage.market_history as market_history
import tests.test_transport as test_transport
import tests.test_market_lua as test_market_lua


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
        samples = normalise_samples([restored])
        candle = aggregate_candles(samples, 180)[0]
        self.assertEqual((candle["open"], candle["close"], candle["count"]), (60, 60, 1))
        self.assertFalse(restored["sellerCountKnown"])

    def test_legacy_seller_threshold_keeps_best_ask_in_real_quote_and_candle(self):
        item = self.quote(2)
        self.assertEqual(item["priceStatus"], "valid")
        point = market_history._point(item, 1000)
        self.assertTrue(point["valid"])
        self.assertEqual(point["price"], 60)
        samples = normalise_samples([point])
        self.assertEqual(aggregate_candles(samples, 180)[0]["open"], 60)


if __name__ == "__main__":
    unittest.main()
