"""Local source entry point; runtime data stays beside this file."""
from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))


def main(argv=None):
    from wow_auction.desktop import main as run
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
