"""Source resources and portable data have separate, stable locations."""
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RESOURCE_ROOT = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else PROJECT_ROOT


def data_root():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data"
    return PROJECT_ROOT


ROOT = data_root()
