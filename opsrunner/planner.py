"""规划器：把与机型无关的意图变成可执行的具体步骤。

两种策略：
- StrictPlanner  只生成经过能力验证的具体步骤；能力不足就拒绝（Refusal，终态）。
- AutoMapPlanner 对照组：把旧机动作表按字符串规则机械映射，不理解意图、不验证效果。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable, List, Mapping, Optional

from .appspec import APP, MARKER_FILE
from .capabilities import CapabilitySnapshot
from .machine import CommandFailedError, FakeMachine


class Refusal(Exception):
    """能力不足：规划器拒绝生成计划。拒绝是终态，重试同样的输入无意义。"""

    def __init__(self, intent: "Intent", missing: List[str], snapshot: CapabilitySnapshot):
        self.intent, self.missing, self.snapshot = intent, list(missing), snapshot
        known = ", ".join(f"{k}={v}" for k, v in sorted(snapshot.facts.items()))
        super().__init__(
            f"拒绝规划 [{intent.action} app={intent.app}]：缺少能力 {', '.join(self.missing)}。"
            f"已探测到的事实：{known}")


# ---------------------------------------------------------------------- 意图
@dataclass(frozen=True)
class Intent:
    action: str
    app: str = APP
    payload: Mapping = field(default_factory=dict)


def deploy_config(content: str, version: str) -> Intent:
    return Intent("deploy-config", payload={"content": content, "version": version})


def restart_app(expected_content: Optional[str] = None) -> Intent:
    payload = {}
    if expected_content is not None:
        payload["expected_content"] = expected_content
    return Intent("restart-app", payload=payload)


# ---------------------------------------------------------------------- 步骤
@dataclass
class Step:
    """一个具体步骤：可序列化的 spec + 幂等的 apply + 基于效果的 verify。"""

    id: str
    description: str
    spec: Mapping
    apply: Callable[[FakeMachine], None]
    verify: Callable[[FakeMachine], bool]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _install_config_step(config_path: str, content: str, version: str) -> Step:
    """一个包含多次变更的步骤（写配置 + 登记版本）——可以只执行一半。"""
    spec = {"op": "install-config", "path": config_path,
            "content_sha256": _sha(content), "marker": f"{version} -> {MARKER_FILE}"}
    sid = f"install-config:{config_path}:{_sha(content)[:8]}"

    def apply(m: FakeMachine) -> None:
        m.write_file(config_path, content)      # 覆盖写：天然幂等
        m.ensure_line(MARKER_FILE, version)     # 查重后登记：幂等

    def verify(m: FakeMachine) -> bool:
        try:
            if m.read_file(config_path) != content:
                return False
            return version in m.read_file(MARKER_FILE).splitlines()
        except FileNotFoundError:
            return False

    return Step(sid, f"写入 {config_path} 并登记版本 {version}", spec, apply, verify)


def _restart_step(manager: str, unit: str, service_name: str,
                  expected_content: Optional[str]) -> Step:
    cmd = f"service {unit} restart" if manager == "sysv" else f"systemctl restart {unit}"
    spec = {"op": "run", "cmd": cmd}
    sid = f"restart:{unit}"

    def apply(m: FakeMachine) -> None:
        res = m.run(cmd)
        if res.rc != 0:
            raise CommandFailedError(cmd, res)

    def verify(m: FakeMachine) -> bool:
        # 验证效果，而不是退出码：服务在跑，且加载的就是目标配置
        st = m.service_state(service_name)
        if not st or not st["running"]:
            return False
        if expected_content is not None and st["loaded_config"] != expected_content:
            return False
        return True

    return Step(sid, f"重启 {unit}（{manager}）", spec, apply, verify)


# ---------------------------------------------------------------------- 计划
@dataclass
class Plan:
    steps: List[Step]
    fingerprint: str     # 生成计划时的能力指纹，执行时逐步复核
    planner: str

    @property
    def plan_id(self) -> str:
        payload = json.dumps({
            "fingerprint": self.fingerprint,
            "planner": self.planner,
            "steps": [{"id": s.id, "spec": s.spec} for s in self.steps],
        }, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def to_script(self) -> str:
        """可审查的离线产物：具体步骤清单。"""
        lines = [f"# 计划 {self.plan_id[:12]}  规划器={self.planner}",
                 f"# 能力指纹 {self.fingerprint[:12]}"]
        for i, s in enumerate(self.steps, 1):
            lines.append(f"# 步骤 {i}: {s.description}")
            lines.append(json.dumps(dict(s.spec), ensure_ascii=False, sort_keys=True))
        return "\n".join(lines)


# ---------------------------------------------------------------------- 严格规划
class StrictPlanner:
    """只为已探测、已知配方的能力组合生成计划；否则拒绝。"""

    name = "strict"

    def plan(self, intents: List[Intent], snapshot: CapabilitySnapshot) -> Plan:
        steps: List[Step] = []
        for intent in intents:
            steps.extend(self._expand(intent, snapshot))
        return Plan(steps=steps, fingerprint=snapshot.fingerprint, planner=self.name)

    def _expand(self, intent: Intent, snap: CapabilitySnapshot) -> List[Step]:
        base = f"app.{intent.app}"
        if snap.fact(f"{base}.present") != "yes":
            raise Refusal(intent, [f"{base}.present"], snap)
        manager = snap.fact(f"{base}.manager")
        if manager not in ("sysv", "systemd"):
            raise Refusal(intent, [f"{base}.manager(={manager}) 的已知配方"], snap)
        service = snap.fact(f"{base}.service")
        unit = snap.fact(f"{base}.unit")
        config_path = snap.fact(f"{base}.config")
        if intent.action == "deploy-config":
            return [_install_config_step(config_path,
                                         intent.payload["content"],
                                         intent.payload["version"])]
        if intent.action == "restart-app":
            return [_restart_step(manager, unit, service,
                                  intent.payload.get("expected_content"))]
        raise Refusal(intent, [f"未知意图 {intent.action}"], snap)


# ---------------------------------------------------------------------- 自动映射（对照组）
class AutoMapPlanner:
    """把旧机动作表按字符串规则映射到新机器：路径原样保留、命令机械翻译、
    只看出退出码不看效果。它从不拒绝 —— 这正是它危险的地方。"""

    name = "automap"

    def __init__(self, legacy_actions: List[Mapping]):
        self.legacy_actions = legacy_actions

    def plan(self, intents: List[Intent], snapshot: CapabilitySnapshot) -> Plan:
        # 注意：intents 被忽略 —— 它不理解意图，只会翻译旧动作
        steps = []
        for action in self.legacy_actions:
            spec = dict(action)
            if spec["op"] == "run" and snapshot.fact("init.system") == "systemd":
                m = re.fullmatch(r"service (\S+) (\S+)", spec["cmd"])
                if m:  # service myapp restart -> systemctl restart myapp
                    spec["cmd"] = f"systemctl {m.group(2)} {m.group(1)}"
            steps.append(self._naive_step(spec))
        return Plan(steps=steps, fingerprint=snapshot.fingerprint, planner=self.name)

    def _naive_step(self, spec: Mapping) -> Step:
        sid = "naive:" + _sha(json.dumps(spec, sort_keys=True, ensure_ascii=False))[:12]
        state = {}

        def apply(m: FakeMachine) -> None:
            if spec["op"] == "write-file":
                m.write_file(spec["path"], spec["content"])
            elif spec["op"] == "append-line":
                m.append_line(spec["path"], spec["line"])   # 非幂等：重试会重复
            elif spec["op"] == "run":
                res = m.run(spec["cmd"])
                if res.rc != 0:
                    raise CommandFailedError(spec["cmd"], res)
            state["applied"] = True

        def verify(m: FakeMachine) -> bool:
            # 旧式验证：只知道自己跑没跑过（退出码），从不检查机器上的实际效果
            return state.get("applied", False)

        return Step(sid, f"映射动作 {dict(spec)}", spec, apply, verify)
