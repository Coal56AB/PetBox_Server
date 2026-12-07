"""Доступ к общим модулям серверных служб PetBox."""

from pathlib import Path
import sys


server = str(Path(__file__).resolve().parents[1])
if server not in sys.path:
    sys.path.append(server)
