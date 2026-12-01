"""Print whether the update branch and all its aliases are available."""

import sys
from pathlib import Path

# Isolated Python omits the script directory; import only from the pinned action.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from trusted_publication import available


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: available.py BRANCH [ALIAS ...]")
    print("true" if available(sys.argv[1], aliases=sys.argv[2:]) else "false")
