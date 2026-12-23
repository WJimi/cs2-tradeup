"""支持 `python3 -m cs2_tradeup` 直接启动本地四步展示或子命令。"""

import sys

from cs2_tradeup.tui.cli import main

if __name__ == "__main__":
    sys.exit(main())
