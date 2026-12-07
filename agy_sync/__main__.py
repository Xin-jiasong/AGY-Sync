"""Allow `python -m agy_sync` execution."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
