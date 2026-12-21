"""Behavior checks for migration and data contracts; no real game calls."""
from dataclasses import asdict
from wow_auction import APP_VERSION
import json
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import Config, Rule, ValidationError, money_to_copper, parse_market_item, ProtocolClient
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from wow_auction.bridge.winbridge import InputStopped
import tests.test_desktop as test_desktop


class UpgradeRulesTests(unittest.TestCase):
    def test_legacy_settings_keep_prices_and_limits_but_remove_cancels(self):
        old = {"itemId": 3372, "buyMax": 0, "buyBatch": 1, "buyCap": 3,
               "sellMin": 46, "sellFallback": 100, "sellBatch": 5, "maxListed": 25,
               "cancelBelow": 100, "cancelUndercut": 1}
        rule = Rule.parse(old)
        self.assertFalse(rule.buyEnabled)
        self.assertTrue(rule.sellEnabled)
        self.assertEqual((rule.sellMin, rule.sellBatch, rule.maxListed), (46, 5, 25))
        self.assertEqual((rule.minSellers, rule.minQuantity), (2, 50))
        self.assertNotIn("cancelBelow", asdict(rule))
        self.assertEqual(rule.wire().split(",")[8:10], ["0", "0"])
        self.assertFalse(rule.strategyEnabled)
        self.assertEqual(rule.strategyThreshold, 100)

    def test_strategy_wire_roundtrip_and_integer_boundaries(self):
        for threshold in (0, 100, 100_000_000):
            rule = Rule.parse({**asdict(Rule(3372)), "strategyEnabled": True, "strategyThreshold": threshold})
            self.assertEqual(len(rule.wire().split(",")), 20)
            self.assertEqual(rule.wire().split(",")[17:19], ["1", "0"])
            self.assertEqual(Config.parse({"rules": [asdict(rule)]}).rules, (rule,))
        for change in ({"strategyEnabled": 1}, {"strategyEnabled": "false"}, {"strategyThreshold": True},
                       {"strategyThreshold": -1}, {"strategyThreshold": 100_000_001}, {"strategyThreshold": 1.5}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                Rule.parse({**asdict(Rule(3372)), **change})

    def test_strategy_telemetry_preserves_evidence_and_rejects_invalid_data(self):
        item = {**snapshot()["items"][0], "aheadQuantity": 100, "aheadQuantityKnown": True,
                "strategyReferencePrice": 100, "strategyState": "append_batch"}
        result = parse_market_item(item)
        for key in ("aheadQuantity", "aheadQuantityKnown", "strategyReferencePrice", "strategyState"):
            self.assertEqual(result[key], item[key])
        for state in ("disabled", "first_batch", "wait_sellout", "append_batch", "wait_interval", "follow_lower", "limit", "unknown"):
            self.assertEqual(parse_market_item({**item, "strategyState": state})["strategyState"], state)
        for change in ({"aheadQuantity": -1}, {"aheadQuantity": 10**15 + 1}, {"aheadQuantity": True},
                       {"aheadQuantityKnown": 1}, {"strategyReferencePrice": 1.5}, {"strategyState": "go"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                parse_market_item({**item, **change})
        legacy = parse_market_item(snapshot()["items"][0])
        self.assertFalse(legacy["aheadQuantityKnown"])
        self.assertEqual(legacy["strategyState"], "unknown")

    def test_zero_buy_batch_is_a_valid_disabled_buy(self):
        rule = Rule.parse({**asdict(Rule(3371)), "buyBatch": 0, "buyMax": 19})
        self.assertEqual(rule.buyBatch, 0)
        self.assertEqual(rule.wire().split(",")[2], "0")

    def test_empty_and_unchecked_rules_preserve_user_choice(self):
        self.assertEqual(Config.parse({"rules": []}).rules, ())
        rule = Rule.parse({**asdict(Rule(3371)), "enabled": False, "buyEnabled": False, "sellEnabled": False})
        self.assertEqual(rule.wire().split(",")[10:13], ["0"] * 3)

    def test_market_thresholds_and_sell_modes_are_per_item(self):
        one = Rule(3371, minSellers=2, minQuantity=50, sellMode="market")
        two = Rule(3372, minSellers=5, minQuantity=200, sellMode="floor", sellMin=46)
        config = Config.parse({"rules": [asdict(one), asdict(two)]})
        self.assertEqual(config.rules, (one, two))
        changed = {**asdict(config.rules[0]), "minSellers": 9}
        new = Config.parse({"rules": [changed, asdict(config.rules[1])]})
        self.assertEqual(new.rules[1], two)
        self.assertEqual(new.rules[0].minSellers, 9)

    def test_money_exact_units_and_bounds(self):
        self.assertEqual(money_to_copper("1", "2", "3"), 10203)
        self.assertEqual(money_to_copper(10000, 0, 0), 100000000)
        for parts in ((0, 100, 0), (0, 0, 100), (10000, 0, 1), (0, 0, "1.5"), (True, 0, 0)):
            with self.subTest(parts=parts), self.assertRaises(ValidationError):
                money_to_copper(*parts)

    def test_fallback_zero_can_disable_no_listing_sale(self):
        rule = Rule.parse(asdict(Rule(3372, sellMin=46, sellFallback=0, sellBatch=5, maxListed=5)))
        self.assertEqual(rule.sellFallback, 0)

    def test_floor_and_market_modes_have_explicit_wire_values(self):
        for mode, wire in (("market", "0"), ("floor", "1")):
            rule = Rule.parse({**asdict(Rule(3372)), "sellMode": mode})
            self.assertEqual(rule.wire().split(",")[13], wire)

    def test_invalid_booleans_and_thresholds_are_not_silently_coerced(self):
        for changes in ({"enabled": "false"}, {"buyEnabled": 1}, {"minSellers": -1}, {"minQuantity": True}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                Rule.parse({**asdict(Rule(3372)), **changes})

    def test_new_config_is_not_sent_to_old_addon(self):
        bridge = FakeBridge([snapshot(telemetry={"challenge": "a" * 32, "frameSeq": 1, "publishedAt": 0})])
        with self.assertRaisesRegex(ValidationError, APP_VERSION):
            ProtocolClient(bridge).command("CONFIG", Config())
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_old_addon_action_does_not_prepare_unresolved_ledger(self):
        bridge = FakeBridge([snapshot(running=True, phase="ready", pending="buy",
            telemetry={"challenge": "a" * 32, "frameSeq": 1, "publishedAt": 0})])
        ledger = MemoryLedger()
        with self.assertRaisesRegex(ValidationError, APP_VERSION):
            ProtocolClient(bridge, ledger=ledger).step()
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(ledger.saves, [])
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_best_ask_does_not_require_seller_or_quantity_filter_thresholds(self):
        item = {**snapshot()["items"][0], "complete": True, "priceStatus": "valid", "filterEnabled": True,
                "sellerCountKnown": True, "priceSellers": 2, "priceQuantity": 50, "minSellers": 2, "minQuantity": 50}
        self.assertEqual(parse_market_item(item)["price"], 100)
        self.assertEqual(parse_market_item({**item, "priceSellersLowerBound": 1})["price"], 100)
        for changes in ({"priceSellers": 1}, {"priceQuantity": 49}, {"sellerCountKnown": False}):
            with self.subTest(changes=changes):
                self.assertEqual(parse_market_item({**item, **changes})['price'], 100)
        with self.assertRaises(ValidationError):
            parse_market_item({**item, 'complete': False})

    def test_reliable_seller_lower_bound_accepts_quote_without_inventing_exact_count(self):
        item = {**snapshot()["items"][0], "complete": True, "priceStatus": "valid", "filterEnabled": True,
                "sellerCountKnown": False, "priceSellers": 0, "priceSellersLowerBound": 1,
                "priceQuantity": 50, "minSellers": 1, "minQuantity": 50,
                "priceLevels": [{"price": 100, "quantity": 50, "sellers": 0, "sellersKnown": False,
                                 "sellersLowerBound": 1, "rowCount": 3, "ownQuantity": 5}]}
        parsed = test_desktop.parse_snapshot(json.dumps(snapshot(items=[item])))["items"][0]
        self.assertEqual(parsed["price"], 100)
        self.assertEqual(parsed["priceSellersLowerBound"], 1)
        self.assertEqual(parsed["priceSellers"], 0)
        self.assertFalse(parsed["sellerCountKnown"])
        self.assertEqual(parsed["priceLevels"][0]["sellersLowerBound"], 1)
        self.assertFalse(parsed["priceLevels"][0]["sellersKnown"])
        for change in ({"minSellers": 2}, {"priceQuantity": 49}):
            with self.subTest(change=change):
                self.assertEqual(parse_market_item({**item, **change})['price'], 100)
        with self.assertRaises(ValidationError):
            parse_market_item({**item, 'complete': False})

    def test_missing_seller_bound_stays_unknown_without_blocking_best_ask(self):
        item = {**snapshot()["items"][0], "complete": True, "priceStatus": "valid", "filterEnabled": True,
                "sellerCountKnown": False, "priceSellers": 0, "priceQuantity": 50,
                "minSellers": 0, "minQuantity": 50}
        self.assertEqual(parse_market_item(item)['price'], 100)
        parsed = parse_market_item({**item, "priceSellersLowerBound": 0})
        self.assertFalse(parsed["sellerCountKnown"])
        self.assertEqual(parsed["priceSellersLowerBound"], 0)

    def test_legacy_seller_bounds_default_only_from_known_exact_counts(self):
        item = {**snapshot()["items"][0], "sellerCountKnown": True, "priceSellers": 2, "priceQuantity": 50,
                "priceLevels": [{"price": 100, "quantity": 50, "sellers": 2, "sellersKnown": True}]}
        parsed = parse_market_item(item)
        self.assertEqual(parsed["priceSellersLowerBound"], 2)
        self.assertEqual(parsed["priceLevels"][0]["sellersLowerBound"], 2)
        item["sellerCountKnown"] = item["priceLevels"][0]["sellersKnown"] = False
        parsed = parse_market_item(item)
        self.assertEqual(parsed["priceSellersLowerBound"], 0)
        self.assertEqual(parsed["priceLevels"][0]["sellersLowerBound"], 0)

    def test_impossible_or_malformed_seller_bounds_are_rejected(self):
        item = {**snapshot()["items"][0], "priceQuantity": 50, "priceSellers": 2, "sellerCountKnown": True}
        for lower in (True, -1, 1.5, "1", None, 51, 3):
            with self.subTest(lower=lower), self.assertRaises(ValidationError):
                parse_market_item({**item, "priceSellersLowerBound": lower})
        level = {"price": 100, "quantity": 50, "sellers": 2, "sellersKnown": True}
        for lower in (True, -1, 1.5, "1", None, 51, 3):
            with self.subTest(level_lower=lower), self.assertRaises(ValidationError):
                parse_market_item({**item, "priceLevels": [{**level, "sellersLowerBound": lower}]})

    def test_exact_seller_count_cannot_exceed_quantity_even_with_a_valid_lower_bound(self):
        item = {**snapshot()["items"][0], "complete": True, "priceStatus": "valid", "filterEnabled": True,
                "sellerCountKnown": True, "priceSellers": 3, "priceSellersLowerBound": 1,
                "priceQuantity": 2, "minSellers": 1, "minQuantity": 1}
        with self.assertRaises(ValidationError):
            parse_market_item(item)
        level = {"price": 100, "quantity": 2, "sellers": 3, "sellersKnown": True, "sellersLowerBound": 1}
        with self.assertRaises(ValidationError):
            parse_market_item({**item, "priceSellers": 2, "priceLevels": [level]})

    def test_legacy_market_is_not_labelled_filtered_or_ranked(self):
        item = parse_market_item(snapshot()["items"][0])
        self.assertEqual(item["priceStatus"], "unknown")
        self.assertFalse(item["filterEnabled"])
        self.assertFalse(item["ownRowRankKnown"])

    def test_manual_pause_invalidates_already_queued_request(self):
        listener = test_desktop.F12ListenerTests().listener()
        old_token = listener.request_token()
        listener.cancel_requests()
        with self.assertRaises(InputStopped):
            listener.begin_request(old_token, True)
        self.assertTrue(listener.stop.is_set())
        self.assertFalse(listener.latched.is_set())
        listener.begin_request(listener.request_token(), True)
        self.assertFalse(listener.stop.is_set())


if __name__ == "__main__":
    unittest.main()
