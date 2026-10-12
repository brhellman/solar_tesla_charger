#!/bin/bash
# Resume solar charging. Only do this when the car is back on the shed's 120 V outlet.
cd "$(dirname "$0")"
.venv/bin/python charger.py --enable
