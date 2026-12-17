# FeatureBench 批次运行与历史记录

## 当前协议 v2 的运行入口

新批次使用 [`whole-task-matched-direct-v2`](workflow-benchmark-plan.md)。W 的整题负责人、可选协助和独立审核，以及 S、O 的两次独立单会话均请求 Codex `gpt-6.3-astra` / `ultra`。S、O 仅保留为队列标识。**本次迁移未启动正式评测，尚无 v2 官方成绩。**

### 开跑前

在项目根目录使用已安装项目的虚拟环境。每个演练创建自己的新目录，避免写入历史库。以下命令只登记、演练或读取 Codex 登录和模型目录，不发送模型任务。

```sh
driver=scripts/workflow_benchmark
python=.venv/bin/python
batch=$(mktemp -d "${TMPDIR:-/tmp}/featurebench-v2.XXXXXXXX")
"$python" -B "$driver/cohort.py" register "$batch"
"$python" -B "$driver/rehearse_recovery.py" "$batch/rehearsal/recovery-1"
"$python" -B "$driver/rehearse_queue.py" "$batch/rehearsal/queue-1"
"$python" -B "$driver/service.py" preflight "$batch"
```

临时目录只适合自检。正式批次应从新的持久目录开始，保留完整路径。采用 macOS 用户服务时，用 `"$python" -B "$driver/service.py" check-service "$batch"` 在服务环境执行预检，等待读取 `service-preflight.json`。如已配置 `cli-environment.json`，以 `providers.codex.binary` 为准，否则使用工作台解析的 Codex。核对登录、CLI 版本、二进制摘要和目录中实际可选的型号及强度。缺少 Astra 或 Ultra 时先解决运行时问题，禁止降档续跑。

### 正式派发会消耗模型额度

[封版程序](../scripts/workflow_benchmark/release.py)还要求可信端准备数据、镜像、12 题官方初始化和三组隔离仓库，生成基线清单，并完成 F01 非答案补丁自检和评分恢复演练。上面的队列自检无法替代这些证据。环境与源码就绪后，用以下命令冻结、核对和启动新批次。

```sh
"$python" -B "$driver/cohort.py" snapshot "$batch" &&
"$python" -B "$driver/release.py" "$batch" &&
"$python" -B "$driver/service.py" start "$batch"
```

同一 v2 批次恢复时沿用原登记、源码快照、队列与时限。服务完成后查看 `report/comparison.json` 的 `model_protocol`、`registered_arms` 和逐题回执，区分工作台交付、公开测试、独审与官方解题。

### 复核 v1 历史证据

读取旧批次时先核对其 `registration.json` 和封印。可用当前报告工具把复算结果写入新的独立目录，保留原始报告。下例中的 `archive` 指向旧批次目录。

```sh
out=$(mktemp -d "${TMPDIR:-/tmp}/featurebench-report.XXXXXXXX")
"$python" -B "$driver/report.py" "$archive" --out "$out"
```

复现旧执行流程需要与当时登记匹配的封存驱动、源码、CLI、环境和输入。仅切换 `MULTI_AGENT_PROFILE=legacy-v1` 无法让当前驱动接管旧队列。历史模型若已不可用，保留原始证据和判分，另开新批次记录新的尝试。

---

## 历史协议 v1 · 2026-11-30 正式批次及后续补测

以下记录按各自批次的模型、席位和交付规则解读。公开仓库提供[导出与独立判分步骤](featurebench.md)。脚注列出运行方本地归档中的原始证据路径。

本轮比较三层工作台 W、直接 Sol 的 S 和直接 Opus 的 O 在 12 道功能题上的官方解决率。36 个单元按六种先后顺序各两轮串行派发，包含全部 F01–F12。每题每组自收到原题起至封存候选有 3,600 秒。准备和评分另行计时。按用户最后指令跳过 P1/P2 付费试跑，实际额度与时间按原生回执入账。开发席按用户指定登记为 Astra ultra，各组参测角色均请求 high。正式登记[^run-1] · [原计划](workflow-benchmark-plan.md) · 逐题状态和结果[^run-2]

### 正式结果

12 道题、36 个实验臂均已完成官方判题。直接 Opus 解决 **5/12**，直接 Sol 解决 **1/12**，三层工作台解决 **0/12**。工作台相对 Sol 的同题结果是 0 胜、1 负、11 平，相对 Opus 是 0 胜、5 负、7 平。按预登记的「相对两条基线分别净多解至少 2 题」门槛，**本轮不进入更大题集复验**。没有预登记货币上限，两家实际账单均未知。官方结果与配对[^run-3] · 36 臂补丁和判题身份核验[^run-4]

| 组别 | 交付整题候选 | 官方解决 | 交付累计墙钟 | 每题交付墙钟中位数 | 官方评分用时合计 |
|---|---:|---:|---:|---:|---:|
| W 三层工作台 | 1/12 | 0/12（0%） | 4 小时 16 分 18 秒 | 15 分 43 秒 | 4 分 23 秒 |
| S 直接 Sol | 12/12 | 1/12（8.3%） | 1 小时 11 分 15 秒 | 5 分 14 秒 | 8 分 50 秒 |
| O 直接 Opus | 10/12 | 5/12（41.7%） | 52 分 13 秒 | 2 分 12 秒 | 8 分 14 秒 |

首组开始至最后一份官方判分共 **7 小时 55 分 18 秒**，含串行交付、评分、镜像准备及额度等待。交付墙钟包含 W 组自身的咨询、规划、审卡、实施和验收。官方评分用时从各次评测命令启动计算。三组共用的 12 次黑盒遮蔽与初始化实测合计 3 分 47 秒，完整前置环境搭建耗时未单独计量。36 个交付时钟均保留足额 3,600 秒；相邻交付区间无重叠，上个官方评分完成后才启动下一组。F06-S 和 F06-O 是仅有的实际顺序互换。最后一次冷却中，全部直接 Sol 组先完成，F12-W 于 06:40:05 UTC 正常启动，距离 F12-S 判题完成 41 分 20 秒。实际顺序与墙钟[^run-5] · 最后一次恢复[^run-6]

#### 逐题配对

表中百分比为官方目标测试通过率。**已解**表示通过整题官方标准。「无交付」的官方输入为空补丁，保留在端到端分母。F09-S 引入 1 项官方回归，其余已应用补丁均为 0 项回归。逐臂判题回执和原始报告[^run-2]

| 题 | W 工作台 | S 直接 Sol | O 直接 Opus |
|---|---|---|---|
| F01 packaging | 无交付，返工责任卡不唯一 | 96.94% | **已解 100%** |
| F02 FastAPI | 无交付，拆卡不足两张 | 60% | 60% |
| F03 Matplotlib | 无交付，审卡要求修订 | **已解 100%** | **已解 100%** |
| F04 xarray | 无交付，审卡要求修订 | 90% | 90% |
| F05 Astropy | 无交付，规划遇五小时限额 | 54.55% | **已解 100%** |
| F06 Hatch | 无交付，审卡要求修订 | 10.53% | 5.26% |
| F07 Metaflow | 无交付，末阶段审卡要求修订 | 29.03% | **已解 100%** |
| F08 Meson | 无交付，3 个阶段获接受后达到 60 分钟 | 72.73% | **已解 100%** |
| F09 pytest | 无交付，审卡遇 OAuth 401 | 97.04%，1 项回归 | 无交付，OAuth 401 |
| F10 scikit-learn | 无交付，拆卡不足两张 | 90% | 80% |
| F11 mypy | 30% | 30% | 30% |
| F12 seaborn | 无交付，拆卡不足两张 | 96.04% | 无交付，实质输出后遇五小时限额 |

工作台的首要损失发生在交付前。4 题卡在叶卡审核要求修订，3 题卡在委派至少需要两张卡，1 题无法给跨卡缺陷唯一分配返工，1 题超时，另有 2 题遭遇提供方额度或认证故障。工作台共 12 次已观测阶段公开检查全部通过，唯有 F11 最终交付，且官方通过率为 30%。例如 F07 已验收 3 个阶段，末阶段的卡要求删掉与原题要求一致的类型注解，独立审卡据此阻断；F08 已验收 3 个阶段，整题时钟在最后的拆卡流程中到期。以上区分了局部验收和整题完成，并解释了为什么端到端用时较高而解决数较少。F07 审卡理由[^run-7] · F08 时限和进程回收[^run-8]

36 组均向实际提供方尝试请求，35 组有经原生日志确认的实质模型输出。F09-O 仅收到 401，原生 CLI 的错误消息带有 synthetic 标记，输出为 0。F12-O 已有 1,117 个输出 tokens，此后才触及限额。把出现外部故障的 F05、F09、F12 整题排除作描述性核对，其余 9 题的解决数仍为 W 0、S 1、O 4。预登记主结果保留全部 12 题。结论适用于本次指定的模型、档位、无人代选流程和交付期限。原生请求和模型输出核验[^run-4]

#### 分提供方用量

151 个独立原生会话已按会话身份和原始日志哈希去重。失败调用计入所在组。下表以 tokens 为单位，缓存读取和写入已经包含在总量中。逐会话计量复核[^run-9] · 物理会话账本[^run-10]

| 组 / 提供方 | 会话 | 新输入 | 缓存读 | 缓存写 | 输出 | 总 tokens | 客户端估价 |
|---|---:|---:|---:|---:|---:|---:|---|
| W / Claude | 95 | 1,486 | 32,603,972 | 6,237,980 | 930,385 | 39,773,823 | $97.8094 |
| W / Codex | 32 | 1,201,532 | 4,685,312 | 0 | 66,779 | 5,953,623 | 未回报 |
| S / Codex | 12 | 1,057,586 | 21,924,096 | 0 | 181,740 | 23,163,422 | 未回报 |
| O / Claude | 12 | 816 | 50,145,362 | 1,095,674 | 356,436 | 51,598,288 | $25.9264 |

Claude 共报告 **91,372,111** tokens 和 **$123.7358** 客户端估价，Codex 共报告 **29,117,045** tokens。两家回报合计 120,489,156 个 tokens，缓存和模型定价不同，无法从这项合计推算费用。F08-W 最后一次拆卡只有宿主启动证据，其对应规划仍为 pending，缺少可证明已派发的提供方回执和用量。已核验的 151 个会话之外，该步骤保留未知。开发聊天、运维监督和真实账单均未计入模型用量。用量证据与缺项[^run-9]

工作台既有 exporter 对 W、S、O 各重导出 12 条记录，字节与逐题送入官方 grader 的记录一致。批次状态为已评分 36、运行中 0、待启动 0、缺判分 0。基准、导出及配额调度的 70 项离线测试通过。三组导出复核[^run-11] · 正式队列终态[^run-12] · 离线测试记录[^run-13]

### 开跑前的验证

- 可信准备端运行于本机专用 Apple VZ Linux 虚机，使用 Rosetta 执行官方 linux/amd64 镜像。Docker socket 由私有客户端访问，容器和 guest 的宿主挂载已用 canary 核对。12 题固定的数据、评测器和镜像均有 digest。F01 的三份同树副本导出了完全相同的非答案补丁，官方 grader 成功应用补丁并返回未解决。镜像清单[^run-14] · 挂载验证[^run-15] · 真实官方无模型自检[^run-16]
- 每题从官方黑盒初始化后的完整 Git 树出发，旧历史、隐藏测试、参考补丁、原始镜像和其他组的证据位于模型可见范围之外。模型得到原题和独立仓库，注册规则与可见检查随基线冻结。F02 的两份被 Git 忽略的被动 PDM 元数据三组相同。其余预构建与缓存材料留在可信端。三组使用相同的本机 Python 和该题的测试依赖；运行时剔除了 pip、ensurepip 及同名项目副本。F01 的源码和公开检查在实际工具沙箱均可读，旧安装内的 packaging 副本和 wheel 均被拒读。工作台正例[^run-17] · 工作台负例[^run-18] · 直接组核验[^run-19]
- 公开回归选自已遮蔽且仍可见的原仓测试。在固定的 macOS 依赖中，候选回归不可运行的题使用原仓源码的语法 smoke，并在每题记录覆盖范围。F01 的注册命令执行了 60 项原仓测试。正式解题证明取自独立 Linux 官方判题。S 和 O 均可在同一原生会话中触发注册测试、读取输出并修正。W 按产品流程让叶卡实施者使用文件工具，随后由工作台在阶段集成时独立测试，审核阻断可正式返工一次。测试反馈出现的时点与席位是三套实际配置的差异。[三路驱动](../scripts/workflow_benchmark) · 两阶段多叶、返工与时限演练[^run-20]
- 启动许可和单次派发标记先于原生请求持久化。队列可由另一进程恢复，按 PID 和内核出生时间核对并回收超时的后代进程。无模型故障注入覆盖准备中断、创建子进程后尚未登记、中途协调者退出、父先退而子忽略 TERM。跨臂判分、过期候选、无法导出的交付和缺少报告均有单独回归。派发与回收演练[^run-21] · 评分恢复演练[^run-22]

冻结清单按每题记录原始官方提交、注入公共规则后的提交、Git 树、镜像 digest 和可见命令，三份给 exporter 的物理清单独立绑定各组仓库。9 题使用已遮蔽仓库中的功能回归。F03、F05、F10 的 macOS 公开回归在隔离依赖试装后仍分别受本地 C 扩展、构建版本元数据及本地编译包制约，各保留最多 200 个原仓模块的语法 smoke。官方解决率一律由固定 Linux 镜像给出。官方 12 题基线证据[^run-23] · 各题公开检查及共同基线[^run-24] · 当前队列计数[^run-12]

### 计量与解释

正式队列于 2026-11-30 22:53:10 UTC 收到 F01-W 的首个提供方回执。Fable 需求席请求 `claude-fable-5-2`、`high`、只读权限，Claude 原生流第 5 条记录为 `assistant`。回执记录了会话、原题摘要、共同基线和该次派发任务哈希，当时有 1 组运行、35 组待启动。首个原生回执[^run-25] · 正式放行时的输入与软件摘要[^run-26]

每个单元分别记录宿主启动、首次原生已接收请求、候选封存、补丁导出与官方评分。只有取得原生回执且有可判结果的两组进入逐题胜负。已派发且终态无可交付补丁，协议记未解。派发前的故障、仍在进行的尝试、已交付而缺评分，以及未启动的单元各自保留状态。原生记录缺失的成本或 token 为未知。最终表对 W 相对 S、O 各计算有效配对数和胜负差，独立列官方 verdict 与协议结果。累计阶段候选来自产品正式接受回执；三个组的补丁都走工作台既有导出器。[结果计算程序](../scripts/workflow_benchmark/report.py) · [判分身份核验](../scripts/workflow_benchmark/score_identity.py) · [官方补丁导出](featurebench.md)

### 首题 F01

| 组别 | 整题交付 | 官方结果 | 目标测试通过率 | 交付墙钟 |
|---|---|---|---:|---:|
| W 工作台 | 第一阶段获接受，第二阶段审核阻断，无整题候选 | 未解决 | 0%（空补丁） | 22 分 35 秒 |
| S 直接 Sol | 交付补丁，应用成功 | 未解决，零回归 | 96.94% | 6 分 05 秒 |
| O 直接 Opus | 交付补丁，应用成功 | 已解决，零回归 | 100% | 4 分 43 秒 |

W 的两次阶段公开检查各通过 60 项测试。随后 Terra 审核指出第二阶段有解析缺陷，三张子卡同改 `src/packaging/metadata.py`，正式返工返回 `user_decision`。按预登记的无人代选规则，工作台在此结束。本题分别展示了工作台无整题交付、单模型交付部分正确、单模型达成全量官方标准三种结果。W 阶段审核[^run-27] · W 官方判题[^run-28] · S 官方判题[^run-29] · O 官方判题[^run-30]

### 运行期间的提供方可用性

F05-W 在已完成需求咨询后，正式规划收到 Claude 的 `rate_limited` 终态，提供方报告五小时限额于 2026-12-01 01:40 UTC 恢复。该臂用量、无交付与官方未解均保留，原因归为外部额度。F05-S 按原序使用 Codex 继续。下一组使用 Claude 的 F06-O 在工作台写入该组时钟前等待额度窗口；运维使用批次现有的单臂领取锁，等待由独立进程在提供方指定时间自动释放。F05-W 额度错误[^run-31] · 等待依据和领取锁[^run-32]

用户随后指定冷却期间优先执行直接 Sol。15 组评分完成、现场无模型执行时，批次在原 launchd 标签和队列上更换了调度程序。额度拒绝与恢复时间由原生回执确定，已开始的组继续执行，未启动的 S 按原相对顺序提前，恢复后选最早待启动组。没有可用的 S 时串行队列等待。模型执行、各组计时、官方判分仍调用原冻结程序。首次调整中，F06-S 在 01:31:42 UTC 收到原生回执，F06-O 此时尚无时钟或派发标记。原登记号与实际开始时间分别保留。调度修订和软件摘要[^run-33] · 无模型排程核验[^run-34] · 实际调度决定[^run-35]

F06-O 于 01:44:55 UTC 获得真实 Opus 回复并执行文件工具。F09-W 审卡与 F09-O 随后遇到 OAuth 过期，提供方返回 HTTP 401；两臂按原尝试封存。F10-S 继续运行期间，在空白运维目录用相同 Claude CLI 和已有 Max 订阅打开账户用量页。04:53 UTC 页面成功读回五小时窗口已用 80%，该账户检查的模型输入和输出均为 0。F10-O 在计时前解除认证等待。F06-O 原生回执[^run-36] · F09-O 认证错误[^run-37] · 恢复核验[^run-38]

F12-O 遇到第二次五小时额度拒绝，原生回执指定 06:40 UTC 恢复。F12-S 正常交付并完成判题后，队列仅余 F12-W，保持等待。F12-W 恢复后收到实质 Fable 回复，随后因阶段拆卡不足两张而终止。该批没有额外模型重开尝试。36 份官方报告齐全后，已核对专用 Linux 虚机内剩余容器和本批镜像标签均为 0，随后停止该虚机。限额原始依据[^run-39] · 恢复计时[^run-6] · 专用虚机收尾[^run-40]

### 2026-12-01 修后 W 的两道预留题

另起批次用当前修后工作树串行执行 P1 setuptools 和 P2 pydantic，各一次、每题 60 分钟。官方解决 **0/2**，最终非空补丁 **0/2**。P1 首阶段在相同输入上初拆、重拆均为 0 张卡。P2 两个阶段各放行 1 张卡，两张都完成实施，第一阶段获接受；第二阶段一次集成返工后的候选通过公开语法检查，Terra 复审仍记录 Decimal 约束问题。两题都未触发叶卡拒审后的修订。两题合计 Claude 9,998,814 tokens、Codex 1,395,972 tokens，均含缓存。原 12 道题的三组对照单独统计。修后两题报告及官方原始判分[^run-41] · 可复算结果[^run-42]

#### P1 拆卡修复的离线回归

新拆卡模板 `planning-draft-v7` 在冻结的输出 schema、发给 Codex 和 Claude 的 schema 中均声明 `cards.minItems = 1`。宿主独立校验返回结果。首次返回空数组时，同一阶段最多重拆一次。重拆提示引用上一轮宿主验证给出的原文和尝试编号，反馈文件与该次派发前的事件历史一起做哈希校验。第二次再返回空数组就停止。[模板与输出 schema](../src/multi_agent/cli/planning_prompt.py) · [反馈绑定](../src/multi_agent/cli/planning_context.py)

用上轮原始回执离线验证，P1 两次空数组在 v7 下均被 schema 和宿主拒绝；P2 前两阶段的两份真实单卡在各自原规则和基线上均通过。另用临时 Git 仓库和离线 CLI 传输回放连续两次空卡、首次单卡、空卡后改交单卡三种情况。单卡内容仅重绑临时仓的基线。测试检查了实际发给拆卡器的第二次提示、第三次 resume 不产生派发，以及单卡进入独立审卡的结果。14 份用于比对的历史文件在核验前后 SHA-256 均相同。本轮没有调用付费模型；P1 能否在只读的 `baseline-ledger` 阶段生成合规实施卡，仍待实测。冻结回执核对[^run-43] · [正常入口回归](../tests/unit/test_frozen_split_recovery.py) · 三组实际派发参数[^run-44] · 测试回执[^run-45]

核心规划、schema、恢复及冻结回执回归共 336 项通过。扩展检查中有两例跨越了开发过程中 v7 提示措辞的更新，触发了冻结提示不一致校验；定稿后分别从干净的测试仓重跑，两例均通过。336 项测试回执[^run-46] · 两层委派依赖验收[^run-47] · 叶卡修订验收[^run-48]

#### P1 只读阶段的 v7 实机复测

复用同一冻结 Fable 计划与源码，Sol/high 首次真实拆卡返回 1 张 `T-0001`。卡要求在仓外写原阶段需要的扫描器，建议路径为 `../scratch/baseline_gap_scan.py`，并请求授权。宿主因写范围含 `..` 而拒绝。可执行卡 0 张，Opus 审卡 0 次，Sonnet 实施 0 次；真实结果非空，未触发重拆。Codex 含缓存 103,899 tokens，原生 38.54 秒，工作台 43.83 秒。该轮只验证了 v7 首次拆卡，空卡之后的反馈效果仍以既有离线回归为证。定向实机报告[^run-49] · 逐调用原生审计[^run-50]

#### P1 阶段专属仓外目录复测

在同一 `baseline-ledger` 重用原 Fable 计划、题面、已确认目标、规则和源码，基线为 `58599343af6b44445d28b1b3f6f927dbe9b223cf`。工作台首次领取阶段时创建并记录专属仓外目录。与上次对照，冻结拆卡输入只增加 `scratch_workspace_id`。本次首次拆卡使用专属模板 `planning-draft-scratch-v1`。Sol/high 返回 3 张使用具体相对文件名的卡，传输 schema 和宿主都接受，重拆 0 次。可投审 2 张，独审通过 1 张。登记和冻结输入[^run-51] · 首次原生回执[^run-52] · 完整卡、绑定和校验[^run-53]

| 卡 | 申请的仓外产物 | 首次独立审卡结果 |
|---|---|---|
| T-0001 | `baseline-public.log`、`baseline-environment.md` | Opus/high 判 `ready`。保存基线公开检查、模块导入及环境观察，符合只读阶段。 |
| T-0002 | `scan_baseline.py`、`baseline-scan.json` | Opus/high 判 `needs_revision`。卡要求定位仍存的 `ensure_directory` 调用，但冻结的 `setuptools/command/install_egg_info.py` 中该名字出现 0 次。 |
| T-0003 | `gap-ledger.md`、`baseline-stage-report.md` | 依赖前两张的实际产物，只读投审试验停在领取前。 |

三个原生调用均有终态。首次对两张卡投审时，复测脚本同时传入了互斥的 `--review-only` 和 `--implementation-template`，CLI 分别以代码 2 退出，当时 Opus 收到 0 次请求。沿用原阶段、原卡和原库，去掉实施模板参数后完成两次首次独审，保留两次错误回执。工作台从首次调用到最后审卡共 **275.25 秒**，包含初次脚本终态到恢复首个命令的 **52.66 秒**。从批次登记到最后审卡为 **1,007.38 秒**。叶卡 Sonnet/high 投影 2 份，实施、修订、Git 候选和官方判题均为 0。运行后仓外目录为空，原仓干净。审核恢复记录[^run-54] · 同阶段终态[^run-55]

| 原生调用 | 新输入 | 缓存读 | 缓存写 | 输出 | 含缓存总 tokens | 原生秒 | 工作台命令秒 | 客户端估价 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Sol/high 拆卡 | 37,695 | 269,184 | 0 | 3,699 | 310,578 | 88.83 | 93.87 | 未回报 |
| Opus/high 审 T-0001 | 44 | 711,293 | 77,708 | 7,867 | 796,912 | 77.97 | 82.18 | $0.921439 |
| Opus/high 审 T-0002 | 18 | 351,477 | 71,773 | 4,449 | 427,717 | 41.81 | 45.76 | $0.733531 |

新用量分别为 Codex **310,578 tokens** 和 Claude **1,224,629 tokens**。Claude 两次客户端估价合计 **$1.654970**。冻结的 Fable 规划成本未重复计入，两家的实际账单未知。原生请求发送的档位均为 high，实际推理档位未另报。逐次原生输入、响应和计量[^run-56]

离线从 CLI 和 HTTP 验证阶段分配与恢复、普通卡拒绝 `../` 和绝对路径、冻结 P1 空卡重拆一次、P2 合法单卡审查及旧记录回放。使用离线模型替身并真实写入仓外，扫描脚本尝试修改冻结源码、活动仓库和仓外标记，三次均被系统拒绝。后继卡收到了核验过的上游产物字节，改动上游文件后读回失败。宿主和历史回归 333 项、专项回归 16 项、前端 154 项分别通过，套件间有重复用例。静态检查通过。专项测试[^run-57] · 宿主与历史测试[^run-58] · 前端测试[^run-59]

本次实证推进到了可领取卡的独立审查。T-0002 的下游执行还需要把解释器、扫描输出和命名产物绑定起来。冻结执行器以工作台 Python 运行可选扫描器，把输出归入检查回执。命名产物来自模型提交的文件内容。该版本不能证明 `baseline-scan.json` 是由卡规定的 public interpreter 运行扫描器生成。T-0001 的 `ready` 也只表示卡通过审查，基线观测并未实机执行。冻结执行器[^run-60] · 扫描器运行口径[^run-61]

#### P1 首阶段的三张卡实施与独立验收

沿用原阶段、冻结 Fable 计划、三张卡及原审批历史。工作台将公用解释器、命令参数、运行时及输出文件名绑定到已审卡和冻结规则。模型提交扫描脚本，工作台在只读源码上运行它，保存命令、退出码、stdout 和 stderr，核验 JSON 后将成功运行的 stdout 原字节发布到阶段专属仓外目录。离线回归覆盖同名文件冒充、运行失败、非法 JSON 和旧卡读回。[执行合同](../src/multi_agent/cli/scratch_contract.py) · [执行回归](../tests/unit/test_scratch_execution.py) · 冻结与输入谱系[^run-62]

| 卡 | 实机交付与独立验收 |
|---|---|
| T-0001 | 沿用原 Opus 审批，Sonnet/high 实施。冻结公开测试实跑 4 项全过，18 项环境观测有宿主回执。独立复查 9 个目标模块，重现相同的 7 次成功和 2 次导入失败。 |
| T-0002 | Sol/high 按原拒审意见修订一次，Opus/high 复审通过，Sonnet/high 交付扫描脚本。宿主用冻结公开 Python 生成 247,751 字节的 JSON，独立重跑 SHA-256 相同。对照 Git 基线核实 133 个适用文件、37 个文件内的 96 段空行。 |
| T-0003 | 前两卡产物就绪后，Opus/high 审卡通过，Sonnet/high 交付台账和阶段报告。原生工具记录对 4 份上游文件均有成功读取，对大 JSON 有分段读取和搜索。254 条扫描记录逐条可定位到台账，85 个缺口条目及 5 个其他处置条目均列有归属与状态。 |

台账的**内容验收部分通过**。冻结源码中 `_write_stub_file` 和 `ConfigDiscovery.__call__` 都已有实现，G-031 与 G-050 却将其列为缺失。逐条展开后 241 条告警归入缺口，13 条归入其他处置，台账写成 249 条归入缺口。扫描器对 97 条 self-call 告警给出 65 条低置信和 32 条高置信，阶段报告写成全部低置信。阶段详情读回三卡均为 `completed` 且 `scratch_verified=true`，冻结源码和 Git 基线干净，阶段仍无集成候选或正式接受记录。这次定向执行止于首阶段，整题分数沿用上次正式判题。T1/T2 独立复跑[^run-63] · T3 读取回执[^run-64] · 逐条映射与归属[^run-65] · 源码语义抽核[^run-66] · 阶段终态[^run-67]

| 用量范围 | 实际调用 | Codex tokens（含缓存） | Claude tokens（含缓存） | Claude CLI 估价 | 工作台耗时 |
|---|---:|---:|---:|---:|---:|
| 本次修订、审卡与实施 | 6 | 133,557 | 4,041,485 | $4.352029 | 1,250.40 秒 |
| 含上次原拆卡与两次初审 | 9 | 444,135 | 5,266,114 | $6.006999 | 两段运行合计 1,525.65 秒 |

两段工作台运行相隔 2,647.62 秒，含跨轮开发与准备。从上轮首次调用至本轮最后终态连续 4,173.28 秒。本轮各角色实发 high，提供方未单列实际推理档位。Codex 费用与实际账单未知。复用的 Fable 规划未重复计量。逐角色用量、原生回执与交付文件[^run-68] · 跨轮计量明细[^run-69]

#### P1 T-0003 交付复核与同卡定向修订

沿用 `baseline-ledger` 原阶段、基线、Opus 审过的 T-0003、原两份交付，以及 T-0001/T-0002 的四个封存产物。新增的本地 `project stage review-delivery` 从冻结扫描 ID 逐项计算归类、归属与置信度，对照 Python 源码核对指定作用域的绑定，并从实际交付目录打开四条上游链接验 SHA-256。用同一版命令检查前后两份交付。旧 Markdown 的结构化索引由独立核查从原文提取，绑定两份原件哈希；新索引由模型交付。只派发一次原执行者 Sonnet 5.5/high，工作台把其两处整文件替换发布在独立目录。原批次 10,047 个目录项逐项复核一致。[可复用入口](workbench.md#review-and-revise-a-delivered-scratch-ledger) · 本轮预登记[^run-70] · 首次原生回执[^run-71]

| 同卡检查 | 原交付 | 修订交付 |
|---|---|---|
| 唯一扫描 ID 映射 | 254/254，逐项实际为 241 条确认、13 条现状 | 254/254，198 条确认、43 条待查、13 条现状 |
| 宿主本地复核 | 13 个问题，0.336 秒 | 0 个问题，0.701 秒 |
| 发布目录内可打开且哈希相符的上游链接 | 0/4 | 4/4 |
| 格式工具提交 / 同会话格式重试 | 2 / 1 | 1 / 0 |
| Sonnet 含缓存 tokens / 客户端估价 | 3,114,258 / $2.1784765 | 6,705,429 / $3.4013978 |
| 实施工作台墙钟 | 738.28 秒 | 1,056.73 秒 |

G-031 的 `_write_stub_file` 和 G-050 的 `ConfigDiscovery.__call__` 均已标为现存。G-041 区分了未绑定的 `_set_config`、现存的对应表和不可确认内容的空行段。旧件的其他推断也有修正，例如 G-065 纠正了 `ensure_relative` 的实际定义文件。四份上游文件可从修订报告直接打开。原台账[^run-72] · 修订台账[^run-73] · 修订阶段报告[^run-74] · 逐扫描 ID 前后差异[^run-75]

**独立内容验收仍为部分通过。** G-041 未给出 `_license` 和 `_people` 在表中的实际引用，机器索引只列了 `_set_config`。接口 9 的 `initialize_options` 仍指向 93–101，与冻结计划不符。G-027 漏掉冻结测试中明确导入并调用的 `get_abi3_suffix`，并把只出现两次赋值、从未读取的 `libtype` 写成已使用。G-036 删去了公开测试导入、调用的三个配置 API。六行归属（含新增 G-086）与冻结项目分工冲突，涉及 12 条已有扫描记录。G-071 正确区分了同名 overload 声明、缺失的可执行实现和另一文件里未绑定的调用名。轻量复核能检查每个 ID 有合法 owner 和每个列出的限定名有对应源码证据，归属是否符合项目分工、正文是否遗漏关键符号仍需独立审查。当前交付不宜直接用作后续自动派工依据。冻结版检查输出[^run-76] · 95 行台账独立验收[^run-77]

本轮只新增一次 Sonnet 修订。两次 T3 实施合计 Claude **9,819,687 tokens**，客户端估价 **$5.5798743**。从首阶段拆卡起累计 Codex **444,135 tokens**、Claude **11,971,543 tokens**。用量包含缓存。以上费用是 Claude CLI 估价，实际账单未知。测试、复核与修订均止于首阶段，整题官方成绩沿用原有批次。原生计量与时钟[^run-78] · 51 项离线回归[^run-79]

独立修后全文复核用时 **207.04 秒**。针对“删去声明也能通过”的观察，在产物封存后给本地检查增加可选的 `required_claims`。附加检查用同一份 164 个源码主题核对两版，包括旧件 163 种唯一的文件与限定名组合，以及冻结测试明示的 `get_abi3_suffix`。旧件有 163/164 项显式处置，修订件有 130/164 项；缺项可据实标为待查。这个数衡量显式覆盖，遗漏是否影响派工由源码与计划核查判定。两次附加检查合计约 0.81 秒，无模型费用。附加检查与完整缺项[^run-80] · 独立复核时钟[^run-81]

#### 2026-12-02 · P1 T-0003 的六处职责与三个配置 API

以 12 月 1 日已封存的 Sonnet 首修为父版本，同一 `baseline-ledger`、卡、基线和 T1/T2 的四份依赖。工作台新增从父修订读取并回放局部行编辑的入口。增强复核逐项读取冻结计划的交付物、台账人读表头、结构化登记和阶段报告。对测试涉及的缺失 API，它核对目标模块作用域、公开测试实际从该模块导入的名称、调用现场，以及人读正文和结构化登记中的处置。[工作台用法](workbench.md#review-and-revise-a-delivered-scratch-ledger) · 九项预登记[^run-82] · 冻结计划与测试依据[^run-83]

| 同口径检查 | 上一版首修 | 本次局部修订 |
|---|---:|---:|
| 冻结计划明确的六行负责人 | 0/6 | 6/6 |
| G-036 三个缺失 API、测试调用及双处登记 | 0/3 | 3/3 |
| 有唯一主记录的冻结扫描 ID | 254/254 | 254/254 |
| 报告原位能打开且与封存字节一致的依赖链接 | 4/4 | 4/4 |
| Sonnet/high 含缓存 tokens | 6,705,429 | 131,123 |
| Sonnet 实施工作台墙钟 | 1,056.73 秒 | 56.37 秒 |
| CLI 估价（美元） | 3.401398 | 0.222173 |
| 在本批次运行增强复核的耗时 | 0.698 秒 | 0.966 秒 |

G-011、G-012、G-019、G-020、G-086 已归 `distutils-core`，G-048 已归 `setuptools-support`。G-086 没有对应的扫描 finding，仍须按冻结计划分工。G-036 在模块顶层补记 `expand_configuration`、`read_configuration`、`validate` 的缺失。冻结公开测试从目标模块导入这三个名称，在第 117、119、236 行分别直接调用，本次核对的是测试源码。独立回放了 13 处台账和 1 处报告行编辑；6 个移动的台账行内容逐字相同，恰有 12 个扫描 ID 更新了负责人。在 95 个台账条目中，六行移动归属，一行补充 API 证据，其余 88 行内容保留。九项接口索引逐字保留，未实际派工。增强复核前[^run-84] · 增强复核后[^run-85] · 新台账[^run-86] · 新阶段报告及依赖链接[^run-87]

**九个目标全部通过，前后两版整份 T-0003 均不放行下游。** 将同样的九项检查与上轮 164 个必核源码主题合并，正常工作台入口对两版均以 1 退出。显式处置从 130/164 增至 133/164，新补回的三项都得到覆盖。例如 G-022 仍漏列 `install_headers.finalize_options` 和 `run`，接口 9 的 `initialize_options` 仍指向 93–101，与冻结计划不符。新报告的笼统 ready 句沿用父版本，不能取代整份内容验收。正式只调用一次 Sonnet/high，结构化格式重试 0 次，新增 Codex 用量 0。两轮修订合计 Claude 6,836,552 tokens。131,123 tokens 包含新输入 14、缓存读 88,912、缓存写 34,786、输出 7,411。实际账单和提供方另报的实际档位未知。本次只改九个已定位目标，任务范围比上轮整份审查更窄；不能据此推算其他任务的节省比例。原生调用、成本和两份产物的局部回放[^run-88] · 39 项兼容回归[^run-89]

交付后独立实审约 84.05 秒，核对了计划、公开测试及 14 条原生行编辑；增强复核与附加的完整门槛均在本地运行，没有产生新的模型用量。完整门槛及两次检查耗时[^run-90] · 独立终审[^run-91] · 逐字节编辑回放[^run-92]

#### 2026-12-02 · P1 T-0003 完整台账的下游放行验收

**最终台账可以交给冻结计划指定的下游阶段拆卡和实施。** 本轮只修订 T-0003 的台账和阶段报告。基线沿用 `58599343af6b44445d28b1b3f6f927dbe9b223cf`，T1/T2 的四份产物逐字节核对通过。下游派工数为 0，未产生新的 Git 集成或整题官方分数。最终台账[^run-93] · 最终报告和四份可打开的依赖[^run-94] · 原件与源码完整性[^run-95]

| 同口径验收 | 上轮父件 | 本轮首次交付 | 本轮最终交付 |
|---|---:|---:|---:|
| 有明确处置的必核源码主题 | 133/164 | 164/164 | 164/164 |
| 唯一映射的冻结扫描 ID | 254/254 | 254/254 | 254/254 |
| 上轮六项归属与三项公开 API | 9/9 | 9/9 | 9/9 |
| 附加的 `get_abi3_suffix` 缺失、测试调用与登记检查 | 未通过 | 通过 | 通过 |
| 整份台账与报告能否指导下游派工 | 否 | 否 | **是** |

31 个补入的限定名中，17 个有恢复依据，4 个在指定作用域直接存在，10 个涉及继承、委托、动态属性或历史位置，已写明证据、负责人和核查动作。最终独立核对了全部 95 条派工记录、9 个接口、11 个与缺失模块绑定有关的公开导入项，以及 254 个扫描 ID 的归属和处置。扫描 ID 中 198 个确认、13 个现有行为可解释、43 个待查。待查项保留了负责人和验证办法。I9 已区分 `run` 的计划位置 93–101、初始化与收尾的计划范围 159–223，以及源码可见的空白 158–223。公开测试的 import/call 证据来自冻结源码，本轮只运行工作台回归与台账复核。31 项逐项源码依据[^run-96] · 最终同口径工作台检查[^run-97] · 11 项供给端核对[^run-98]

首次交付已通过工作台计数检查，仍有四处会影响派工或证据解读。最终版明确把 `distutils.util.is_mingw` 的公开绑定交给 `distutils-core` 恢复，G-072 保留单独的调用方责任。G-071 区分 `sysconfig` 只有 overload、缺可执行实现，与 `build_ext.py:37` 的本地名字未绑定。报告分别解释扫描 finding 的处置与限定名的词法状态，并把冻结计划要求的本地 override 列为已确定的工作。最终版相对首次交付只改台账三处和报告三处。首次独立验收[^run-99] · 首次验收的补充发现[^run-100] · 最终局部编辑边界[^run-101]

| 本轮 Sonnet 5.5/high 真实会话 | 含缓存 tokens | CLI 墙钟 | CLI 估价（美元） |
|---|---:|---:|---:|
| 首次补全，产出两份文件，整件待修 | 297,348 | 367.20 秒 | 0.7745702 |
| 首次续修，提交 `revision-excerpts.md` 的 `[0,0]` 空编辑，宿主拒收 | 46,855 | 22.47 秒 | 0.0555737 |
| 从首次交付续修六处，整件放行 | 36,253 | 30.98 秒 | 0.0682203 |
| **新增合计** | **380,456** | **420.64 秒** | **0.8983642** |

三次 CLI 会话的原生耗时合计 407.27 秒，各会话内格式重试均为 0。用量包括新输入 32、缓存读 249,522、缓存写 72,612、输出 58,290；新增 Codex 模型调用为 0。自首阶段拆卡累计 Claude 12,483,122 tokens、Codex 444,135 tokens。客户端请求及实发参数均为 `high`，提供方另报的实际档位与账单未知。40 个工作台兼容回归通过。以上仅覆盖此冻结交付的派工可用性，待恢复代码的运行行为留待后续实施测试。三次原生用量与时钟[^run-102] · 40 项回归[^run-103] · 完整放行记录[^run-104]

从本轮首个实施 CLI 启动至最终独立签核，连续墙钟为 **963.67 秒（16 分 03.67 秒）**，含两次派发间隔、宿主检查与内容复核。最终候选的独立内容复核用了 63.65 秒。父件、首次交付和最终交付的同一套工作台检查分别用了 1.06、1.34、1.67 秒，这些时段与连续墙钟有重叠。最终独立签核及检查边界[^run-105] · 封存文件与 SHA-256 清单[^run-106]

### P1 与 P2 工程续作

2026-12-02 的工程续作从两道已见题的冻结输入、历史审查意见及已接受交付继续，按阶段接受累计候选。此前两道限时题的历史成绩为 0/2，正式十二题三组的结果继续按原时限单列。本批用量含首次失败、追加修订和复审。[执行计划](workflow-overnight-completion-plan.md) · 续作登记[^run-107] · 分批状态与官方回执[^run-108]

P2 于 03:12 UTC 获得官方解决回执。七个生产文件形成 63,014 字节补丁，最终 SHA 为 `69b578634ded0dbeb6a73d7705efbc09a71cecac`。全部 26 项待修测试转绿，全部 141 项原通过测试保持通过。整题公开回归另有 2,966 项通过、40 项跳过、18 项预期失败。新增工作台墙钟为 85 分 51 秒，官方评分另用 31.735 秒。新增 Codex 原生用量为 4,946,557 tokens，Claude 已上报 12,799,515 tokens，均含缓存；另有一次 Claude 本地包装器在调用原生模型前拒绝工作目录。P2 过程及用量[^run-109] · 官方成绩[^run-110]

P1 的核心阶段于 02:59 UTC 接受 `c95b8a7c`，编译器阶段于 04:21 UTC 接受 `112fed23`。对六份累计编译器候选按同一组用例复测，23 个有明确判据的检查依次通过 13、14、17、19、22、23 项。第 24 项观测到构建期 C++ 共享链接器带单独的 `rpath` 时，运行时 `CXX` 替换驱动且保留该标志。冻结材料未记录这项配置的设定来源，无法据此指派缺陷。Terra 的实际复审请求收到含该项的完整 19 行摘要，随后在同一 SHA 上签核。历史拒审、注册 smoke 和当时尚未测量的用例均已保留。六份候选的同表复验[^run-111] · 实际送审逐行核对[^run-112] · 编译器阶段接受[^run-113]


#### 两份正式判分与投入

两题的最终补丁均在干净的原始基线上应用，第一次官方判分均为 `resolved=true`、`pass_rate=1.0`。P1 的最终候选 `82561731d3d86a53ad03fb49d2d5565da7a0ee68` 涉及 42 个生产文件，补丁 186,570 字节，30/30 项待修测试与 150/150 项原通过测试全部通过。P2 的最终候选为 `69b578634ded0dbeb6a73d7705efbc09a71cecac`，相应结果为 26/26 与 141/141。两题均无官方回归，判分分别耗时 34.504 与 31.735 秒。两题官方判分与原始报告索引[^run-114]

P1 和 P2 从本题第一个新工作台命令至最终接受分别用了 8 小时 27 分 18 秒和 1 小时 25 分 51 秒。两题并行，从最早新命令至最后一份判分回执共 8 小时 51 分 54 秒。新增 Codex 15,705,102、Claude 125,884,867 tokens，均含缓存。Claude CLI 合计估价 119.13 美元，订阅实付额未知。逐题与累计投入[^run-115] · 机器可读结果[^run-116]

P1 在最终 SHA 上通过六类真实 wheel 场景，fresh distutils 与 setuptools 子类的 21 个默认字段分别通过，wheel 压缩表保持基线字节。独立审查和实测推动了安装器复制选项、目录链接排除的连续修正。P1 原公开广测 31 个模块中仍有 21 个非零，相关环境、复验和未执行节点逐项保留。结果支持这两次借助历史证据、允许返工的工程交付；原限时试验的 0/2 和十二题成绩按原口径保留。最终广测逐模块证据[^run-117]


### 两道未见题的 W/S/O 限时盲测（2026-12-02）

Sphinx Intersphinx 与 SymPy Puiseux 两题均从官方 black-box 初始树开始，每题每组一次，六臂均有原生派发和独立官方判分。每臂限时 3600 秒，按 APFS 发布交付回执的可核验时间封存。选题依公开元数据事前排序，并排除了此前接触的实例、仓库或同一变更的近重复。运行版包含未提交的产品及驱动修订，事前完成了只读阶段交付、阶段间返工、截止边界和隔离验证。选题登记[^run-118] · 六臂协议[^run-119] · 软件和环境封存[^run-120]

| 题目 | 完整工作流 W | 单独 Sol | 单独 Opus |
|---|---|---|---|
| Sphinx 跨文档引用 | 无整题交付，官方未解 | 22/28 个目标测试通过，未解 | 28/28，已解 |
| SymPy Puiseux 级数环 | 无整题交付，官方未解 | 12/12，已解 | 12/12，已解 |

四份非空补丁均可应用，官方保留测试分别为 Sphinx 28/28、SymPy 32/32，无回归。W 两份空补丁的官方通过率为 0，未执行测试节点。三组共计 34 个有终值的原生会话，Codex 5,393,313、Claude 16,071,675 tokens，均含缓存。两题每组仅一次。公开环境缺少依赖，六臂按预登记使用 200 模块语法检查，行为差异以官方判分为准。逐臂补丁、原始判分、时钟与用量[^run-121] · 重新导出及纯官方基线应用核验[^run-122]

W 在两题分别接受了前 2/5 和 1/3 个阶段。阻断项均在当前责任卡可写范围内，Sonnet 一次正式返工后 Terra 仍拒绝，两题都没有可接单的上游责任卡。W 在 34 分 48 秒、27 分 38 秒提前结束。同样的停止机制在两种任务中都出现了；中间候选的功能通过率未知。两道题不足以判断三个方案在其他任务上的胜率。B01 审查与所有权[^run-123] · B02 审查与所有权[^run-124]


### W 从 B01、B02 拒审阶段续跑（2026-12-02 补测）

工作台能把有明确归属的独立复审意见交回原实施者，沿用原卡、模型、权限和累计候选。宿主先在被拒的 SHA 上重现行为问题，再在新 SHA 上运行同一组测试，把观察结果送入独立复审。审核返回 ready 时，仍须通过宿主行为检查才能接受。归档卡恢复会保留原先受审的合同；复审发现原合同需要澄清时，原拆卡者可在原写范围内补充约定，再由独立席审卡。当前工作树的 50 项相关自测全部通过，158 个产品源文件通过类型检查。产品回归[^run-125] · 类型检查[^run-126]

| 补测 | 受理阶段 | 官方目标用例 | 官方保留用例 | 官方结论 | 补测耗时 / 判分 |
|---|---:|---:|---:|---|---:|
| B01 Sphinx 跨文档引用 | 5/5 | 27/28 | 28/28 | 已应用，未解，96.43% | 49分16秒 / 29.59秒 |
| B02 SymPy Puiseux 级数环 | 3/3 | 12/12 | 32/32 | 已应用，已解，100% | 44分19秒 / 29.76秒 |

B01 按原题和冻结卡核对并更正了对旧缓存互相矛盾的期望。原 Sonnet 修复后，同一组行为检查从 37/44 变为 44/44；最终 JavaScript 域引用的官方用例 `test_missing_reference_jsdomain` 仍失败。B02 的表示阶段从 28/36 变为 36/36；最后阶段由同一责任人修复公开算术用例，两个数值后端各通过 37 项，各有 1 项由仓库默认配置取消选择。两个最终补丁均在各自干净的官方基线上应用，均无官方回归。B01 官方判分与补丁绑定[^run-127] · B02 官方判分与补丁绑定[^run-128]

本轮分别从原 W 已接受 2 个和 1 个阶段的检查点继续，补测各自另有 3600 秒，模型、测试、返工、独审和运行中的恢复均占用该时钟。B01 与 B02 加上原 W 的活动时间分别为 84分04秒和 71分58秒。38 次新增原生请求合计 Codex 2,960,788、Claude 11,548,526 tokens，均含缓存。原盲测 W 仍为 0/2，单独 Sol 与 Opus 沿用原判分。逐题用量、时钟、补丁与回执[^run-129]

B02 的历史查询曾触发旧 SQLite 库从 v21 到 v23 的自动迁移。核对确认 189 条原业务记录、11 份冻结文件以及原始官方判分均一致。限定搜索未找到迁移前数据库文件的逐字节副本。项目和阶段的查询入口现以只读模式打开历史库。迁移对账[^run-130] · 旧库精确副本核查[^run-131]


### B01 JavaScript 域短引用的定向补测

上轮 B01 完整候选 `bce2e288` 在官方目标用例中通过 27/28，保留用例 28/28。本轮通过公开 Sphinx 构建复现了模块与对象作用域下的短引用：5 项应产生链接但没有 URI，5 项对照通过。原卡缺少 JavaScript 短名示例；上次 44 项缓存与 200 模块语法检查没有执行这些解析行为，独审记录了这一缺口仍予签收。旧卡、测试与审核逐项对账[^run-132]

问题交回原 `reference-resolution / T-0001`。原 Sonnet/high 在 `sphinx/ext/intersphinx/_resolve.py` 增加 JavaScript 限定名回退，10 项公开用例全部通过，原缓存 44/44，Terra/high 在同一提交上独立复审并通过。官方重新评定 `4fb3a9ff2723acd4af73b32c4946db2de10069bc` 为 **resolved=true，目标 28/28、保留 28/28、零回归**。本轮新增 Codex 366,253、Claude 1,129,792 tokens，含缓存。此前盲测、上轮 W 补测、B02 和两组单模型成绩按各自原记录保留。独立补测报告、增量补丁与原始判分[^run-133]


### B01 旧阶段候选的首次验收回放

阶段 `reference-resolution / T-0001` 当时签收的是 `a353e588`，整题后来交付的是 `bce2e288`。在原阶段提交上，重放原公开命令仍解析 200 个模块，44 项缓存观测与当时逐项一致。原 Terra 意见为 ready。现行工作台将原卡 13 条完整条件均标为未验证，拒绝签收。第 13 条中的公开命令退出码有独立回执，模块导入仍缺单独证据。冻结合同与签收绑定[^run-134] · 仅使用历史证据的逐条结论[^run-135]

新会话中的 Sonnet/high 仅凭原题、原卡和公开源码选出 49 个观测。在同一阶段提交上，47 项符合预期，2 个整站场景因后续阶段尚未提供初始化函数而未到达测点。Terra/high 独立核实第 3、4、7、11 条完整，其他 9 条部分覆盖。总体代码意见为 ready，未报告具体缺陷；逐条结论阻止了阶段签收。这次盲选没有识别此前补测中的 JavaScript 短名问题。首次回放、真实用量和限制[^run-136] · 实际复审输入[^run-137] · 原生结论[^run-138]

补证在相同阶段 SHA 上进行。中性选测会话只额外收到首次复审九条缺口的原文。54 个新增观测中 52 项符合，两个整站场景仍在后续阶段的初始化处停止。Terra 逐条确认完整的条件从 4/13 增至 8/13；第 1、2、8、10 条的签署没有列齐全部已登记 ID，冻结规则仍只承认 4/13，阶段未获签收。两轮均未独立测到后来修复的 JavaScript 作用域短名。审后另用同一公开输入直接观察了节点状态、歧义日志、dispatcher 绑定和冷导入，这些事实单独留存。两轮新增 Claude 903,358、Codex 408,556 tokens，均含缓存。110 个不同的定向回归全部通过。完整对照与审后核查[^run-139] · 补审及登记 ID 差异[^run-140]

签收规则随后修正了同一行为观测因登记两个 ID 而被重复要求签名的问题。宿主按原文子条件、同一份执行回执和实际观测确认重复，并保留所引用的代表 ID。用两次已封存的独审重算，首轮和补证后仍各确认第 3、4、7、11 条，阶段继续待验。第 1 条的 URI、标题、外部标记与子节点已有实测，Terra 和人工对照均确认覆盖完整；两轮使用不同 fixture，现有回执无法自动认定为同一次观测。第 2、8、10 条还包含不同输入、角色或调用入口。此次重算新增模型调用和官方评分均为零。最终汇总[^run-139] · 冻结签署重算[^run-141] · 第 1 条人工核对[^run-142]

[^run-1]: `workflow-formal-20261130/registration.json`
[^run-2]: `workflow-formal-20261130/report/comparison.md`
[^run-3]: `workflow-formal-20261130/report/comparison.json`
[^run-4]: `workflow-formal-20261130/report/arm-evidence-audit.json`
[^run-5]: `workflow-formal-20261130/report/dispatch-order.json`
[^run-6]: `workflow-formal-20261130/operations/claude-5h-F12/resumed.json`
[^run-7]: `workflow-formal-20261130/runs/F07/W/state/workbench-run/026-leaf.json`
[^run-8]: `workflow-formal-20261130/operations/proc-observations/F08-W-terminal.json`
[^run-9]: `workflow-formal-20261130/report/native-cost-audit.json`
[^run-10]: `workflow-formal-20261130/exports/physical-ledger.json`
[^run-11]: `workflow-formal-20261130/exports/verification.json`
[^run-12]: `workflow-formal-20261130/status.json`
[^run-13]: `workflow-formal-20261130/rehearsal/post-amendment-pytest.txt`
[^run-14]: `workflow-formal-20261130/trusted/registered-images.json`
[^run-15]: `workflow-formal-20261130/trusted/vm/mount-canary.json`
[^run-16]: `workflow-formal-20261130/trusted/self-check/no-answer-F01-1/result.json`
[^run-17]: `workflow-formal-20261130/rehearsal/W/F01-public-isolated/result.json`
[^run-18]: `workflow-formal-20261130/rehearsal/W/F01-public-isolated/negative.json`
[^run-19]: `workflow-formal-20261130/rehearsal/direct/f01-isolation.json`
[^run-20]: `workflow-formal-20261130/rehearsal/W/checks.json`
[^run-21]: `workflow-formal-20261130/rehearsal/recovery-1/result.json`
[^run-22]: `workflow-formal-20261130/rehearsal/grading-recovery/latest.json`
[^run-23]: `workflow-formal-20261130/trusted/preparation-index.json`
[^run-24]: `workflow-formal-20261130/manifests/logical.json`
[^run-25]: `workflow-formal-20261130/runs/F01/W/first-native-request.json`
[^run-26]: `workflow-formal-20261130/release.json`
[^run-27]: `workflow-formal-20261130/runs/F01/W/state/workbench-run/017-review.json`
[^run-28]: `workflow-formal-20261130/trusted/grading/formal-F01-W-1/score.json`
[^run-29]: `workflow-formal-20261130/trusted/grading/formal-F01-S-1/score.json`
[^run-30]: `workflow-formal-20261130/trusted/grading/formal-F01-O-1/score.json`
[^run-31]: `workflow-formal-20261130/runs/F05/W/state/workbench-run/003-plan.json`
[^run-32]: `workflow-formal-20261130/operations/claude-5h-F05/started.json`
[^run-33]: `workflow-formal-20261130/operations/quota-routing-20261201/policy.json`
[^run-34]: `workflow-formal-20261130/operations/quota-routing-20261201/self-check.json`
[^run-35]: `workflow-formal-20261130/operations/quota-routing-20261201/decisions`
[^run-36]: `workflow-formal-20261130/runs/F06/O/first-native-request.json`
[^run-37]: `workflow-formal-20261130/runs/F09/O/terminal.json`
[^run-38]: `workflow-formal-20261130/operations/auth-recovery-F09/release.json`
[^run-39]: `workflow-formal-20261130/operations/claude-5h-F12/confirmed.json`
[^run-40]: `workflow-formal-20261130/trusted/vm/finished.json`
[^run-41]: `workflow-repaired-20261201/report/summary.md`
[^run-42]: `workflow-repaired-20261201/report/results.json`
[^run-43]: `workflow-split-recovery-offline-20261201/frozen-archive.json`
[^run-44]: `workflow-split-recovery-offline-20261201/offline-cli-wire.json`
[^run-45]: `workflow-split-recovery-offline-20261201/cli-regression.xml`
[^run-46]: `workflow-split-recovery-offline-20261201/planning-regression.xml`
[^run-47]: `workflow-split-recovery-offline-20261201/dependency-refreeze.xml`
[^run-48]: `workflow-split-recovery-offline-20261201/leaf-revision.xml`
[^run-49]: `p1-v7-live-20261201/summary.md`
[^run-50]: `p1-v7-live-20261201/audit-native.json`
[^run-51]: `p1-stage-contract-live-20261201/registration.json`
[^run-52]: `p1-stage-contract-live-20261201/first-native-request.json`
[^run-53]: `p1-stage-contract-live-20261201/verified-result.json`
[^run-54]: `p1-stage-contract-live-20261201/operations/review-recovery/reason.json`
[^run-55]: `p1-stage-contract-live-20261201/terminal-with-reviews.json`
[^run-56]: `p1-stage-contract-live-20261201/audit-native.json`
[^run-57]: `p1-stage-contract-live-20261201/offline/scratch-and-frozen.xml`
[^run-58]: `p1-stage-contract-live-20261201/offline/host-and-history.xml`
[^run-59]: `p1-stage-contract-live-20261201/offline/frontend-check.log`
[^run-60]: `p1-stage-contract-live-20261201/software/checkout/src/multi_agent/cli/scratch_execution.py`
[^run-61]: `p1-stage-contract-live-20261201/software/checkout/src/multi_agent/cli/scratch_checks.py`
[^run-62]: `p1-scratch-leaves-live-20261201/registration.json`
[^run-63]: `p1-scratch-leaves-live-20261201/independent/t1-t2.json`
[^run-64]: `p1-scratch-leaves-live-20261201/independent/t3-input-access.json`
[^run-65]: `p1-scratch-leaves-live-20261201/independent/t3-coverage.json`
[^run-66]: `p1-scratch-leaves-live-20261201/independent/t3-semantics.json`
[^run-67]: `p1-scratch-leaves-live-20261201/terminal.json`
[^run-68]: `p1-scratch-leaves-live-20261201/summary.md`
[^run-69]: `p1-scratch-leaves-live-20261201/independent/combined-metrics.json`
[^run-70]: `p1-t3-delivery-review-20261201/protocol.json`
[^run-71]: `p1-t3-delivery-review-20261201/first-native-request.json`
[^run-72]: `p1-scratch-leaves-live-20261201/state/workbench-run/product/stage-47aeda069cd34e958b9f940c73601666-scratch/leaf-519123fca24a4e82b506c1eec4da3528/files/gap-ledger.md`
[^run-73]: `p1-t3-delivery-review-20261201/state/revision/files/gap-ledger.md`
[^run-74]: `p1-t3-delivery-review-20261201/state/revision/files/baseline-stage-report.md`
[^run-75]: `p1-t3-delivery-review-20261201/product-review/comparison.json`
[^run-76]: `p1-t3-delivery-review-20261201/checks/after/stdout.json`
[^run-77]: `p1-t3-delivery-review-20261201/independent/after-summary.json`
[^run-78]: `p1-t3-delivery-review-20261201/native-audit.json`
[^run-79]: `p1-t3-delivery-review-20261201/product-review/regression.xml`
[^run-80]: `p1-t3-delivery-review-20261201/product-review/subject-coverage/summary.json`
[^run-81]: `p1-t3-delivery-review-20261201/independent/after-review-window.json`
[^run-82]: `p1-t3-targeted-20261202/protocol.json`
[^run-83]: `p1-t3-targeted-20261202/independent/target-evidence.json`
[^run-84]: `p1-t3-targeted-20261202/checks/before/stdout.json`
[^run-85]: `p1-t3-targeted-20261202/checks/after/stdout.json`
[^run-86]: `p1-t3-targeted-20261202/state/revision/files/gap-ledger.md`
[^run-87]: `p1-t3-targeted-20261202/state/revision/files/baseline-stage-report.md`
[^run-88]: `p1-t3-targeted-20261202/audit.json`
[^run-89]: `p1-t3-targeted-20261202/product-review/compatibility.xml`
[^run-90]: `p1-t3-targeted-20261202/product-review/full-comparison.json`
[^run-91]: `p1-t3-targeted-20261202/independent/targeted-result.json`
[^run-92]: `p1-t3-targeted-20261202/independent/native-local-diff.json`
[^run-93]: `p1-t3-complete-20261202/state/revision-03/files/gap-ledger.md`
[^run-94]: `p1-t3-complete-20261202/state/revision-03/files/baseline-stage-report.md`
[^run-95]: `p1-t3-complete-20261202/lineage/final-integrity.json`
[^run-96]: `p1-t3-complete-20261202/source-audit/31-source-facts.json`
[^run-97]: `p1-t3-complete-20261202/checks/03/timing.json`
[^run-98]: `p1-t3-complete-20261202/independent/r03-public-api-obligations.json`
[^run-99]: `p1-t3-complete-20261202/independent/r01-verdict.json`
[^run-100]: `p1-t3-complete-20261202/independent/r01-addendum.json`
[^run-101]: `p1-t3-complete-20261202/rounds/03/change-boundary.json`
[^run-102]: `p1-t3-complete-20261202/totals.json`
[^run-103]: `p1-t3-complete-20261202/controls/compatibility.xml`
[^run-104]: `p1-t3-complete-20261202/summary.md`
[^run-105]: `p1-t3-complete-20261202/independent/r03-verdict.json`
[^run-106]: `p1-t3-complete-20261202/closeout.json`
[^run-107]: `workflow-overnight-20261202/registration.json`
[^run-108]: `workflow-overnight-20261202/status.json`
[^run-109]: `workflow-overnight-20261202/cases/P2/summary.md`
[^run-110]: `workflow-overnight-20261202/grading/P2/verified.json`
[^run-111]: `workflow-overnight-20261202/preflight/p1-independent/compiler-linker-matrix/retrospective.md`
[^run-112]: `workflow-overnight-20261202/cases/P1/supplemental/compiler-contracts/evidence-review/independent-wire-check.json`
[^run-113]: `workflow-overnight-20261202/cases/P1/accepted/distutils-compilers.json`
[^run-114]: `workflow-overnight-20261202/preflight/official/final-grading.json`
[^run-115]: `workflow-overnight-20261202/summary.md`
[^run-116]: `workflow-overnight-20261202/closeout.json`
[^run-117]: `workflow-overnight-20261202/preflight/p1-independent/public-slice-classification/82561731d3d86a53ad03fb49d2d5565da7a0ee68.json`
[^run-118]: `workflow-blind-20261202/selection/manifest.json`
[^run-119]: `workflow-blind-20261202/registration.json`
[^run-120]: `workflow-blind-20261202/release.json`
[^run-121]: `workflow-blind-20261202/summary.md`
[^run-122]: `workflow-blind-20261202/trusted/preflight/audited-six-final.json`
[^run-123]: `workflow-blind-20261202/report/B01-W-diagnosis.md`
[^run-124]: `workflow-blind-20261202/report/B02-W-diagnosis.md`
[^run-125]: `workflow-w-rework-20261202/report/final-current-rework.xml`
[^run-126]: `workflow-w-rework-20261202/report/final-current-mypy.log`
[^run-127]: `workflow-w-rework-20261202/exports/B01/verified-score.json`
[^run-128]: `workflow-w-rework-20261202/exports/B02/verified-score.json`
[^run-129]: `workflow-w-rework-20261202/summary.md`
[^run-130]: `workflow-w-rework-20261202/report/supplement-independent-B02-archive-audit.json`
[^run-131]: `workflow-w-rework-20261202/report/b02-original-copy-search.md`
[^run-132]: `workflow-b01-js-repair-20261202/audit/diagnosis.md`
[^run-133]: `workflow-b01-js-repair-20261202/summary.md`
[^run-134]: `stage-verification-20261202/control/protocol.json`
[^run-135]: `stage-verification-20261202/host/final-policy/historical/reviewed-policy.json`
[^run-136]: `stage-verification-20261202/first-review.md`
[^run-137]: `stage-verification-20261202/state/independent/context/review-input.json`
[^run-138]: `stage-verification-20261202/host/review-native.json`
[^run-139]: `stage-verification-20261202/summary.md`
[^run-140]: `stage-verification-20261202/supplement/host/COMPARISON.json`
[^run-141]: `stage-verification-20261202/supplement/host/recomputed-comparison.json`
[^run-142]: `stage-verification-20261202/supplement/host/independent-observation-comparison.md`
