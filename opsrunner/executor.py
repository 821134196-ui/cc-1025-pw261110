"""执行器与弹性运行器。

- Executor        执行计划；每步前复核能力指纹（换版即中止），步骤幂等，日志落盘。
- ResilientRunner 探测 → 规划 → 执行的闭环：崩溃按原计划重试（入口会复核指纹），
                  指纹漂移则重新探测、重新生成计划再续跑 —— 结构上保证
                  “重试不会把旧机动作套到新机上”。
"""
from __future__ import annotations

import json
import os
from typing import List, Optional

from .capabilities import probe
from .machine import SimulatedCrash
from .planner import Intent, Plan, Refusal  # noqa: F401  (Refusal 由调用方处理)


class CapabilityDriftError(Exception):
    """执行期间机器能力指纹变了（例如被换版）：计划作废，必须重新探测。"""

    def __init__(self, expected: str, actual: str):
        self.expected, self.actual = expected, actual
        super().__init__(f"能力指纹漂移：计划基于 {expected[:12]}，"
                         f"当前机器是 {actual[:12]}；必须重新探测并重新生成计划")


class StepVerificationError(Exception):
    """步骤执行后效果验证失败。"""


class Journal:
    """落盘的执行日志：已完成步骤 + 事件流。支持跨进程重试。"""

    def __init__(self, path):
        self.path = str(path)
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        else:
            self.data = {"plans": {}, "events": []}

    def is_done(self, plan_id: str, step_id: str) -> bool:
        return self.data["plans"].get(plan_id, {}).get("steps", {}).get(step_id) == "done"

    def mark_done(self, plan_id: str, step_id: str) -> None:
        self.data["plans"].setdefault(plan_id, {}).setdefault("steps", {})[step_id] = "done"
        self._save()

    def event(self, kind: str, message: str) -> None:
        self.data["events"].append({"kind": kind, "message": message})
        self._save()

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


class Executor:
    """revalidate="per-step" 每步前复核指纹；"never" 是危险对照组。"""

    def __init__(self, machine, journal: Journal, revalidate: str = "per-step"):
        assert revalidate in ("per-step", "never")
        self.machine, self.journal, self.revalidate = machine, journal, revalidate

    def run(self, plan: Plan) -> None:
        if self.revalidate != "never":
            self._check_drift(plan)
        for step in plan.steps:
            if self.revalidate == "per-step":
                self._check_drift(plan)
            if self.journal.is_done(plan.plan_id, step.id):
                self.journal.event("skip", f"日志命中，跳过 {step.id}")
                continue
            if step.verify(self.machine):
                self.journal.event("skip", f"效果已达成，跳过 {step.id}")
                self.journal.mark_done(plan.plan_id, step.id)
                continue
            step.apply(self.machine)
            if not step.verify(self.machine):
                if self.revalidate != "never":
                    # 验证失败先排除“世界变了”：漂移优先于步骤失败报告
                    self._check_drift(plan)
                raise StepVerificationError(f"步骤 {step.id}（{step.description}）执行后效果验证失败")
            self.journal.mark_done(plan.plan_id, step.id)

    def _check_drift(self, plan: Plan) -> None:
        current = probe(self.machine).fingerprint
        if current != plan.fingerprint:
            self.journal.event("drift",
                               f"计划指纹 {plan.fingerprint[:12]} != 当前 {current[:12]}")
            raise CapabilityDriftError(plan.fingerprint, current)


class ResilientRunner:
    """探测 → 规划 → 执行 → （崩溃重试 / 漂移重规划）的闭环。"""

    def __init__(self, machine, planner, journal: Journal,
                 max_replans: int = 3, max_crashes: int = 3):
        self.machine, self.planner, self.journal = machine, planner, journal
        self.max_replans, self.max_crashes = max_replans, max_crashes

    def run(self, intents: List[Intent]) -> Plan:
        plan: Optional[Plan] = None
        replans = crashes = 0
        while True:
            if plan is None:
                snapshot = probe(self.machine)
                # Refusal 是终态：不重试，直接抛给调用方
                plan = self.planner.plan(intents, snapshot)
                self.journal.event(
                    "plan", f"{plan.planner} 生成计划 {plan.plan_id[:12]} "
                            f"@指纹 {snapshot.fingerprint[:12]}")
            try:
                Executor(self.machine, self.journal).run(plan)
                return plan
            except SimulatedCrash as exc:
                crashes += 1
                if crashes > self.max_crashes:
                    raise
                # 按原计划重试；Executor 入口会复核指纹，若已换版会自动升级为重规划
                self.journal.event("crash", f"{exc}；按原计划重试（执行器入口会复核指纹）")
            except CapabilityDriftError as exc:
                replans += 1
                if replans > self.max_replans:
                    raise
                self.journal.event("replan", str(exc))
                plan = None  # 机器换版了：重新探测、重新生成计划
