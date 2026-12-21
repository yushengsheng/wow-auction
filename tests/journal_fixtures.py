"""Complete Journal collaborators for tests that deliberately bypass its IO init."""
from unittest.mock import Mock

from wow_auction.desktop import Journal
from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.mailbox_profit import MailProfitStore


def cashflow_stub():
    store = Mock(spec=MailProfitStore)
    store.warning.return_value = ""
    store.record_purchases.return_value = 0
    store.import_accounting_purchases.return_value = 0
    return store


def make_journal(accounting=None, *, rules=(), history=None, cashflow=None):
    journal = object.__new__(Journal)
    journal.rules = tuple(rules)
    journal.accounting = accounting if accounting is not None else Mock(spec=AccountingStore)
    if accounting is None:
        journal.accounting.rule_progress.return_value = {}
        journal.accounting.warning.return_value = ""
        journal.accounting.view_revision.return_value = ("fixture-store", 1, 2, 3)
    journal.history = history if history is not None else Mock()
    journal.mailbox_profit = cashflow if cashflow is not None else cashflow_stub()
    return journal
