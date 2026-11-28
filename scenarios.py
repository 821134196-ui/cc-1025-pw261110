"""场景演示：在同一批模拟机器上对比三种策略。

    python3 scenarios.py

四个场景：
  A 同名路径指向不同服务（gen2 上 /etc/myapp/config.ini 属于遗留 shim）
  B 探测之后机器被换版（gen1 -> gen2），看重试会不会把旧机动作套到新机上
  C 某一步只执行了一半（宕机注入），看重试是否幂等
  D 能力缺失（机器上根本没装应用），看“自动映射”与“拒绝”的差别
"""
from __future__ import annotations

import tempfile

from opsrunner import (DESIRED_CONFIG, GEN1, GEN2, LEGACY_ACTIONS, MARKER_FILE,
                       VERSION, AutoMapPlanner, CommandFailedError, Executor,
                       FakeMachine, Journal, Refusal, ResilientRunner,
                       SimulatedCrash, StrictPlanner, StepVerificationError,
                       deploy_config, probe, restart_app, run_legacy_script)

INTENTS = [deploy_config(DESIRED_CONFIG, VERSION), restart_app(DESIRED_CONFIG)]
SHIM_CONFIG = "/etc/myapp/config.ini"
REAL_CONFIG = "/etc/myappd/myapp.toml"


def tmp_journal() -> Journal:
    return Journal(tempfile.mkdtemp(prefix="opsrun-") + "/journal.json")


def banner(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 60 - len(title)))


def scenario_a() -> dict:
    banner("场景 A：同名路径指向不同服务（gen2 机器，主机名仍是旧的 web-07）")
    out = {}

    # 1) 旧主机名脚本
    m = FakeMachine(GEN2, hostname="web-07")
    run_legacy_script(m)  # 不抛异常 —— 自以为成功
    out["legacy"] = {
        "自述结果": "退出码 0，自以为成功",
        "myappd 已配置并运行": m.service_state("myappd")["running"]
        and m.service_state("myappd")["loaded_config"] == DESIRED_CONFIG,
        "shim 配置被污染": m.read_file(SHIM_CONFIG) == DESIRED_CONFIG,
        "shim 被重启": m.service_state("myapp-legacy-shim")["running"],
    }
    print(f"  旧主机名脚本   : {out['legacy']['自述结果']} —— 实际: "
          f"myappd 正确? {out['legacy']['myappd 已配置并运行']}，"
          f"shim 配置被污染? {out['legacy']['shim 配置被污染']}，"
          f"shim 被重启? {out['legacy']['shim 被重启']}")

    # 2) 自动映射旧动作
    m = FakeMachine(GEN2, hostname="web-07")
    plan = AutoMapPlanner(LEGACY_ACTIONS).plan(INTENTS, probe(m))
    try:
        Executor(m, tmp_journal()).run(plan)
        out["automap"] = {"自述结果": "完成", "污染": m.read_file(SHIM_CONFIG) == DESIRED_CONFIG}
    except CommandFailedError as exc:
        out["automap"] = {"自述结果": f"吵闹失败（{exc}）",
                          "污染": m.read_file(SHIM_CONFIG) == DESIRED_CONFIG}
    print(f"  自动映射旧动作 : {out['automap']['自述结果']} —— "
          f"但失败前已把配置写进 shim 路径? {out['automap']['污染']}")

    # 3) 能力探测 + 严格规划
    m = FakeMachine(GEN2, hostname="web-07")
    snap = probe(m)
    plan = StrictPlanner().plan(INTENTS, snap)
    print("  能力探测+规划  : 生成的具体步骤 ——")
    for line in plan.to_script().splitlines():
        print(f"      {line}")
    Executor(m, tmp_journal()).run(plan)
    ok = (m.service_state("myappd")["running"]
          and m.service_state("myappd")["loaded_config"] == DESIRED_CONFIG
          and m.read_file(SHIM_CONFIG) != DESIRED_CONFIG
          and not m.service_state("myapp-legacy-shim")["running"])
    out["strict"] = {"结果正确且 shim 未受影响": ok}
    print(f"                 结果: myappd 用新配置运行，shim 原封不动 -> {ok}")
    assert ok
    return out


def scenario_b() -> dict:
    banner("场景 B：探测之后机器被换版（gen1 -> gen2），重试会不会把旧机动作套到新机上")
    out = {}

    # 严格运行器：第一步（2 次变更）完成后机器被换版
    m = FakeMachine(GEN1, hostname="web-07")
    m.arm_reimage(GEN2, after_ops=2)
    journal = tmp_journal()
    plan = ResilientRunner(m, StrictPlanner(), journal).run(INTENTS)
    post = m.commands_on_image()  # 换版后的新镜像上执行过的命令
    old_style = [c for c in post if c.startswith("service ")]
    out["strict"] = {
        "换版后执行了旧式命令": old_style,
        "新镜像上 myappd 正确": m.service_state("myappd")["loaded_config"] == DESIRED_CONFIG,
        "shim 配置未被触碰": m.read_file(SHIM_CONFIG) != DESIRED_CONFIG,
        "最终计划指纹": plan.fingerprint[:12],
    }
    print("  能力探测+规划  : 第一步后机器换版 -> 执行器复核指纹发现漂移，"
          "重新探测并生成 gen2 计划")
    for ev in journal.data["events"]:
        print(f"      [journal:{ev['kind']}] {ev['message']}")
    print(f"      换版后执行的命令: {post or '(无)'}；旧式命令: {old_style or '(无)'}")
    print(f"      新镜像上 myappd 配置正确? {out['strict']['新镜像上 myappd 正确']}，"
          f"shim 未被触碰? {out['strict']['shim 配置未被触碰']}")
    assert not old_style and out["strict"]["新镜像上 myappd 正确"]

    # 对照：关闭指纹复核的执行器，拿着 gen1 计划直接续跑
    m2 = FakeMachine(GEN1, hostname="web-07")
    stale = StrictPlanner().plan(INTENTS, probe(m2))  # gen1 计划
    m2.arm_reimage(GEN2, after_ops=2)
    j2 = tmp_journal()
    naive = Executor(m2, j2, revalidate="never")
    failures = 0
    for _ in range(2):  # 重试只会反复失败，并把旧动作打到新机器上
        try:
            naive.run(stale)
        except StepVerificationError:
            failures += 1
    post2 = m2.commands_on_image()
    out["naive"] = {
        "换版后执行的命令": post2,
        "shim 被重启次数": sum(1 for c in post2 if c == "service myapp restart"),
        "shim 配置被污染": m2.read_file(SHIM_CONFIG) == DESIRED_CONFIG,
        "卡死在验证失败": failures == 2,
    }
    print(f"  对照(不复核指纹): 换版后仍执行 {post2} —— 命中兼容 shim，rc=0；"
          f"shim 配置被污染? {out['naive']['shim 配置被污染']}，随后验证失败卡死")
    assert out["naive"]["shim 被重启次数"] >= 1 and failures == 2
    assert out["naive"]["shim 配置被污染"]
    return out


def scenario_c() -> dict:
    banner("场景 C：某一步只执行了一半（写完配置、登记版本前宕机），重试是否幂等")
    out = {}

    # 严格运行器
    m = FakeMachine(GEN2, hostname="web-07")
    m.arm_crash(after_ops=1)  # install-config 步骤内：写完配置就宕机
    journal = tmp_journal()
    ResilientRunner(m, StrictPlanner(), journal).run(INTENTS)
    markers = m.read_file(MARKER_FILE).splitlines()
    restarts = [c for c in m.commands_on_image() if "restart" in c]
    out["strict"] = {"版本登记次数": markers.count(VERSION),
                     "重启次数": len(restarts),
                     "配置正确": m.read_file(REAL_CONFIG) == DESIRED_CONFIG}
    print(f"  能力探测+规划  : 宕机后按原计划重试 -> 版本登记 {markers.count(VERSION)} 次、"
          f"重启 {len(restarts)} 次、配置正确? {out['strict']['配置正确']}")
    for ev in journal.data["events"]:
        print(f"      [journal:{ev['kind']}] {ev['message']}")
    assert markers.count(VERSION) == 1 and len(restarts) == 1

    # 对照：旧脚本崩溃后从头重跑（非幂等）
    m2 = FakeMachine(GEN1, hostname="web-07")
    m2.arm_crash(after_ops=2)  # 写完配置、登记完版本，重启前宕机
    try:
        run_legacy_script(m2)
    except SimulatedCrash:
        pass
    run_legacy_script(m2)  # 运维习惯：从头再跑一遍
    markers2 = m2.read_file(MARKER_FILE).splitlines()
    out["legacy"] = {"版本登记次数": markers2.count(VERSION)}
    print(f"  对照(旧脚本)   : 从头重跑 -> 版本被重复登记 {markers2.count(VERSION)} 次")
    assert markers2.count(VERSION) == 2
    return out


def scenario_d() -> dict:
    banner("场景 D：能力缺失（机器上根本没装应用），自动映射 vs 拒绝")
    out = {}

    # 严格规划：拒绝
    m = FakeMachine(GEN2, hostname="web-07", with_app=False)
    try:
        StrictPlanner().plan(INTENTS, probe(m))
        raise AssertionError("应当拒绝")
    except Refusal as exc:
        out["strict"] = {"拒绝": str(exc)}
        print(f"  能力探测+规划  : 拒绝 —— {exc}")
    assert not m.fs, "拒绝时不应产生任何副作用"

    # 对照：自动映射照样生成计划并执行
    m2 = FakeMachine(GEN2, hostname="web-07", with_app=False)
    plan = AutoMapPlanner(LEGACY_ACTIONS).plan(INTENTS, probe(m2))
    try:
        Executor(m2, tmp_journal()).run(plan)
        raise AssertionError("应当失败")
    except CommandFailedError as exc:
        garbage = m2.read_file(SHIM_CONFIG) == DESIRED_CONFIG
        out["automap"] = {"结果": f"报错（{exc}）", "已制造垃圾文件": garbage}
        print(f"  自动映射旧动作 : {exc} —— 且已在空机器上写出垃圾配置? {garbage}")
    assert out["automap"]["已制造垃圾文件"]
    return out


def main() -> None:
    a, b, c, d = scenario_a(), scenario_b(), scenario_c(), scenario_d()
    banner("对比总结")
    rows = [
        ("策略", "同名路径陷阱", "探测后换版+重试", "能力缺失", "半步后重试"),
        ("旧主机名脚本", "静默做错(rc=0)", "把 gen1 动作打到 gen2", "污染后报错", f"重复登记x{c['legacy']['版本登记次数']}"),
        ("自动映射旧动作", "污染后报错", "同左", "污染后报错", "非幂等(重复追加)"),
        ("能力探测+拒绝", "正确执行", "漂移->重探测->正确", "明确拒绝,零副作用", "幂等补齐(各1次)"),
    ]
    widths = [max(len(str(r[i])) for r in rows) for i in range(5)]
    for r in rows:
        print("  " + "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(r)))
    print("\n所有场景断言通过。")


if __name__ == "__main__":
    main()
