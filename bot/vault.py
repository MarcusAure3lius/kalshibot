"""Profit vault: half of every winning window's profit is locked away and never traded again.

  * Every settled window with a profit locks VAULT_SHARE of that profit (50%).
  * The bot sizes every trade off what's left. Locked money never counts as tradable.
  * Paper: the locked money is set aside inside the paper account.
  * Demo and Live: the locked money is also moved out of Kalshi's crypto balance into your
    main Kalshi balance. API orders can't spend the main balance, so the bot physically
    can't trade it. If a move fails, the amount stays "waiting to move" and is still treated
    as locked until a later move succeeds.
  * The record lives in vault.json in your history folder, so it survives restarts and updates.
    There's no button to unlock it. RESET PAPER clears only the paper vault.
"""
import json
import math
import os

import config


class Vault:
    def __init__(self, mode):
        self.mode = mode
        self.locked = 0.0           # all-time locked in this mode
        self.pending = 0.0          # live/demo: locked but not yet moved to the main balance
        self.session = 0.0          # locked since this run started
        self._load()

    # ---------- storage ----------
    def _all(self):
        try:
            with open(config.VAULT_FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _load(self):
        d = self._all().get(self.mode, {})
        self.locked = float(d.get("locked", 0.0))
        self.pending = float(d.get("pending", 0.0))

    def _save(self):
        data = self._all()
        data[self.mode] = {"locked": round(self.locked, 4), "pending": round(self.pending, 4)}
        try:
            os.makedirs(os.path.dirname(config.VAULT_FILE), exist_ok=True)
            tmp = config.VAULT_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, config.VAULT_FILE)
        except OSError:
            pass

    # ---------- use ----------
    def lock(self, pnl):
        """Lock VAULT_SHARE of a window's profit. Returns the dollars locked (whole cents, rounded down)."""
        if pnl is None or pnl <= 0 or config.VAULT_SHARE <= 0:
            return 0.0
        amt = math.floor(pnl * config.VAULT_SHARE * 100 + 1e-9) / 100
        if amt <= 0:
            return 0.0
        self.locked += amt
        self.session += amt
        if self.mode != "paper":
            self.pending += amt
        self._save()
        return amt

    def moved(self, amt):
        """Live/demo: `amt` reached the main balance."""
        self.pending = max(0.0, self.pending - amt)
        self._save()

    def reset(self):
        self.locked = self.pending = self.session = 0.0
        self._save()
