"""Keep tests away from the real trade history folder."""
import os
import tempfile

os.environ.setdefault("KALBOT_HISTORY_DIR", tempfile.mkdtemp(prefix="kalbot-test-history-"))
