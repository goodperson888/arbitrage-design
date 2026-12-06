"""Cross-platform launcher from an unpacked project, without pip installation."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from arb_research.live.book_audit import main

if __name__ == "__main__":
    main()
