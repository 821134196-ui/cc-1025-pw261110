"""离线运维运行器：先探测能力，再生成并执行具体步骤。"""
from .appspec import APP, DESIRED_CONFIG, MARKER_FILE, VERSION
from .capabilities import CapabilitySnapshot, probe
from .executor import (CapabilityDriftError, Executor, Journal, ResilientRunner,
                       StepVerificationError)
from .legacy import LEGACY_ACTIONS, run_legacy_script, select_actions_by_hostname
from .machine import (GEN1, GEN2, AppResolution, CommandFailedError, CommandResult,
                      FakeMachine, SimulatedCrash)
from .planner import (AutoMapPlanner, Intent, Plan, Refusal, Step, StrictPlanner,
                      deploy_config, restart_app)

__all__ = [
    "APP", "DESIRED_CONFIG", "MARKER_FILE", "VERSION",
    "CapabilitySnapshot", "probe",
    "CapabilityDriftError", "Executor", "Journal", "ResilientRunner",
    "StepVerificationError",
    "LEGACY_ACTIONS", "run_legacy_script", "select_actions_by_hostname",
    "GEN1", "GEN2", "AppResolution", "CommandFailedError", "CommandResult",
    "FakeMachine", "SimulatedCrash",
    "AutoMapPlanner", "Intent", "Plan", "Refusal", "Step", "StrictPlanner",
    "deploy_config", "restart_app",
]
