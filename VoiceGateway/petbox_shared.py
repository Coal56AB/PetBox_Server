"""Общие модули HTTP и аудио из основного репозитория PetBox."""

from pathlib import Path
import sys


shared_tools = Path(__file__).resolve().parents[2] / "ESP32" / "tools"
if str(shared_tools) not in sys.path:
    sys.path.append(str(shared_tools))
