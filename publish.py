#!/usr/bin/env python3
"""Actions / CLI 入口:委托给 lending.publish。"""
from __future__ import annotations

import sys

from lending.publish import main

if __name__ == "__main__":
    sys.exit(main())
