#!/usr/bin/env python3
"""Legacy build entry point, retained for one release."""

import sys
from pathlib import Path

if __name__ == "__main__":
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[3] / "src"))
    try:
        from template_builder.legacy import main
    except ImportError as exc:
        sys.exit(f"{exc}. Run pip install -e . (requires PyYAML)")
    sys.exit(main(script, sys.argv[1:]))
