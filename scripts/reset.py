"""Delete the server's data directory (PLAYBACK_DATA_DIR, default ./data)."""
import os
import shutil

here = os.path.dirname(os.path.abspath(__file__))
data = os.environ.get("PLAYBACK_DATA_DIR") or os.path.join(here, "..", "data")
shutil.rmtree(data, ignore_errors=True)
print(f"removed {os.path.abspath(data)}")
