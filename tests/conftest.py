import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Tests must never read or write the real data/ folder: default to a temp folder for synthetic data.
os.environ.setdefault("STRAT_DATA_DIR", str(Path(tempfile.gettempdir()) / "strat_synth"))
# ... and never the real state_v2/ folder.
os.environ["V2_STATE_DIR"] = tempfile.mkdtemp(prefix="v2_test_state_")
