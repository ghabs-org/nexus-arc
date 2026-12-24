import json
import os
import stat

import pytest

from nexus.core.telegram import telegram_router_feedback_service as feedback


@pytest.mark.parametrize("save", [feedback._save_pending_store, feedback._save_token_map_store])
def test_private_create_replace_and_failed_write(tmp_path, save):
    dest = tmp_path / "state.json"
    old_mask = os.umask(0)
    try:
        for n in range(2):
            save({"n": n}, store_path=str(dest))
            assert stat.S_IMODE(dest.stat().st_mode) == 0o600
            if n == 0:
                dest.chmod(0o644)  # Simulate a legacy file before replacement.
        with pytest.raises(TypeError):
            save({"bad": object()}, store_path=str(dest))
    finally:
        os.umask(old_mask)
    assert json.loads(dest.read_text()) == {"n": 1}
    assert list(tmp_path.iterdir()) == [dest]
