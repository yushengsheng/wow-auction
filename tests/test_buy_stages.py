"""Ordered purchase limits and the real Python-to-Lua transaction boundary."""
from dataclasses import asdict, replace
import json
import unittest

import wow_auction.desktop as core
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver
import tests.test_market_lua as lua_base
import tests.test_trade_lua as trade_lua


def ladder():
    return core.Rule(3371, buyMax=200, buyCap=100, buyBatch=100, sellEnabled=False,
                     buyStages=(core.BuyStage(150, 100, 100), core.BuyStage(100, 40, 100),
                                core.BuyStage(50, 20, 50)))


class BuyStageTests(unittest.TestCase):
    def test_legacy_single_stage_and_explicit_list_round_trip(self):
        legacy = asdict(core.Rule(3371, buyMax=200, buyCap=100, buyBatch=100))
        legacy.pop('buyStages')
        single = core.Rule.parse(legacy)
        self.assertEqual(single.buy_stages, (core.BuyStage(200, 100, 100),))
        self.assertNotIn('buyStages', core.Config(rules=(single,)).to_dict()['rules'][0])
        config = core.Config(rules=(ladder(),))
        self.assertEqual(core.Config.parse(json.loads(json.dumps(config.to_dict()))), config)
        self.assertEqual(core.Config.parse(config.to_dict()), config)

    def test_stage_boundaries_count_each_purchase_only_once(self):
        rule = ladder()
        for total, index, bought, remaining, complete in (
                (0, 1, 0, 100, False), (99, 1, 99, 1, False), (100, 2, 0, 100, False),
                (150, 2, 50, 50, False), (200, 3, 0, 100, False), (299, 3, 99, 1, False),
                (300, 4, 0, 50, False), (350, 4, 50, 0, True), (999, 4, 50, 0, True)):
            with self.subTest(total=total):
                progress = rule.buy_progress(total)
                self.assertEqual((progress.index, progress.bought, progress.remaining, progress.complete),
                                 (index, bought, remaining, complete))
                self.assertEqual((progress.count, progress.total_cap), (4, 350))

    def test_hot_edit_reuses_confirmed_total_and_zero_stage_does_not_skip(self):
        rule = replace(ladder(), buyCap=50, buyStages=(core.BuyStage(0, 0, 100),))
        progress = rule.buy_progress(75)
        self.assertEqual((progress.index, progress.bought, progress.stage.buyMax, progress.stage.buyBatch),
                         (2, 25, 0, 0))
        self.assertFalse(progress.complete)

    def test_strict_stage_structure_ranges_and_stage_limit(self):
        value = asdict(ladder())
        for stages in (None, 'invalid', {}, [None], [{'buyMax': 1}],
                       [{'buyMax': 10, 'buyBatch': 1, 'buyCap': 1, 'extra': 0}],
                       [{'buyMax': True, 'buyBatch': 1, 'buyCap': 1}],
                       [{'buyMax': -1, 'buyBatch': 1, 'buyCap': 1}],
                       [{'buyMax': 1, 'buyBatch': 1, 'buyCap': 0}],
                       [{'buyMax': 1, 'buyBatch': 10001, 'buyCap': 1}],
                       [{'buyMax': 1, 'buyBatch': 1, 'buyCap': 10001}],
                       [{'buyMax': 1, 'buyBatch': 1, 'buyCap': 1}] * 10):
            with self.subTest(stages=stages), self.assertRaises(core.ValidationError):
                core.Rule.parse({**value, 'buyStages': stages})
        maximum = {**value, 'buyStages': [{'buyMax': 1, 'buyBatch': 0, 'buyCap': 1}] * 9}
        self.assertEqual(len(core.Rule.parse(maximum).buy_stages), 10)

    def test_progress_rejects_unknown_or_invalid_quantity(self):
        for total in (None, -1, True, 1.5, float('nan')):
            with self.subTest(total=total), self.assertRaises(core.ValidationError):
                ladder().buy_progress(total)

    def test_optional_wire_preserves_single_stage_and_encodes_order(self):
        single = core.Rule(3371, sellDuration=2)
        self.assertEqual(len(single.wire().split(',')), 19)
        self.assertEqual(len(replace(single, sellDuration=24).wire().split(',')), 20)
        fields = replace(ladder(), sellDuration=2).wire().split(',')
        self.assertEqual(len(fields), 30)
        self.assertEqual(fields[19:], ['2', '3', '150', '100', '100', '100', '40', '100', '50', '20', '50'])

    def test_large_config_is_allowed_and_uses_bounded_transport_packets(self):
        rule = replace(ladder(), buyMax=core.MAX_COPPER, buyCap=10000, buyBatch=10000,
                       sellMin=core.MAX_COPPER, sellFallback=core.MAX_COPPER,
                       minSellers=core.MAX_COPPER, minQuantity=core.MAX_COPPER,
                       buyStages=(core.BuyStage(core.MAX_COPPER, 10000, 10000),) * 9)
        config = core.Config.parse(core.Config(rules=tuple(replace(rule, itemId=n) for n in range(1, 101))).to_dict())
        from wow_auction.rule_transport import wire_chunks
        wire = core.make_command('CONFIG', 'request', config)
        self.assertGreater(len(wire), 8192)
        self.assertEqual(len(config.rules), 100)
        self.assertTrue(all(len(packet.encode('ascii')) <= 8192 for packet in wire_chunks(wire, 'fixture', 1)))

    def test_old_addon_refused_before_any_configuration_or_start_input(self):
        for operation in ('CONFIG', 'START', 'RESUME'):
            before = snapshot()
            bridge = FakeBridge([before])
            client = core.ProtocolClient(bridge)
            with self.subTest(operation=operation), self.assertRaisesRegex(core.ValidationError, '分阶段买入'):
                client.command(operation, core.Config(rules=(ladder(),)), run_id=before['runId'])
            self.assertEqual(bridge.commands, [])
            self.assertFalse(client.last_command['submitted'])

    def test_capability_is_parsed_and_supported_config_is_transmitted(self):
        before = snapshot()
        before['telemetry']['buyStagesVersion'] = 1
        self.assertEqual(core.parse_snapshot(json.dumps(before))['telemetry']['buyStagesVersion'], 1)
        bridge = FakeBridge([before, lambda b: snapshot(2, ack=b.commands[-1].split('|')[1])])
        core.ProtocolClient(bridge).command('CONFIG', core.Config(rules=(ladder(),)))
        self.assertEqual(bridge.commands[0].split('|')[5], ladder().wire())

    def test_driver_refuses_downgraded_addon_before_preparing_or_resuming(self):
        run = driver()
        run.config = core.Config(rules=(ladder(),))
        with self.assertRaisesRegex(core.ValidationError, '分阶段买入'):
            run._action_ready(snapshot())
        run._run_id, run._starting = 'fixture-run', None
        with self.assertRaisesRegex(core.ValidationError, '分阶段买入'):
            run._recover_state(snapshot(running=False))
        run.client.command.assert_not_called()
        self.assertIsNone(run.ledger.state['pending'])


@unittest.skipUnless(lua_base.DLL.is_file(), 'Existing Lua 5.1 DLL unavailable')
class BuyStageProtocolLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade_lua.TradeLuaTests.setUpClass()
        cls.lua = trade_lua.TradeLuaTests.lua

    def test_four_stages_through_real_config_challenge_quote_confirm_receipt(self):
        bridge = trade_lua.LuaTradeBridge(self, '{buyEnabled=false,sellEnabled=false}', setup_extra=r'''
local stageMarketPrice=200
command("WAA1|fixture-pause-config|HOLDALL",true,true)
AH.GetCommoditySearchResultInfo=function() return row(stageMarketPrice,1000,3) end
function ST_market(price)
    stageMarketPrice=price
    assert(not DB.transaction)
    if DB.run.runPaused then command("WAA1|fixture-resume-config|RESUME|"..DB.run.id,true,true)
    elseif S.intervalUntil then TL_clock.now=S.intervalUntil; tick()
    else startScan() end
    finishReads(TL_clock)
    planAction()
end
function TL_action()
    executeAction()
    if S.op and S.op.kind=='quote' then
        onEvent('COMMODITY_PRICE_UPDATED',stageMarketPrice,stageMarketPrice*S.op.intent.qty)
    elseif DB.transaction and DB.transaction.kind=='buy' then
        onEvent('COMMODITY_PURCHASE_SUCCEEDED',DB.transaction.itemId)
        finishBuy()
    end
end
''')
        try:
            book = MemoryLedger()
            client = core.ProtocolClient(bridge, ledger=book)
            rule = ladder()
            config = core.Config(budget=100000, rules=(rule,))
            client.command('CONFIG', config, require_config_ack=True)
            total, spent = 0, 0
            expected = [(200,100),(150,100),(100,40),(100,40),(100,20),(50,20),(50,20),(50,10)]
            for price, quantity in expected:
                bridge.execute(f'ST_market({price})')
                ready = client.snapshot()
                self.assertEqual((ready['pending'],ready['intent']['qty'],ready['intent']['total']),
                                 ('buy',quantity,quantity*price))
                confirmation = client.step(expected_action=ready)
                self.assertEqual(confirmation['pending'], 'confirm')
                self.assertEqual(confirmation['items'][0]['runBought'], total)
                finished = client.step(expected_action=confirmation)
                total += quantity
                spent += price*quantity
                self.assertEqual(finished['items'][0]['runBought'], total)
                self.assertEqual(finished['runSpent'], spent)
                self.assertIsNone(book.state['pending'])
            bridge.execute('ST_market(1)')
            final = client.snapshot()
            self.assertEqual(final['pending'], '')
            self.assertEqual(total, 350)
            self.assertEqual(book.state['bought']['3371'], 350)
            self.assertEqual(book.state['spent'], 47500)
            self.assertTrue(any(c.split('|')[2] == 'CHALLENGE' for c in bridge.commands))
        finally:
            bridge.close()


if __name__ == '__main__':
    unittest.main()
