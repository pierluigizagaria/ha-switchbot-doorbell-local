"""Make the protocol package importable without Home Assistant."""

import pathlib
import sys

sys.path.insert(
    0, str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "switchbot_doorbell_local")
)
