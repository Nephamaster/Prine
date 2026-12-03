from __future__ import annotations

import asyncio
import sys


def main() -> int:
    from cli import main_async

    return asyncio.run(main_async(sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
