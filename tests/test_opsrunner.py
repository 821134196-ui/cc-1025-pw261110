"""离线运行器测试：探测 / 规划 / 执行 / 重试 在四类模拟故障下的行为。"""
from __future__ import annotations

import tempfile
import unittest

from opsrunner import (DESIRED_CONFIG, GEN1, GEN2, LEGACY_ACTIONS, MARKER_FILE,
                       VERSION, AutoMapPlanner, CapabilityDriftError,
                       CommandFailedError, Executor, FakeMachine, Journal,
                       Refusal, ResilientRunner, SimulatedCrash, StrictPlanner,
                       StepVerificationError, deploy_config, probe,
                       restart_app, run_legacy_script)

INTENTS = [deploy_config(DESIRED_CONFIG, VERSION), restart_app(DESIRED_CONFIG)]
SHIM_CONFIG = "/etc/myapp/config.ini"
REAL_CONFIG = "/etc/myappd/myapp.toml"
SHIM_FACTORY = "# legacy shim config (do not edit)\n"


class OpsrunnerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="opsrun-test-")
        self.journal = Journal(f"{self._tmp.name}/journal.json")

    def tearDown(self):
        self._tmp.cleanup()


class TestProbe(OpsrunnerTestCase):
    def test_probe_distinguishes_generations(self):
        g1, g2 = probe(FakeMachine(GEN1)), probe(FakeMachine(GEN2))
        self.assertEqual(g1.fact("init.system"), "sysv")
        self.assertEqual(g2.fact("init.system"), "systemd")
        self.assertNotEqual(g1.fingerprint, g2.fingerprint)

    def test_probe_resolves_real_service_not_same_name_path(self):
        # 同名路径 /etc/myapp/config.ini 在 gen2 上属于 shim；
        # 探测必须找到真正消费配置的服务 myappd 和它的真实路径
        snap = probe(FakeMachine(GEN2))
        self.assertEqual(snap.fact("app.myapp.service"), "myappd")
        self.assertEqual(snap.fact("app.myapp.config"), REAL_CONFIG)
        self.assertEqual(snap.fact("app.myapp.unit"), "myappd.service")

    def test_fingerprint_stable_until_reimage(self):
        m = FakeMachine(GEN1)
        fp1 = probe(m).fingerprint
        self.assertEqual(fp1, probe(m).fingerprint)  # 机器不变，指纹稳定
        m.reimage(GEN1)  # 即使换成同代镜像，机器身份也变了
        fp2 = probe(m).fingerprint
        self.assertNotEqual(fp1, fp2)
        m.reimage(GEN2)
        self.assertNotEqual(fp2, probe(m).fingerprint)


class TestSameNamePathTrap(OpsrunnerTestCase):
    """场景 A：同名路径指向不同服务。"""

    def test_strict_plan_uses_probed_layout(self):
        m = FakeMachine(GEN2)
        plan = StrictPlanner().plan(INTENTS, probe(m))
        script = plan.to_script()
        self.assertIn("systemctl restart myappd.service", script)
        self.assertIn(REAL_CONFIG, script)
        self.assertNotIn(SHIM_CONFIG, script)
        Executor(m, self.journal).run(plan)
        self.assertEqual(m.read_file(REAL_CONFIG), DESIRED_CONFIG)
        self.assertEqual(m.service_state("myappd")["loaded_config"], DESIRED_CONFIG)
        # 陷阱路径与 shim 服务原封不动
        self.assertEqual(m.read_file(SHIM_CONFIG), SHIM_FACTORY)
        self.assertFalse(m.service_state("myapp-legacy-shim")["running"])

    def test_legacy_script_silently_hits_shim(self):
        m = FakeMachine(GEN2, hostname="web-07")  # 换版不换名，主机名分支选错
        run_legacy_script(m)  # 不报错 —— 自以为成功
        self.assertEqual(m.read_file(SHIM_CONFIG), DESIRED_CONFIG)      # 污染 shim 配置
        self.assertTrue(m.service_state("myapp-legacy-shim")["running"])  # 重启了错服务
        self.assertFalse(m.service_state("myappd")["running"])            # 真服务没动

    def test_automap_fails_noisily_but_pollutes_first(self):
        m = FakeMachine(GEN2)
        plan = AutoMapPlanner(LEGACY_ACTIONS).plan(INTENTS, probe(m))
        self.assertIn("systemctl restart myapp", plan.to_script())  # 机械翻译
        with self.assertRaises(CommandFailedError):  # Unit myapp.service 不存在
            Executor(m, self.journal).run(plan)
        # 报错之前，配置已经写进了 shim 的同名路径
        self.assertEqual(m.read_file(SHIM_CONFIG), DESIRED_CONFIG)
        self.assertFalse(m.service_state("myappd")["running"])


class TestReimageAfterProbe(OpsrunnerTestCase):
    """场景 B：探测后机器换版，重试不得把旧机动作套到新机上。"""

    def test_retry_after_reimage_replans_and_never_uses_old_actions(self):
        m = FakeMachine(GEN1, hostname="web-07")
        m.arm_reimage(GEN2, after_ops=2)  # 第一步完成后被换版
        plan = ResilientRunner(m, StrictPlanner(), self.journal).run(INTENTS)
        # 最终计划是基于 gen2 指纹重新生成的
        self.assertEqual(plan.fingerprint, probe(m).fingerprint)
        # 换版后的新镜像上没有执行过任何 gen1 风格的命令
        post = m.commands_on_image()
        self.assertEqual(post, ["systemctl restart myappd.service"])
        self.assertFalse(any(c.startswith("service ") for c in post))
        # 新机器状态正确，shim 未被触碰
        self.assertEqual(m.service_state("myappd")["loaded_config"], DESIRED_CONFIG)
        self.assertEqual(m.read_file(SHIM_CONFIG), SHIM_FACTORY)
        # 日志里能看到漂移与重规划
        kinds = [e["kind"] for e in self.journal.data["events"]]
        self.assertIn("drift", kinds)
        self.assertIn("replan", kinds)

    def test_executor_without_revalidation_applies_stale_plan(self):
        m = FakeMachine(GEN1, hostname="web-07")
        stale = StrictPlanner().plan(INTENTS, probe(m))  # gen1 计划
        m.arm_reimage(GEN2, after_ops=2)
        naive = Executor(m, self.journal, revalidate="never")
        for _ in range(2):  # 重试只会反复失败，且把旧动作打到新机器上
            with self.assertRaises(StepVerificationError):
                naive.run(stale)
        # gen2 镜像上留下了 gen1 计划的痕迹：shim 配置被改写、shim 被旧命令重启
        self.assertEqual(m.commands_on_image(), ["service myapp restart"])
        self.assertEqual(m.read_file(SHIM_CONFIG), DESIRED_CONFIG)
        self.assertTrue(m.service_state("myapp-legacy-shim")["running"])
        self.assertFalse(m.service_state("myappd")["running"])

    def test_drift_error_is_raised_per_step(self):
        m = FakeMachine(GEN1)
        plan = StrictPlanner().plan(INTENTS, probe(m))
        m.reimage(GEN2)
        with self.assertRaises(CapabilityDriftError):
            Executor(m, self.journal).run(plan)
        self.assertEqual(m.commands_on_image(), [])  # 一条命令都没执行


class TestHalfExecutedStep(OpsrunnerTestCase):
    """场景 C：某一步只执行了一半。"""

    def test_crash_mid_step_retry_is_idempotent(self):
        m = FakeMachine(GEN2)
        m.arm_crash(after_ops=1)  # install-config 步骤内：写完配置就宕机
        ResilientRunner(m, StrictPlanner(), self.journal).run(INTENTS)
        # 每个效果恰好一次：配置精确、版本登记一次、重启一次
        self.assertEqual(m.read_file(REAL_CONFIG), DESIRED_CONFIG)
        self.assertEqual(m.read_file(MARKER_FILE).splitlines().count(VERSION), 1)
        restarts = [c for c in m.commands_on_image() if "restart" in c]
        self.assertEqual(len(restarts), 1)
        kinds = [e["kind"] for e in self.journal.data["events"]]
        self.assertIn("crash", kinds)

    def test_legacy_retry_duplicates_marker(self):
        m = FakeMachine(GEN1)
        m.arm_crash(after_ops=2)  # 写完配置、登记完版本，重启前宕机
        with self.assertRaises(SimulatedCrash):
            run_legacy_script(m)
        run_legacy_script(m)  # 运维习惯：从头再跑一遍
        self.assertEqual(m.read_file(MARKER_FILE).splitlines().count(VERSION), 2)

    def test_journal_resume_skips_completed_steps_across_processes(self):
        m = FakeMachine(GEN2)
        plan = StrictPlanner().plan(INTENTS, probe(m))
        Executor(m, self.journal).run(plan)
        commands_before = len(m.command_log)
        # 模拟另一个进程：同一日志文件、新的执行器实例
        journal2 = Journal(self.journal.path)
        Executor(m, journal2).run(plan)
        self.assertEqual(len(m.command_log), commands_before)  # 没有重复执行
        self.assertTrue(any(e["kind"] == "skip" for e in journal2.data["events"]))


class TestInsufficientCapability(OpsrunnerTestCase):
    """场景 D：能力缺失 —— 自动映射 vs 拒绝。"""

    def test_strict_planner_refuses_with_missing_capability_listed(self):
        m = FakeMachine(GEN2, with_app=False)
        with self.assertRaises(Refusal) as ctx:
            StrictPlanner().plan(INTENTS, probe(m))
        self.assertIn("app.myapp.present", str(ctx.exception))
        self.assertEqual(m.fs, {})  # 拒绝是规划期行为，零副作用

    def test_refusal_is_terminal_for_runner(self):
        m = FakeMachine(GEN2, with_app=False)
        runner = ResilientRunner(m, StrictPlanner(), self.journal)
        with self.assertRaises(Refusal):  # 不重试、不降级，直接抛出
            runner.run(INTENTS)

    def test_automap_never_refuses_and_pollutes(self):
        m = FakeMachine(GEN2, with_app=False)
        plan = AutoMapPlanner(LEGACY_ACTIONS).plan(INTENTS, probe(m))  # 照样出计划
        with self.assertRaises(CommandFailedError):
            Executor(m, self.journal).run(plan)
        self.assertEqual(m.read_file(SHIM_CONFIG), DESIRED_CONFIG)  # 空机器上的垃圾


if __name__ == "__main__":
    unittest.main()
