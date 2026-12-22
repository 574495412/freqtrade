from unittest import TestCase
from unittest.mock import Mock
from decimal import Decimal as D
from .binding import protected_floor
from .continuity import repair, HOST, millis


class ContinuityTest(TestCase):
    def setUp(self):
        self.c = Mock(host=HOST)
        self.r = self.c.session.get.return_value
        self.r.status_code = 200
        self.row = dict(id=1, time=12, price="43", qty=".1", isBuyerMaker=False)

    def test_repair(self):
        self.r.json.return_value = [self.row]
        self.assertEqual(repair(self.c, 1, 2, millis() + 5000)[0][0], [self.row])
        self.c.guard.release.assert_called_once()

    def test_reject_gap(self):
        for row in (dict(self.row, id=3), dict(self.row, price="NaN")):
            self.r.json.return_value = [row]
            with self.assertRaises(ValueError):
                repair(self.c, 1, 2, millis() + 5000)
        self.assertEqual(self.c.guard.release.call_count, 2)

    def test_no_late_requests(self):
        with self.assertRaises(ValueError):
            repair(self.c, 1, 2, millis())
        self.c.session.get.assert_not_called()

    def test_leo_floor(self):
        self.assertEqual(protected_floor(200, 40), D(101))
        self.assertEqual(protected_floor(80, 60), D(60))
        with self.assertRaises(ValueError):
            protected_floor(200, 0)

    def test_fresh_balance(self):
        from .binding import fresh

        self.assertTrue(fresh(0, 2, 2.99))
        self.assertFalse(fresh(0, 2, 3))
        self.assertFalse(fresh(0, 4.9, 5))
        self.assertFalse(fresh(1, 0, 1))
