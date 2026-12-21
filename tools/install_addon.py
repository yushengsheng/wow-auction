"""Command-line access to the same installer used by the desktop dialog."""
from wow_auction.addon_installer import main


if __name__ == "__main__":
    raise SystemExit(main())
