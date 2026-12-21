"""Seller evidence remains exact when identity unions are deferred until needed."""
import unittest

import tests.test_market_lua as base


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class CollectMarketEvidenceLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def test_single_price_rows_keep_official_counts_with_incomplete_names(self):
        self.check_lua(r'''
local rows = {
    row(10, 100, 3, {"a"}),
    row(20, 100, 2, {"a", "a"}),
    row(30, 100, 4, {"", false}),
    row(40, 100, 5, {}),
}
local levels, available, malformed = collectMarket(rows, true)
assert(not malformed and available == 400 and #levels == 4)
for index, expected in ipairs({3, 2, 4, 5}) do
    local level = levels[index]
    assert(level.sellersKnown and level.sellers == expected and level.sellersLowerBound == expected)
end
''')

    def test_late_same_price_row_unions_original_names_after_other_prices(self):
        self.check_lua(r'''
local rows = {
    row(10, 10, 2, {"private-a", "private-b"}),
    row(20, 20, 1, {"private-z"}),
    row(10, 30, 2, {"private-b", "private-c"}),
    row(30, 40, 1, {"player"}, 40),
    row(10, 50, 2, {"private-c", "private-d"}),
}
local levels, available, malformed, rank, marketRows = collectMarket(rows, true)
assert(not malformed and available == 110 and rank == 4)
assert(#levels == 3 and levels[1].price == 10 and levels[1].quantity == 90)
assert(levels[1].sellersKnown and levels[1].sellers == 4 and levels[1].sellersLowerBound == 4)
assert(levels[1].rowCount == 3 and levels[3].own == 40)
assert(marketRows[2].price == 20 and marketRows[3].price == 10)
assert(not json({levels=arr(levels), rows=arr(marketRows)}):find("private-", 1, true))
''')

    def test_incomplete_first_names_keep_unknown_exact_count_and_proven_union(self):
        self.check_lua(r'''
local levels = collectMarket({
    row(10, 10, 2, {"a", "a"}),
    row(10, 20, 2, {"a", "b"}),
    row(10, 30, 2, {"b", "c"}),
}, true)
local level = levels[1]
assert(level.quantity == 60 and level.rowCount == 3)
assert(not level.sellersKnown and level.sellers == 0 and level.sellersLowerBound == 3)
''')

    def test_malformed_rows_do_not_contribute_deferred_seller_evidence(self):
        self.check_lua(r'''
local levels, available, malformed, rank = collectMarket({
    row(10, 1, 1, {"private-invalid"}, 2),
    row(10, 5, 1, {"private-valid"}),
    row(10, 5, 1, {"player"}, 5),
}, true)
local level = levels[1]
assert(malformed and available == 5 and rank == 3)
assert(level.quantity == 10 and level.own == 5 and level.rowCount == 2)
assert(level.sellersKnown and level.sellers == 2 and level.sellersLowerBound == 2)
''')

    def test_repeated_row_table_preserves_quantity_and_unique_identity(self):
        self.check_lua(r'''
local shared = row(10, 5, 2, {"a", "b"})
local levels, available, malformed = collectMarket({shared, shared, shared}, true)
local level = levels[1]
assert(not malformed and available == 15 and level.quantity == 15 and level.rowCount == 3)
assert(level.sellersKnown and level.sellers == 2 and level.sellersLowerBound == 2)
''')

    def test_ordinary_item_rows_keep_account_ownership_and_remove_identities(self):
        self.check_lua(r'''
local first = {buyoutAmount=30, quantity=2, totalNumberOfOwners=1, owners={"private-a"}, containsAccountItem=true}
local second = {buyoutAmount=30, quantity=3, totalNumberOfOwners=1, owners={"private-b"}}
local third = {buyoutAmount=10, quantity=4, totalNumberOfOwners=3, owners={"private-c"}}
local levels, available, malformed, rank, marketRows = collectMarket({first, second, third}, false)
assert(not malformed and available == 7 and rank == 1)
assert(levels[1].price == 10 and levels[1].sellersKnown and levels[1].sellers == 3)
assert(levels[2].price == 30 and levels[2].own == 2 and levels[2].sellers == 2)
assert(marketRows[1].ownKnown and marketRows[1].own == 2 and marketRows[2].own == 0)
assert(not json({levels=arr(levels), rows=arr(marketRows)}):find("private-", 1, true))
for _, level in ipairs(levels) do
    assert(level.ownerSet == nil and level.ownersComplete == nil and level.firstOwnerRow == nil)
end
''')


if __name__ == "__main__":
    unittest.main()
