# opsrunner：先探测能力、再生成步骤的离线运维运行器

一条运维脚本要在两代机器上运行。旧做法是靠主机名选择操作；新机器的文件布局
和服务管理命令不同，主机名分支在“换版不换名”时必然选错。本仓库把脚本拆成
三段式流水线，并用模拟故障验证重试安全。

## 设计

```
意图(deploy-config / restart-app)
   │  probe(machine)  —— 不看主机名，只采集机器当下事实
   ▼
CapabilitySnapshot  —— 事实集 + 指纹(sha256)
   │  StrictPlanner   —— 只按已验证能力生成；能力不足 → Refusal（终态）
   ▼
Plan               —— 可审查的具体步骤清单，绑定能力指纹
   │  Executor        —— 每步前复核指纹；步骤幂等；效果验证；日志落盘
   ▼
ResilientRunner    —— 崩溃按原计划重试（入口复核指纹），漂移则重探测重规划
```

关键决策：

- **探测问的是“谁消费这个路径”，不是“路径在不在”**。gen2 上
  `/etc/myapp/config.ini` 与 `/etc/init.d/myapp` 都还在，但属于遗留的
  `myapp-legacy-shim`；真正的应用是 `myappd.service` +
  `/etc/myappd/myapp.toml`。
- **计划绑定能力指纹，执行前逐步复核**。探测之后机器被换版 → 指纹漂移 →
  `CapabilityDriftError` → 重新探测、重新生成计划。结构上保证“重试不会把
  旧机动作套到新机上”。步骤验证失败时也先复核指纹：漂移优先于步骤失败报告。
- **验证效果，不看退出码**。gen2 的兼容 shim 会让 `service myapp restart`
  返回 0 却重启了错误的服务；verify 检查的是“目标服务正运行且加载了目标配置”。
- **步骤幂等 + 落盘日志**。半步执行后重试：已达成的效果被 verify 跳过，
  未完成的补齐；每个效果恰好发生一次。日志（`Journal`）支持跨进程续跑。
- **拒绝是终态**。能力缺失时 `Refusal` 列出缺失能力与已探测事实，零副作用，
  不重试、不降级硬跑。

## 对比：自动映射旧动作 vs 能力不足而拒绝

`AutoMapPlanner`（对照组）把旧动作表按字符串规则机械映射：路径原样保留、
`service X restart` 翻译成 `systemctl restart X`、只看退出码。它从不拒绝。
实测（`python3 scenarios.py`，全部断言通过）：

| 策略 | 同名路径陷阱 | 探测后换版+重试 | 能力缺失 | 半步后重试 |
|---|---|---|---|---|
| 旧主机名脚本 | 静默做错（rc=0，重启了 shim） | 把 gen1 动作打到 gen2 | 污染后报错 | 重复登记 x2 |
| 自动映射旧动作 | 污染 shim 配置后才报错 | 同左 | 在空机器上写垃圾后报错 | 非幂等（重复追加） |
| 能力探测+拒绝 | 正确执行 | 漂移→重探测→正确 | 明确拒绝，零副作用 | 幂等补齐（各 1 次） |

结论：自动映射把“报错”从规划期推迟到执行期，且报错前污染已经造成；
同名路径场景下它甚至不会报错。拒绝把失败提前到零副作用的规划期，
并给出可行动的缺失能力清单。

## 模拟环境

`FakeMachine` 支持两类故障注入：

- `arm_crash(after_ops=N)` —— 第 N 次变更操作后宕机（一步只执行了一半）
- `arm_reimage(gen, after_ops=N)` —— 第 N 次变更后整机换版（探测后换版）；
  任何交互（含只读探测）都可能观察到机器已被替换

## 运行

```bash
python3 scenarios.py                  # 四场景对比演示（自带断言）
python3 -m unittest discover -s tests # 15 个单元测试
```

## 目录

```
opsrunner/
  appspec.py       部署目标规格（与机型无关，新旧共用）
  machine.py       两代机器的离线模拟 + 故障注入
  capabilities.py  能力探测：事实集 + 指纹
  planner.py       StrictPlanner（拒绝）/ AutoMapPlanner（对照）
  executor.py      Executor（漂移复核、幂等续跑）/ ResilientRunner / Journal
  legacy.py        被替换的旧主机名脚本（对照）
scenarios.py       场景 A-D 演示
tests/             单元测试
```
