"""能力探测：不看主机名，只看机器当下的事实，并给事实集算一个指纹。

计划与指纹绑定；执行前重新探测比对指纹，就能发现“探测之后机器被换版”。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Mapping, Optional

from .appspec import APP


@dataclass(frozen=True)
class CapabilitySnapshot:
    facts: Mapping[str, str]
    fingerprint: str

    def fact(self, key: str, default: Optional[str] = None) -> Optional[str]:
        return self.facts.get(key, default)


def probe(machine, app: str = APP) -> CapabilitySnapshot:
    machine.checkpoint()  # 每次探测都可能观察到一台已被替换的机器
    facts = {
        "init.system": machine.init_system,
        "os.release": machine.os_release,
        "image.id": str(machine.image_id),
    }
    res = machine.resolve_application(app)
    if res is None:
        facts[f"app.{app}.present"] = "no"
    else:
        facts.update({
            f"app.{app}.present": "yes",
            f"app.{app}.service": res.name,
            f"app.{app}.manager": res.manager,
            f"app.{app}.unit": res.unit,
            f"app.{app}.config": res.config_path,
        })
    canonical = json.dumps(facts, sort_keys=True, ensure_ascii=False)
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
    return CapabilitySnapshot(facts=facts, fingerprint=fingerprint)
