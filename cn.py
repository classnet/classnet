#!/usr/bin/env python3
"""classnet v0.1 命令行包装。

    python cn.py run examples/01_hello.cn
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cnet.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
