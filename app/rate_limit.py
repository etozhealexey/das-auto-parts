"""Ограничение числа запросов с одного адреса в окне времени."""

import math
from collections import OrderedDict, deque
from threading import Lock
from time import monotonic

from fastapi import HTTPException, Request


class RateLimit:
    def __init__(self, limit: int, seconds: int):
        self.limit = limit
        self.seconds = seconds
        self._clients: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def check(self, request: Request) -> None:
        address = request.client.host if request.client else ""
        with self._lock:
            now = monotonic()
            cutoff = now - self.seconds
            while self._clients and next(iter(self._clients.values()))[-1] <= cutoff:
                self._clients.popitem(last=False)
            attempts = self._clients.get(address)
            if attempts is None:
                if len(self._clients) >= 4096:
                    self._reject(self.seconds)
                attempts = self._clients[address] = deque()
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if len(attempts) >= self.limit:
                self._reject(math.ceil(attempts[0] - cutoff))
            attempts.append(now)
            self._clients.move_to_end(address)

    @staticmethod
    def _reject(seconds):
        raise HTTPException(
            429, "Слишком много запросов. Повторите позже.", headers={"Retry-After": str(seconds)}
        )
