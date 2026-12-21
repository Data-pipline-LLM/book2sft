"""Admission control for queued model calls."""

from collections import deque


class AdaptiveWindow:
    def __init__(self, maximum: int, initial: int | None = None):
        initial = min(4, maximum) if initial is None else initial
        if not 1 <= initial <= maximum:
            raise ValueError("invalid concurrency window")
        self.maximum = maximum
        self.size = initial
        self.successes = 0
        self.ssthresh = maximum

    def success(self):
        self.successes += 1
        if self.size < self.ssthresh:
            self.size = min(self.maximum, self.size + 1)
            self.successes = 0
        elif self.successes >= self.size:
            self.size = min(self.maximum, self.size + 1)
            self.successes = 0

    def overload(self):
        self.ssthresh = max(1, self.size // 2)
        self.size = self.ssthresh
        self.successes = 0


class MultiLevelQueue:
    """Fresh work gets four slots; failed levels share the fifth."""

    def __init__(self):
        self.levels = [deque() for _ in range(5)]
        self.turn = 0
        self.retry_turn = 1

    def put(self, item, failures: int = 0):
        if not 0 <= failures < 5:
            raise ValueError("invalid retry level")
        self.levels[failures].append(item)

    def get(self):
        self.turn = (self.turn + 1) % 5
        if self.turn and self.levels[0]:
            return self.levels[0].popleft()
        for offset in range(4):
            level = 1 + (self.retry_turn + offset - 1) % 4
            if self.levels[level]:
                self.retry_turn = level % 4 + 1
                return self.levels[level].popleft()
        if self.levels[0]:
            return self.levels[0].popleft()
        return None

    def __bool__(self):
        return any(self.levels)
