#!/usr/bin/env python3
"""Actions / CLI 入口:委托给 lending.bot。"""
from __future__ import annotations

import sys

from lending.bot import main

if __name__ == "__main__":
    sys.exit(main())
