"""Serialize this process's own requests before admission by the existing shared guard."""

from contextlib import contextmanager
from threading import Condition


class Queue:
    def __init__(self):
        self.cv = Condition()
        self.busy = False
        self.urgent = 0

    @contextmanager
    def slot(self, urgent=False):
        with self.cv:
            if urgent:
                self.urgent += 1
            try:
                self.cv.wait_for(lambda: not self.busy and (urgent or not self.urgent))
                self.busy = True
            finally:
                if urgent:
                    self.urgent -= 1
        try:
            yield
        finally:
            with self.cv:
                self.busy = False
                self.cv.notify_all()


public = Queue()
