import textwrap
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from .build_host import PROCESS, build
from datetime import datetime, UTC


class TestHost(TestCase):
    def test_host(self):
        trade = Mock()
        ns = dict(State=SimpleNamespace(PAUSED=1), Trade=trade, datetime=datetime, UTC=UTC)
        exec(textwrap.dedent(PROCESS), ns)
        for state, positions, budget in [
            (1, [], True),
            (1, [1], True),
            (2, [], True),
            (1, [], False),
        ]:
            bot = Mock(_refresh_host=0, state=state, strategy=type("LeoHost", (), {})())
            bot.config = dict(
                max_open_trades=14,
                exchange=dict(shared_usdm_margin=dict(leo_worker=dict(orderwise_budget=budget))),
            )
            trade.get_open_trades.return_value = positions
            if state == 1 and not positions and budget:
                ns["process"](bot)
                bot.exchange.publish_nfi_reserve.assert_called_once()
                bot.exchange.set_entry_routing_active.assert_called_once_with(True)
            else:
                with self.assertRaises(RuntimeError):
                    ns["process"](bot)
                bot.exchange.publish_nfi_reserve.assert_not_called()
                bot.exchange.set_entry_routing_active.assert_called_once_with(False)
            bot.enter_positions.assert_not_called()
            bot.exit_positions.assert_not_called()
            bot.manage_open_orders.assert_not_called()

    def test_wrong_release(self):
        with self.assertRaises(ValueError):
            build(b"", None)

    def test_quiet(self):
        from .observer import quiet_observation

        stream = Mock(asof=60000)
        clocks = stream.engine.hedge_tape_decision_clocks
        clocks.return_value = [60000, 70000]
        prices = Mock()
        prices.ready.return_value = True

        def check(t=65000, last=60109):
            return quiet_observation(stream, None, prices, t, last)

        self.assertTrue(check())
        self.assertFalse(check(last=59999))
        self.assertFalse(check(last=65000))
        self.assertFalse(check(70000))
        self.assertFalse(check(75000, 70100))
        clocks.return_value.append(65000)
        self.assertFalse(check())
        clocks.return_value.clear()
        prices.ready.return_value = False
        self.assertFalse(check())
