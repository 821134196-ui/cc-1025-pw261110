"""被替换的旧运维脚本：按主机名选择动作（问题之源）。

换版不换主机名，分支就永远选错；而且 set -e 风格只盯退出码，
gen2 上的兼容 shim 会让错误操作“成功”。
"""
from __future__ import annotations

import re
from typing import List, Mapping

from .appspec import APP, DESIRED_CONFIG, MARKER_FILE, VERSION
from .machine import CommandFailedError

# 旧机器上的具体动作表 —— AutoMapPlanner 的输入也是它
LEGACY_ACTIONS: List[Mapping] = [
    {"op": "write-file", "path": "/etc/myapp/config.ini", "content": DESIRED_CONFIG},
    {"op": "append-line", "path": MARKER_FILE, "line": VERSION},
    {"op": "run", "cmd": f"service {APP} restart"},
]


def select_actions_by_hostname(hostname: str) -> List[Mapping]:
    """旧逻辑：主机名决定一切。"""
    if re.fullmatch(r"web-\d+", hostname):
        return list(LEGACY_ACTIONS)  # “老 web 机”分支
    raise ValueError(f"未知主机名 {hostname}，没有可用分支")


def run_legacy_script(machine) -> None:
    """set -e 风格：逐条执行，退出码非零就停。不验证效果。"""
    for action in select_actions_by_hostname(machine.hostname):
        if action["op"] == "write-file":
            machine.write_file(action["path"], action["content"])
        elif action["op"] == "append-line":
            machine.append_line(action["path"], action["line"])
        elif action["op"] == "run":
            res = machine.run(action["cmd"])
            if res.rc != 0:
                raise CommandFailedError(action["cmd"], res)
