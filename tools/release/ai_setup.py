"""Keep the previous checkout-based command usable with the older portable bundle."""
from pathlib import Path
import runpy


if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "src/fireclaw_core/infra/ai_setup.py"),
        run_name="__main__",
    )
