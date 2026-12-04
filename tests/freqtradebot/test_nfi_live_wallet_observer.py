from decimal import Decimal
from unittest.mock import Mock

import pandas as pd
from sqlalchemy import create_engine

from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import capture_once
from freqtrade.persistence import Order, Trade
from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import STEP
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import LiveWalletJournal
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_marks import LiveWalletBasis


def test_one_shot_observer_reads_native_ledger_and_publishes_scoped_basis(tmp_path):
    ledger = tmp_path / "trades.sqlite"
    engine = create_engine(f"sqlite:///{ledger}")
    try:
        Trade.__table__.create(engine)
        Order.__table__.create(engine)
    finally:
        engine.dispose()
    previous_bytes = ledger.read_bytes()
    clock = pd.Timestamp("2026-12-04T02:40:00Z")
    basis = LiveWalletBasis(clock, Decimal("1000.10"), ())
    collector = Mock()
    collector.capture.return_value = basis
    journal = LiveWalletJournal(tmp_path, "verified-binance-test-account")

    expected = {"bucket": clock.isoformat(), "open_campaigns": 0}
    assert capture_once(collector, ledger, journal, clock + STEP / 10) == expected
    collector.capture.assert_called_once_with(clock, ())
    assert journal.read(clock) == basis
    assert ledger.read_bytes() == previous_bytes
