"""Keep tests away from the real trade history folder."""
import os
import tempfile

os.environ.setdefault("KALBOT_HISTORY_DIR", tempfile.mkdtemp(prefix="kalbot-test-history-"))

import config  # noqa: E402

# Tests write activity logs and recorded data too: keep those out of the real logs/ and data/ folders.
config.LOG_DIR = tempfile.mkdtemp(prefix="kalbot-test-logs-")
config.DATA_DIR = tempfile.mkdtemp(prefix="kalbot-test-data-")

import pytest  # noqa: E402

# Older tests were written for momentum at minute 5 with no entry-time floor and no TA filter.
# Every test starts from the built-in defaults, not your settings.json. Pin those so they keep testing what they were written for; newer tests set their own values.
BASELINE = dict(EARLIEST_ENTRY_MIN=0, MOM_START_MIN=3, MOM_END_MIN=11, MOM_MIN_PRICE=0.55, MOM_MAX_PRICE=0.80,
                MOM_CONFIRM_S=20, TA_ENABLE=False, MOM_MIN_EDGE=0.02, MOM_MAX_AGAINST_Z=0.0)


@pytest.fixture(autouse=True)
def _baseline_settings():
    import config
    saved = config.current()
    config.VAULT_FILE = os.path.join(tempfile.mkdtemp(prefix="kalbot-test-vault-"), "vault.json")   # fresh vault per test
    config.apply(config.DEFAULTS)              # tests don't depend on your settings.json
    config.apply(BASELINE)
    yield
    config.apply(saved)
