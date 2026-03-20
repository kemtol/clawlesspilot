#!/usr/bin/env python3
"""
Copilot Agent — Entry Point
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Usage:
    python -m agent.main
    python agent/main.py
"""

import sys
from pathlib import Path

# Ensure copilot/ is on sys.path so relative imports work
_copilot_dir = Path(__file__).resolve().parent.parent
if str(_copilot_dir) not in sys.path:
    sys.path.insert(0, str(_copilot_dir))

from agent.master.channel.telegram import run

if __name__ == "__main__":
    run()
