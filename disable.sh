#!/bin/bash
# Pause solar charging. The running service sees this within 10 seconds.
cd "$(dirname "$0")"
.venv/bin/python charger.py --disable
echo "After the dashboard says paused, set the amps in the Tesla app and plug into the other outlet."
