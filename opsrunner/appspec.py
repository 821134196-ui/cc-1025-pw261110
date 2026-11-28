"""部署目标：与机型无关的应用规格（旧脚本与新运行器共用）。"""

APP = "myapp"                      # 逻辑应用名：两代机器上都是“myapp 这个应用”
VERSION = "1.4.2"
MARKER_FILE = "/var/lib/myapp/installed-versions"
DESIRED_CONFIG = "[server]\nport = 8080\nworkers = 4\n"
