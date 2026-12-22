import sqlite3
from unittest import TestCase
from unittest.mock import Mock, patch
from .watch609 import Audit, seed
from .stream609 import KEY
from .observer import run


class TestWorker(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.stream = Mock(last=1000)
        self.stream.decide.side_effect = [{KEY: {"SHORT": {"target_quantity": 1}}}, {}]
        self.stream.instruction.return_value = {"side": "sell"}

    @patch(__package__ + ".watch609.millis", side_effect=[1020, 1030, 6010, 6020])
    def test_continues_after_intent(self, clock):
        a = Audit(self.db, seed())
        a(self.stream, 1000, 40)
        a(self.stream, 6000, 41)
        self.assertEqual(self.db.execute("select count(*) from clocks").fetchone()[0], 2)
        with self.assertRaises(ValueError):
            Audit(self.db, seed())(self.stream, 6000, 41)
        self.assertEqual(self.stream.decide.call_count, 2)

    def test_unbounded_requires_consumer(self):
        with self.assertRaises(ValueError):
            run(None)

    def test_stale(self):
        with self.assertRaises(ValueError):
            Audit(self.db, seed())(self.stream, 1000, 40)
        self.stream.decide.assert_not_called()
