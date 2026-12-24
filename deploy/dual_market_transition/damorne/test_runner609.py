from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from .runner609 import serve, run_account


class TestRunner(TestCase):
    def test_no_default_writes(self):
        with self.assertRaises(PermissionError):
            run_account(".", Event())

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_handoff(self, _):
        w = Mock()

        def feed(n, consumer, stop):
            for t in (10, 20, 30):
                consumer(None, t, 41)

        serve(w, Event(), feed)
        self.assertEqual([c.args[1] for c in w.call_args_list], [10, 20, 30])
        w.shutdown.assert_called_once()

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_flat_lease_revoked_before_decision(self, _):
        observed = []
        w = Mock()
        w.flat_cadence_until.side_effect = [60000, 0, 100000]

        def feed(n, consumer, stop):
            observed.append(consumer.flat_until_ms)
            consumer(None, 10000, 41)
            observed.append(consumer.flat_until_ms)
            consumer(None, 20000, 41)
            observed.append(consumer.flat_until_ms)
            consumer(None, 30000, 41)
            observed.append(consumer.flat_until_ms)

        serve(w, Event(), feed)
        self.assertEqual(observed, [0, 60000, 0, 100000])
        self.assertEqual(w.call_count, 3)

    @patch(
        __package__ + ".runner609.deadlines", side_effect=[(1, None), (None, None), (None, None)]
    )
    def test_expired_before_clock(self, _):
        w = Mock()
        w.side_effect = ValueError()

        def feed(n, consumer, stop):
            consumer(None, 1, 41)

        with self.assertRaises(ValueError):
            serve(w, Event(), feed)
        w.recover.assert_called_once()
        w.shutdown.assert_called_once()

    def test_broken_feed(self):
        w = Mock()
        with (
            patch(__package__ + ".runner609.deadlines", return_value=(None, None)),
            self.assertRaises(RuntimeError),
        ):
            serve(w, Event(), Mock(side_effect=TimeoutError()))
        w.assert_not_called()
        w.shutdown.assert_called_once()

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_stale_input_vs_interrupted_decision(self, _):
        from .runner609 import FeedLost, ExpiredInput

        def feed(n, consumer, stop):
            consumer(None, 10, 41)

        for failed, error in [(False, FeedLost), (True, ExpiredInput)]:
            w = Mock(failed=failed, side_effect=ExpiredInput(5010))
            with self.assertRaises(error):
                serve(w, Event(), feed, parent=Event())
            w.assert_called_once()
            w.shutdown.assert_called_once_with(**({} if failed else {"reconnecting": True}))

    def test_reconnect_after_reader_failure(self):
        from .runner609 import FeedLost

        stop = Event()
        w = Mock(last=10)
        with (
            patch(__package__ + ".runner609.session") as session,
            patch(__package__ + ".runner609.serve", side_effect=[FeedLost(), None]) as run,
            patch("time.monotonic", side_effect=[10, 25]),
        ):
            session.return_value.__enter__.return_value = w
            run_account(".", stop, authorized=True)
            self.assertEqual(run.call_count, 2)
            self.assertIsNot(run.call_args_list[0].args[1], run.call_args_list[1].args[1])

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_disconnect_with_exposure(self, _):
        from .runner609 import FeedLost

        w = Mock()
        with self.assertRaises(FeedLost):
            serve(w, Event(), Mock(side_effect=TimeoutError), parent=Event())
        w.shutdown.assert_called_once_with(reconnecting=True)

    @patch(__package__ + ".runner609.run_account")
    def test_launcher_scope(self, run):
        from .runner609 import main

        for args in ([], ["--live"], ["--live-200", "extra"], ["--live-200"]):
            with self.assertRaises(PermissionError):
                main(args)
        run.assert_not_called()

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_flat_quota_stops_reader_and_reconnects_without_clock(self, _):
        from .runner609 import FeedLost, FlatReadCooldown

        w = Mock(last=10)
        w.refresh_flat.side_effect = FlatReadCooldown()

        def feed(n, consumer, stop):
            stop.wait(2)

        with self.assertRaises(FeedLost) as error:
            serve(w, Event(), feed, parent=Event())
        self.assertIsInstance(error.exception.__cause__, FlatReadCooldown)
        w.shutdown.assert_called_once_with(reconnecting=True)
        w.assert_not_called()

    @patch(__package__ + ".runner609.deadlines", return_value=(None, None))
    def test_flat_quota_wait_follows_guard_until_clear(self, _):
        from .runner609 import FeedLost, FlatReadCooldown

        stop = Mock()
        stop.is_set.return_value = False
        w = Mock(last=10)
        w.future.venue.guard.cooldown_delay.side_effect = [65, 5, 0]
        w.spot.venue.guard.cooldown_delay.return_value = 0
        error = FeedLost()
        error.__cause__ = FlatReadCooldown()
        with (
            patch(__package__ + ".runner609.session") as session,
            patch(__package__ + ".runner609.serve", side_effect=[error, None]) as run,
            patch("time.monotonic", side_effect=[0, 5, 65, 65, 70]),
        ):
            session.return_value.__enter__.return_value = w
            run_account(".", stop, authorized=True)
            self.assertEqual(run.call_count, 2)
            stop.wait.assert_called_once_with(30)
            self.assertEqual(w.future.venue.guard.cooldown_delay.call_count, 3)
            w.assert_not_called()
