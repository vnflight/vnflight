"""back() never answers "yes" to an old-style yesno_prompt (quit, overwrite, delete)."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_back_refuses_at_a_yesno_prompt_like_a_confirm_screen():
    result = subprocess.run([sys.executable, "-B", str(ROOT / "tests" / "yesno_back_probe.py"), str(ROOT)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    blocks = result.stdout.split("prompt screen tag:")[1:]
    assert len(blocks) == 2
    for block in blocks:
        assert "confirmation_screen = True" in block
        assert "confirmation_pending" in block and "QUEUED" not in block
        # Only the prompt was in the way: nothing else claims to stay open.
        assert "Nothing was closed." in block and "underlying game menu" not in block
