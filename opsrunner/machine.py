"""离线模拟的两代机器。

gen1（旧代）: sysvinit。应用 myapp 由 /etc/init.d/myapp 管理，
              配置在 /etc/myapp/config.ini。
gen2（新代）: systemd。真正的应用是 myappd.service，
              配置在 /etc/myappd/myapp.toml。
              但同名陷阱还在：/etc/myapp/config.ini 与 /etc/init.d/myapp
              被遗留的 myapp-legacy-shim 使用 —— 旧脚本“能跑通”（rc=0），
              却操作了错误的服务。

机器支持两种故障注入：
- arm_crash(after_ops)   第 N 次变更操作前宕机（模拟一步只执行了一半）
- arm_reimage(gen, N)    第 N 次变更操作之后整台机器被换版（探测后换版）
"""
from __future__ import annotations

import itertools
from typing import NamedTuple, Optional

from .appspec import APP

GEN1 = "gen1"
GEN2 = "gen2"


class SimulatedCrash(Exception):
    """机器在操作中途宕机/断连（故障注入）。"""


class CommandFailedError(Exception):
    """命令退出码非零。"""

    def __init__(self, cmd: str, result: "CommandResult"):
        self.cmd, self.result = cmd, result
        super().__init__(f"命令失败 rc={result.rc}: {cmd}  {result.stderr.strip()}")


class CommandResult(NamedTuple):
    rc: int
    stdout: str = ""
    stderr: str = ""


class AppResolution(NamedTuple):
    """探测结果：逻辑应用在这台机器上的真实落点。"""

    name: str          # 实际服务名（gen1: myapp, gen2: myappd）
    config_path: str   # 该服务真正消费的配置路径
    manager: str       # "sysv" | "systemd"
    unit: str          # sysv: 服务名; systemd: xxx.service


class FakeMachine:
    """一台可换版、可注入故障的假机器。所有变更操作都会计数，供故障注入。"""

    def __init__(self, generation: str = GEN1, hostname: str = "web-07", with_app: bool = True):
        self.hostname = hostname
        self.command_log = []                # [(image_id, cmd)]，审计用
        self._image_counter = itertools.count(1)
        self._ops = 0                        # 变更操作计数（只读操作不计）
        self._crash_at: Optional[int] = None
        self._reimage_at: Optional[tuple] = None
        self._with_app = with_app
        self.reimage(generation)

    # ---------------------------------------------------------------- 机器事实
    def reimage(self, generation: str) -> None:
        """换版：整台机器被重装，文件系统与服务全部重置，主机名不变。"""
        self.generation = generation
        self.image_id = next(self._image_counter)
        self.fs = {}
        self.services = {}
        self.units = {}                      # systemd unit -> 服务名
        self.init_scripts = {}               # /etc/init.d 脚本名 -> 实际作用的服务
        if generation == GEN1:
            self.init_system = "sysv"
            self.os_release = "OpsLinux 5.4 (gen1)"
            if self._with_app:
                self.fs["/etc/myapp/config.ini"] = "# gen1 factory defaults\n"
                self.fs["/etc/init.d/myapp"] = "#!/bin/sh\n# sysv script: myapp\n"
                self.init_scripts["myapp"] = "myapp"
                self.services["myapp"] = self._svc("/etc/myapp/config.ini", provides=[APP])
        elif generation == GEN2:
            self.init_system = "systemd"
            self.os_release = "OpsLinux 9.2 (gen2)"
            if self._with_app:
                # 真正的应用
                self.fs["/etc/myappd/myapp.toml"] = "# gen2 factory defaults\n"
                self.units["myappd.service"] = "myappd"
                self.services["myappd"] = self._svc("/etc/myappd/myapp.toml", provides=[APP])
                # 同名陷阱：旧路径、旧 init 脚本都还在，但属于遗留 shim
                self.fs["/etc/myapp/config.ini"] = "# legacy shim config (do not edit)\n"
                self.fs["/etc/init.d/myapp"] = "#!/bin/sh\n# compat shim -> myapp-legacy-shim\n"
                self.init_scripts["myapp"] = "myapp-legacy-shim"
                self.units["myapp-legacy-shim.service"] = "myapp-legacy-shim"
                self.services["myapp-legacy-shim"] = self._svc("/etc/myapp/config.ini", provides=[])
        else:
            raise ValueError(f"unknown generation: {generation}")

    @staticmethod
    def _svc(config: str, provides: list) -> dict:
        return {"running": False, "config": config,
                "provides": list(provides), "loaded_config": None}

    # ---------------------------------------------------------------- 故障注入
    def arm_crash(self, after_ops: int) -> None:
        """在第 after_ops 次变更操作之后、下一次变更操作之前宕机。"""
        self._crash_at = self._ops + after_ops

    def arm_reimage(self, generation: str, after_ops: int) -> None:
        """第 after_ops 次变更操作完成后，机器被换版（下一次交互时被发现）。"""
        self._reimage_at = (self._ops + after_ops, generation)

    def checkpoint(self) -> None:
        """任何交互（包括只读探测）都可能发现机器已被替换。"""
        if self._reimage_at is not None and self._ops >= self._reimage_at[0]:
            _, generation = self._reimage_at
            self._reimage_at = None
            self.reimage(generation)

    def _before_mutation(self) -> None:
        self.checkpoint()
        if self._crash_at is not None and self._ops >= self._crash_at:
            self._crash_at = None
            raise SimulatedCrash(f"机器在第 {self._ops} 次变更操作后宕机")
        self._ops += 1

    # ---------------------------------------------------------------- 探测接口（只读）
    def resolve_application(self, app: str = APP) -> Optional[AppResolution]:
        """逻辑应用 -> 真实服务。关键：不是问“路径在不在”，而是问“谁消费这个路径”。"""
        self.checkpoint()
        for name, svc in self.services.items():
            if app in svc["provides"]:
                unit = name if self.init_system == "sysv" else f"{name}.service"
                return AppResolution(name, svc["config"], self.init_system, unit)
        return None

    def service_state(self, name: str) -> Optional[dict]:
        self.checkpoint()
        svc = self.services.get(name)
        return dict(svc) if svc is not None else None

    def read_file(self, path: str) -> str:
        self.checkpoint()
        if path not in self.fs:
            raise FileNotFoundError(path)
        return self.fs[path]

    def file_exists(self, path: str) -> bool:
        self.checkpoint()
        return path in self.fs

    # ---------------------------------------------------------------- 变更接口
    def write_file(self, path: str, content: str) -> None:
        self._before_mutation()
        self.fs[path] = content

    def ensure_line(self, path: str, line: str) -> bool:
        """幂等登记：行已存在则不动。返回是否有变更。"""
        self._before_mutation()
        current = self.fs.get(path, "")
        if line in current.splitlines():
            return False
        sep = "" if (not current or current.endswith("\n")) else "\n"
        self.fs[path] = current + sep + line + "\n"
        return True

    def append_line(self, path: str, line: str) -> None:
        """旧脚本的非幂等写法（对照用）：无条件追加。"""
        self._before_mutation()
        self.fs[path] = self.fs.get(path, "") + line + "\n"

    def run(self, cmd: str) -> CommandResult:
        self._before_mutation()
        self.command_log.append((self.image_id, cmd))
        parts = cmd.split()
        if parts[0] == "service" and len(parts) == 3:
            return self._sysv_service(parts[1], parts[2])
        if parts[0] == "systemctl" and len(parts) == 3:
            if self.init_system != "systemd":
                return CommandResult(127, stderr="systemctl: command not found")
            return self._systemctl(parts[1], parts[2])
        return CommandResult(127, stderr=f"{parts[0]}: command not found")

    def _sysv_service(self, name: str, action: str) -> CommandResult:
        # gen2 上 /etc/init.d/myapp 兼容脚本仍在，但指向 myapp-legacy-shim ——
        # 旧命令“执行成功”，操作的却是错误的服务。
        target = self.init_scripts.get(name)
        if target is None:
            return CommandResult(1, stderr=f"service: {name}: unrecognized service")
        self._apply_action(target, action)
        prefix = "" if self.init_system == "sysv" else "(compat) "
        return CommandResult(0, stdout=f"{prefix}{action} {target} via /etc/init.d/{name}")

    def _systemctl(self, action: str, unit: str) -> CommandResult:
        target = self.units.get(unit)
        if target is None:
            return CommandResult(5, stderr=f"Failed to {action} {unit}: Unit {unit} not found.")
        self._apply_action(target, action)
        return CommandResult(0)

    def _apply_action(self, target: str, action: str) -> None:
        svc = self.services[target]
        if action in ("start", "restart"):
            svc["running"] = True
            svc["loaded_config"] = self.fs.get(svc["config"])
        elif action == "stop":
            svc["running"] = False

    # ---------------------------------------------------------------- 审计
    def commands_on_image(self, image_id: Optional[int] = None) -> list:
        """某个镜像代次上执行过的命令（默认当前代）。"""
        image_id = self.image_id if image_id is None else image_id
        return [cmd for img, cmd in self.command_log if img == image_id]
