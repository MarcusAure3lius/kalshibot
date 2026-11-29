"""Saves what the engine sees to data/YYYY-MM-DD.jsonl so backtest.py can replay it."""
import dataclasses
import json
import os
import time

import config


class Recorder:
    def __init__(self):
        self._f = None
        self._day = None

    def _file(self):
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._day:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            if self._f:
                self._f.close()
            self._f = open(os.path.join(config.DATA_DIR, f"{day}.jsonl"), "a", buffering=1)
            self._day = day
        return self._f

    def write(self, kind, **data):
        if config.RECORD:
            self._file().write(json.dumps({"k": kind, "t": round(time.time(), 3), **data}) + "\n")

    def market(self, mkt):
        d = dataclasses.asdict(mkt)
        self.write("market", m=d)

    def tick(self, raw, books):
        self.write("tick", raw=raw, up=books["up"].top(), down=books["down"].top())

    def trade(self, t):
        self.write("trade", tr=t)

    def resolve(self, ticker, winner, official):
        self.write("resolve", ticker=ticker, winner=winner, official=official)
