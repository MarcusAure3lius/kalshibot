"""One-time activation gate. The real access phrase is never in the repo: the one test that needs it
reads it from the KALBOT_TEST_PHRASE env var and is skipped otherwise. The rest check the mechanics."""
import hashlib
import importlib
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                                    # noqa: E402
import pytest                                                    # noqa: E402


def _fresh():
    config.HISTORY_DIR = tempfile.mkdtemp()
    from bot import activation
    importlib.reload(activation)
    return activation


def test_starts_locked_and_a_wrong_phrase_fails():
    a = _fresh()
    assert not a.is_unlocked()
    assert a.verify("not-the-phrase") is False
    assert a.activate("not-the-phrase") is False
    assert not a.is_unlocked()


def test_token_is_opaque_and_machine_bound():
    a = _fresh()
    # unlock by writing the token activate() would write, so the test needs no plaintext phrase
    os.makedirs(config.HISTORY_DIR, exist_ok=True)
    open(a._token_path(), "w").write(a._expected())
    assert a.is_unlocked()
    tok = open(a._token_path()).read().strip()
    assert len(tok) == 64 and a._K not in tok                    # a hash, not the phrase or the verifier
    foreign = hashlib.sha256((a._K + "another-computer").encode()).hexdigest()
    open(a._token_path(), "w").write(foreign)                    # as if copied from another machine
    assert not a.is_unlocked()


@pytest.mark.skipif(not os.environ.get("KALBOT_TEST_PHRASE"), reason="phrase not provided")
def test_correct_phrase_unlocks():
    a = _fresh()
    phrase = os.environ["KALBOT_TEST_PHRASE"]
    assert a.verify(phrase) is True
    assert a.activate(phrase) is True and a.is_unlocked()
