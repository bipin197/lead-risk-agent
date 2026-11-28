"""Lead-time risk agent: a hand-rolled agent loop over a domain-agnostic supply/demand core."""
import sys

# Checked here, before any module that uses 3.10 syntax is imported, so an old Python gets a clear
# message instead of a confusing TypeError. (Kept to syntax that even old versions can parse.)
if sys.version_info < (3, 10):
    raise SystemExit("lrisk needs Python 3.10 or newer; this is Python %d.%d at %s. "
                     "Use ./run.sh, which finds a suitable Python, or install one (e.g. 'brew install python')."
                     % (sys.version_info[0], sys.version_info[1], sys.executable))
