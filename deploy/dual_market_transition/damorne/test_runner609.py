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
