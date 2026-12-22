#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
py=${PYTHON:-/opt/freqtrade/.venv-paper/bin/python}
"$py" -B -m unittest deploy.dual_market_transition.test_both deploy.dual_market_transition.test_venue
"$py" -B -m unittest discover -s deploy/dual_market_transition/damorne -t .
