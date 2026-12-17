# 首次实施的派发层级与交接策略

## 默认工作台如何选择

未设置 `MULTI_AGENT_PROFILE` 时，工作台各角色的模型请求固定为 `codex`、`gpt-6.3-astra`、`ultra`。显式设置 `MULTI_AGENT_PROFILE=legacy-v1` 用于复现旧版多提供方实验。历史记录保留原值。新任务的规则需要符合当前配置，工作台不会自动改写冻结的请求。[模型策略](../src/multi_agent/core/model_policy.py) · [默认配置测试](../tests/unit/test_flagship_profile.py)

首次派发先校验实施者是否允许接手该卡，再决定交接格式。对普通卡和直接阶段，来源是冻结的草拟请求。对委派子卡，来源是拆卡请求。使用 `auto` 时，如果来源与实际选中的实施者均请求 Codex 的 `gpt-6.3-astra`，且没有可识别的上游型号冲突，选择 `implementation-handoff-v2`，理由为 `auto_astra_v2`。用户可以显式选 v1 或 v2，权限和层级检查仍然生效。普通重试沿用首次生效的版本，正式返工使用 `rework-managed-v1`。[选择器](../src/multi_agent/core/handoff_routing.py) · [工作台入口](workbench.md#choose-the-first-implementation-handoff)

排查一次交接时，分别核对界面允许的组合、派发时实际发出的请求和运行时回执。未上报的型号或推理档位保持未知。模板选择本身不能证明交付质量。下文 2026 年 11 月实验中的 Astra 对应 `gpt-6.2-astra`，未做当前 6.3 同型号交接的配对质量比较。

下文脚注列出运行方本地归档中的原始证据路径。

## 2026-11-30 的历史派发范围

当时由顶层 Fable、Astra 将实施任务交给中层 Sol 或 Opus。需要末层 Terra 或 Sonnet 编码时，由中层拆卡后交给末层。例如，Fable 负责项目、Opus 拆卡、Terra 实施。已确认由顶层草拟的卡，主选、仓库默认和备选都需要能识别实施者的层级。独立审卡和项目咨询各按自己的角色配置。

收紧层级后，当时的内置目录有 **19 个可派发组合**，包括 10 个普通单卡、4 个三层委派、4 个两层委派和 1 个直接阶段。6 格自动选 v2，13 格自动选 v1。普通 Opus → Sonnet 经两张独立卡复现。另五格按单卡结果暂定 v2。手动选择交接格式也遵守派发层级。[工作台入口](workbench.md#choose-the-first-implementation-handoff)

### 收紧层级后的 19 个组合

普通单卡使用冻结的草拟者，委派子卡使用该卡实际的拆卡者。下表仅纳入当时支持的路线，共有 20 对同卡实测、40 次实施。五个单卡暂定组合的两臂均达到质量标准，v2 更早结束，两个提供方各自的完整 token 用量也较低。两组合同内的缺陷在表内保留。以当时收紧后的规则重算历史派发，40 次可派实施的模板选择为 14 次 v2、26 次 v1。当时的层级与原始记录核验[^run-1] · 原生实测数据[^run-2]

| 卡来源 | 规划者 → 实施者 | 本卡选择 | 自动 | 证据及取舍 |
| --- | --- | --- | --- | --- |
| 普通单卡 | Fable → Sol[^run-3] | v2 | **v2**（单卡暂定） | 两版均首轮达标。v2 实施少 6,794 token，审核结束早 2.0 秒，Claude 全程也少用 28,091。 |
| 普通单卡 | Fable → Opus[^run-3] | v2 | **v1** | 质量相同。v2 少 7,975 个实施 token，快 7.5 秒，Codex 审核多用 2,169。 |
| 普通单卡 | Opus → Sol[^run-3] | v1（全程） | **v1** | v1 早约 17.8 秒完成，Claude 用量少 52,644。v2 的 Sol 实施少用 23,537 token。 |
| 普通单卡 | Opus → Opus[^run-3] | v2 | **v2**（单卡暂定） | 首轮均达标。v2 实施少 7,754 token，审核结束早 9.8 秒，两家的完整用量均下降。 |
| 普通单卡 | Opus → Terra[^run-3] | v2 | **v2**（单卡暂定） | v2 快约 4.1 秒，Terra 少 5,106 个实施 token，Claude 审核也少用 1,007。 |
| 普通单卡 | Opus → Sonnet[^run-4] | v2 | **v2**（双卡复现） | 两张独立普通卡对调顺序，均首轮达标。v2 的实施用量和两卡完成总耗时都下降。缓存估价与审核用量方向依卡而异。 |
| 普通单卡 | Sonnet → Sol[^run-3] | v1（全程） | **v1** | v1 早 18.1 秒结束审核，Claude 用量也较少。v2 节约 7,328 个实施 token。 |
| 普通单卡 | Sonnet → Opus[^run-3] | v2 | **v1** | v2 早 4.5 秒完成，实施少 7,830 token，Codex 审核多用 2,169。 |
| 普通单卡 | Sonnet → Terra[^run-3] | v2（时延） | **v1** | v2 的实施少 4,687 token，完成早 10.4 秒。Claude 审核多用 24,577，成本需按提供方看。 |
| 普通单卡 | Sonnet → Sonnet[^run-3] | v1（全程） | **v1** | 在质量相同的情况下，v1 早 1.0 秒结束，Codex 审核少用 14,488 token。v2 的实施少用 7,804 token。 |
| 三层委派 | Sol → Terra[^run-5] | v1 | **v1** | 历史收入卡的 v2 虽过注册检查，但直接传 Perl 字面量就报错，实施还多用 4,487 token。v1 经相同诊断通过。 |
| 三层委派 | Sol → Sonnet[^run-5] | v1（全程用量） | **v1** | 两版通过全部检查。v2 的实施仅少 72 token、快约 6.5 秒，Codex 审核却多用 50,148。 |
| 三层委派 | Opus → Terra[^run-5] | 两版均需修 | **v1** | 收入卡 v1 可精确处理大数，但直接传字面量会报错，也会改写调用方变量。v2 保留入参，却对 24 位金额失去精度。独立审核也分别识别出这些问题。 |
| 三层委派 | Opus → Sonnet[^run-5] | 两版均需修 | **v1** | 两版的支出合计都过注册和预登记检查，均被独立审核指出大整数精度问题，并经补测复现。v2 较快且实施用量较少。 |
| 两层委派 | Astra → Sol[^run-5] | v1 | **v1** | v1 首轮质量相同，快 10.8 秒，实施少 2,690 token。v2 的 Claude 总量略低。 |
| 两层委派 | Astra → Opus[^run-5] | v2 | **v2**（单卡暂定） | 质量相同。v2 的实施少 13,765 token，审核结束约早 4.6 秒，两家的完整用量也更低。 |
| 两层委派 | Fable → Sol[^run-5] | v2 | **v2**（单卡暂定） | 在两版均通过预登记及补充检查的前提下，v2 早约 29.8 秒结束，实施少 10,568 token，两家完整用量均下降，Claude 缓存列表估价却增加约 0.12 美元。 |
| 两层委派 | Fable → Opus[^run-5] | v2（实施用量） | **v1** | v2 的实施少 12,755 token，端到端相差不到 1 秒。Codex 全程用量略增，质量持平。 |
| 直接阶段 | Sol → Sol[^run-5] | v2（实施用量） | **v1** | v2 的 Sol 实施少 21,317 token。两版从实施到审核结束仅差约 0.06 秒，v2 的 Claude 审核多用 24,118。 |

六个已采用 v2 的组合还在同一张卡上用 Sol/Terra 的 ultra 或 Opus/Sonnet 的 max 做过配对。六组 v2 的实施 token 均较少，四组完成更快。当时继续沿用这六个自动 v2 组合，手动选择仍可覆盖。[最高档位实测与兼容补测](model-handoff-effort-trial.md)

## 历史实机验收

以下记录对应收紧层级前的实验目录。原始 21 格、44 次实施及账单口径包括后来移出支持范围的两格。收紧层级后保留上方 19 格。

<details>
<summary>展开原实验、逐臂用量与离线复核记录</summary>

2026-11-30，工作台首次派发的策略为 **6 个组合自动 v2、15 个组合自动 v1**。所有组合均可手选，全批偏好可由逐卡选择覆盖。普通 Opus 5.5 → Sonnet 5.5 已在两张独立普通卡上复现，另五个组合按用户决定暂用单卡证据升为 v2。[工作台用法](workbench.md#choose-the-first-implementation-handoff) · 可复算决定[^run-6]

| 采用依据 | 任务来源 | 自动 v2 的规划者 → 实施者 |
| --- | --- | --- |
| 两张独立卡复现 | 普通单卡 | Opus → Sonnet |
| 单卡暂定 | 普通单卡 | Fable → Sol，Opus → Opus，Opus → Terra |
| 单卡暂定 | 两层委派 | Astra → Opus，Fable → Sol |

普通 Opus → Sonnet 的两张产品卡互换顺序后，四个首候选均通过测试与独立审核，v2 分别少用 23.5% 和 18.8% 的实施 token，从实施启动到审核结束分别快 4.7 和 10.1 秒。五个暂定组合各有一对通过全部检查的同卡候选，v2 更早结束审核，且 Codex 和 Claude 各自含共享准备的总 token 均较少。其中两层 Fable → Sol 的 Claude 列表估价上升。单卡的收益尚待在独立任务上复现。[两次普通卡实测](handoff-live-trials.json) · 全部分提供方读数[^run-2]

在当时工作台六个内置模型预设及其角色约束下，全矩阵覆盖 12 种普通卡、4 种三层委派、4 种两层委派、1 种直接阶段。复用两格的 3 对历史实测，新跑其余 19 格的 38 次实施，合计 **22 次同卡配对、44 个实施臂**。按本卡观察，12 格偏向 v2，7 格偏向 v1，另 2 格两版均出现合同内缺陷。CLI 允许的其他自定义型号继续走保守的 v1。单格的时间与缓存读写会受任务、顺序和同机负载影响。预登记[^run-7] · 逐格决定与数据[^run-2]

## 哪些结果改变了判断

- **宿主核验属于交付。** 新跑普通 Fable → Terra 的 v2 修改了正确的文件，提交报告时将相同冻结任务哈希的第 16 位字母从 `c` 抄为 `d`。原生会话成功退出，宿主拒收，未生成候选，因而没有候选测试或独立代码审核。其 39,677 个实施 token 和 30.3 秒均计入失败臂。只读复核发现 v2 工作树中的文件与 v1 已验候选逐字节相同，复制到临时目录也通过 12+6 项。正式交付只有 v1 取得候选并完成独立审核。一个样本可判这次 v1 胜，尚不能估计任一版本的哈希出错率。宿主原始回执[^run-8] · 未接收工作树与冻结验证器复核[^run-9]
- **委派的代码质量取决于具体合同。** 历史 Sol → Terra 收入卡只有 v1 能用 Perl 字面量直接调用。新跑的 Opus → Terra 收入卡 v1 会改写调用方参数，v2 会算错 24 位整数。Opus → Sonnet 支出卡两版都丢大整数精度。四个新问题候选均通过注册和预登记执行检查，独立代码审核给出 `ready` 同时留下具体发现，对称补测复现了缺陷。两组的默认 v1 表示沿用当时的策略，两种模板各自的缺陷仍需按卡处理。项目卡质量及原生证据[^run-10]
- **缩短实施并不保证整个流程更便宜。** 新 19 对中有 18 对的 v2 实施 token 更少，其中含 1 个无候选臂。两臂都交付的 18 对中，v2 有 17 对实施用量更低，12 对更早完成审核。两层 Fable → Sol 的 v2 早 29.8 秒，两家的 token 均下降，Claude 含缓存列表估价却由 1.81626 增至 1.93301 美元。直接 Sol → Sol 少用 21,317 个实施 token，审核结束仅相差 0.06 秒。原始计量及时间[^run-2]

## 如何配对及计量

新 38 臂实际调用本地工作台正常 CLI 和真实提供方。冻结路由改动前工作台源码与 schema 的 157 个文件，各臂明确指定 v1 或 v2，独立会话、独立工作树、一臂一次实施。每对共享同一真实草拟、独立审卡及冻结后的任务和基线。工作区权限、实施者及档位、期限、测试命令与审核条件在对内一致。新路由再以只读方式重放全部 44 次真实调度，当时的策略有 14 个归档派发匹配 v2、30 个匹配 v1。另从正常 CLI、HTTP、浏览器验证自动入口。新旧工作台和离线入口测试的职责分别记录。工作台快照[^run-11] · 44 次派发重算[^run-12] · 新旧采用政策和 44 个原库的字节核验[^run-13]

普通卡从真实产品 T-0078 缺陷的父提交 `813e779e` 抽取五份原始文件，要求补丁解析器支持 CRLF 并保留孤立 CR。按实施提供方冻结两个仓库规则基线，各对使用同一基线。六份真实草拟/审卡准备可在同规划者及同实施提供方内复用。缺陷基线注册 4/12、盲测 0/6，历史修复分别 12/12、6/6。新 22 个普通实施臂交出 21 个候选，全部通过 12+6 项、单文件范围与独立审核。Sonnet 为 Codex 实施者拟卡时，审卡要求澄清换行语义，重试和重审计入共享准备。历史 T57 派生实测要求首轮直接钳位，与原 T57 的「先照录旧函数、初测预期失败、授权返工后才修」分别验收。普通协议[^run-14] · 参考修复[^run-15] · [T57 历史义务](handoff-history.md)

项目卡复用 T67 Perl 账本的代码与注册检查，各新组合实时获得项目计划、阶段卡或叶卡、独立卡审，再让两臂各自消费同一冻结输入。叶卡只验所属收入或支出，阶段整合验收保留项目归属。直接 Sol → Sol 通过正式阶段入口拟卡并审卡，在未绑定任务的冻结点分叉。新 16 个项目实施臂全部产出首候选，通过注册、预登记单卡检查与审核，4 个候选有补测缺陷。两层 Astra 首次拆出的两张卡将集成义务写入单卡，两次独立审卡要求修改，经正式项目修订及重新拆卡后才分叉。两次被拒的卡审及修订计入共享开销。旧 Sol → Terra 的顶层项目规划和拆卡均请求 Sol/high，旧验收顶层来源已据当时回执更正。项目协议与更正[^run-10] · 旧顶层回执[^run-16]

初始顺序与提供方相关。8 个尚未开始的组合在查看本格候选之前登记了顺序修订。按实际实施启动 UTC 核对，新 Codex 接卡的 10 对为 6 对 v1 先、4 对 v2 先，Claude 接卡的 9 对为 4 对 v1 先、5 对 v2 先。正式命令从 01:04:05.835 至 01:24:49.651 UTC，多个组合交错执行，共经过 1,243.816 秒。计入准备目录权限修复前 6 次零模型启动拒绝，共 1,263.153 秒。没有替换模型。模型返回错误哈希的尝试仅执行一次，实际实施返工次数为 0，合同缺陷与未交付另列。普通顺序修订[^run-17] · 项目顺序修订[^run-18] · 按 UTC 和原生会话去重[^run-19]

| 本轮新试验 | 原生会话 | Codex token | Claude token | Claude 含缓存估价（美元） |
| --- | ---: | ---: | ---: | ---: |
| 共享准备 | 35 | 847,759 | 973,439 | 6.7755094 |
| 实施，含未交付臂 | 38 | 1,092,414 | 840,781 | 1.7950615 |
| 独立代码审核 | 37 | 2,218,215 | 3,091,443 | 5.5925160 |
| 实际总量，按会话去重 | **110** | **4,158,388** | **4,905,663** | **14.1630869** |

Codex 取原生会话最后一次累计量，已含缓存输入和推理输出。Claude 按每个原生会话唯一终态的未缓存输入、缓存读、缓存写和输出计数，金额取原生客户端列表估价。提供方缓存无法强制清空。Codex 金额、实际账单、Codex 未实报的模型及实际推理档位保留未知。历史 6 臂在下表逐格列出，其用量不并入本轮 110 个会话。分提供方、分阶段缓存明细与原始会话 SHA[^run-19]

## 逐格决定

「本卡选择」按首轮能否交付和可复现缺陷优先，再综合端到端时间、分提供方用量与实施代价。「自动」是工作台用于下一张匹配卡的默认版本。除普通 Opus → Sonnet 有两张独立卡外，每个组合只有一张卡。用户指定对五格单卡暂定采用 v2，两臂质量持平、v2 更早结束且两家完整 token 均下降。其余单卡根据实施与审核开销及交付情况保留 v1。两版都有缺陷的格列出具体缺陷。

| 卡来源 | 规划者 → 实施者 | 本卡选择 | 自动 | 证据及取舍 |
| --- | --- | --- | --- | --- |
| 普通单卡 | Fable → Sol[^run-3] | v2 | **v2**（单卡暂定） | 两版均首轮达标。v2 实施少 6,794 token，审核结束早 2.0 秒，Claude 全程也少用 28,091。 |
| 普通单卡 | Fable → Opus[^run-3] | v2 | **v1** | 质量相同。v2 少 7,975 个实施 token，快 7.5 秒，Codex 审核多用 2,169。 |
| 普通单卡 | Fable → Terra[^run-3] | v1 | **v1** | v1 通过全部检查与审核。v2 报告将同一卡哈希第 16 位抄错，原生进程成功退出，宿主据此拒收，未形成候选。失败臂的用量和耗时计至拒收。 |
| 普通单卡 | Fable → Sonnet[^run-3] | v2（用量） | **v1** | 两个提供方的完整用量均下降，Sonnet 实施少 8,719 token。此卡 v1 快 4.6 秒。 |
| 普通单卡 | Opus → Sol[^run-3] | v1（全程） | **v1** | v1 早约 17.8 秒完成，Claude 用量少 52,644。v2 的 Sol 实施少用 23,537 token。 |
| 普通单卡 | Opus → Opus[^run-3] | v2 | **v2**（单卡暂定） | 首轮均达标。v2 实施少 7,754 token，审核结束早 9.8 秒，两家的完整用量均下降。 |
| 普通单卡 | Opus → Terra[^run-3] | v2 | **v2**（单卡暂定） | v2 快约 4.1 秒，Terra 少 5,106 个实施 token，Claude 审核也少用 1,007。 |
| 普通单卡 | Opus → Sonnet[^run-4] | v2 | **v2**（双卡复现） | 两张独立普通卡对调顺序，均首轮达标。v2 的实施用量和两卡完成总耗时都下降。缓存估价与审核用量方向依卡而异。 |
| 普通单卡 | Sonnet → Sol[^run-3] | v1（全程） | **v1** | v1 早 18.1 秒结束审核，Claude 用量也较少。v2 节约 7,328 个实施 token。 |
| 普通单卡 | Sonnet → Opus[^run-3] | v2 | **v1** | v2 早 4.5 秒完成，实施少 7,830 token，Codex 审核多用 2,169。 |
| 普通单卡 | Sonnet → Terra[^run-3] | v2（时延） | **v1** | v2 的实施少 4,687 token，完成早 10.4 秒。Claude 审核多用 24,577，成本需按提供方看。 |
| 普通单卡 | Sonnet → Sonnet[^run-3] | v1（全程） | **v1** | 在质量相同的情况下，v1 早 1.0 秒结束，Codex 审核少用 14,488 token。v2 的实施少用 7,804 token。 |
| 三层委派 | Sol → Terra[^run-5] | v1 | **v1** | 历史收入卡的 v2 虽过注册检查，但直接传 Perl 字面量就报错，实施还多用 4,487 token。v1 经相同诊断通过。 |
| 三层委派 | Sol → Sonnet[^run-5] | v1（全程用量） | **v1** | 两版通过全部检查。v2 的实施仅少 72 token、快约 6.5 秒，Codex 审核却多用 50,148。 |
| 三层委派 | Opus → Terra[^run-5] | 两版均需修 | **v1** | 收入卡 v1 可精确处理大数，但直接传字面量会报错，也会改写调用方变量。v2 保留入参，却对 24 位金额失去精度。独立审核也分别识别出这些问题。 |
| 三层委派 | Opus → Sonnet[^run-5] | 两版均需修 | **v1** | 两版的支出合计都过注册和预登记检查，均被独立审核指出大整数精度问题，并经补测复现。v2 较快且实施用量较少。 |
| 两层委派 | Astra → Sol[^run-5] | v1 | **v1** | v1 首轮质量相同，快 10.8 秒，实施少 2,690 token。v2 的 Claude 总量略低。 |
| 两层委派 | Astra → Opus[^run-5] | v2 | **v2**（单卡暂定） | 质量相同。v2 的实施少 13,765 token，审核结束约早 4.6 秒，两家的完整用量也更低。 |
| 两层委派 | Fable → Sol[^run-5] | v2 | **v2**（单卡暂定） | 在两版均通过预登记及补充检查的前提下，v2 早约 29.8 秒结束，实施少 10,568 token，两家完整用量均下降，Claude 缓存列表估价却增加约 0.12 美元。 |
| 两层委派 | Fable → Opus[^run-5] | v2（实施用量） | **v1** | v2 的实施少 12,755 token，端到端相差不到 1 秒。Codex 全程用量略增，质量持平。 |
| 直接阶段 | Sol → Sol[^run-5] | v2（实施用量） | **v1** | v2 的 Sol 实施少 21,317 token。两版从实施到审核结束仅差约 0.06 秒，v2 的 Claude 审核多用 24,118。 |

## 配对用量和实耗

每格均按 **v1 / v2** 顺序读数。完成臂的 UTC 时间从实施启动到独立代码审核结束，含宿主测试及调度间隔。无候选臂止于宿主拒收。含准备总量按若单独完成该卡的口径，计入该臂的真实实施、审核及复用的一份完整准备。共享准备跨臂重复列示，两列不能相加得到账单。各提供方分别计入缓存，不按两家 token 之和评价费用。

| 卡来源 | 规划者 → 实施者 | 运行顺序 | 实施 token | 实施秒 | 实施至审核或拒收秒 | 含准备 Codex token | 含准备 Claude token |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 普通单卡 | Fable → Sol | v2→v1 | 67,742 / 60,948 | 43.0 / 42.0 | 133.3 / 131.2 | 105,163 / 98,369 | 221,683 / 193,592 |
| 普通单卡 | Fable → Opus | v2→v1 | 48,226 / 40,251 | 52.8 / 46.6 | 131.4 / 123.9 | 128,219 / 130,388 | 126,964 / 118,989 |
| 普通单卡 | Fable → Terra | v2→v1 | 44,956 / 39,677 | 38.7 / 30.3 | 119.3 / 30.3 | 82,377 / 77,098 | 165,872 / 81,564 |
| 普通单卡 | Fable → Sonnet | v2→v1 | 48,482 / 39,763 | 42.3 / 42.5 | 111.9 / 116.5 | 136,652 / 115,838 | 127,220 / 118,501 |
| 普通单卡 | Opus → Sol | v1→v2 | 80,554 / 57,017 | 45.6 / 47.0 | 127.8 / 145.6 | 116,108 / 92,571 | 265,273 / 317,917 |
| 普通单卡 | Opus → Opus | v1→v2 | 46,040 / 38,286 | 49.4 / 46.8 | 125.2 / 115.5 | 134,861 / 93,894 | 118,493 / 110,739 |
| 普通单卡 | Opus → Terra | v1→v2 | 39,351 / 34,245 | 42.9 / 40.8 | 130.2 / 126.1 | 74,905 / 69,799 | 266,198 / 265,191 |
| 普通单卡 | Opus → Sonnet（T57 clamp） | v2→v1 | 33,664 / 25,746 | 32.4 / 31.4 | 114.0 / 109.3 | 133,454 / 112,552 | 74,236 / 66,318 |
| 普通单卡 | Opus → Sonnet（T-0078 full） | v1→v2 | 43,908 / 35,660 | 84.6 / 74.2 | 229.1 / 219.0 | 201,285 / 225,845 | 630,642 / 622,394 |
| 普通单卡 | Sonnet → Sol | v1→v2 | 58,271 / 50,943 | 40.3 / 45.8 | 117.0 / 135.1 | 132,800 / 125,472 | 165,683 / 192,498 |
| 普通单卡 | Sonnet → Opus | v1→v2 | 42,714 / 34,884 | 44.6 / 44.1 | 117.6 / 113.1 | 110,401 / 112,570 | 89,847 / 82,017 |
| 普通单卡 | Sonnet → Terra | v1→v2 | 37,916 / 33,229 | 45.5 / 40.7 | 136.9 / 126.5 | 112,445 / 107,758 | 165,888 / 190,465 |
| 普通单卡 | Sonnet → Sonnet | v1→v2 | 42,148 / 34,344 | 37.5 / 37.8 | 106.9 / 107.9 | 106,220 / 120,708 | 89,281 / 81,477 |
| 三层委派 | Sol → Terra | v1→v2 | 40,778 / 45,265 | 38.9 / 41.8 | 149.5 / 140.0 | 126,261 / 130,748 | 149,622 / 151,590 |
| 三层委派 | Sol → Sonnet | v2→v1 | 43,054 / 42,982 | 45.9 / 41.2 | 156.0 / 149.5 | 238,627 / 288,775 | 98,007 / 97,935 |
| 三层委派 | Opus → Terra | v1→v2 | 67,318 / 41,420 | 47.7 / 43.3 | 170.0 / 183.8 | 167,432 / 141,534 | 351,605 / 413,105 |
| 三层委派 | Opus → Sonnet | v2→v1 | 58,634 / 45,999 | 39.6 / 40.7 | 144.4 / 129.1 | 208,249 / 207,778 | 137,491 / 124,856 |
| 两层委派 | Astra → Sol | v2→v1 | 63,586 / 66,276 | 46.6 / 52.4 | 140.5 / 151.3 | 187,778 / 190,468 | 233,670 / 231,033 |
| 两层委派 | Astra → Opus | v1→v2 | 60,645 / 46,880 | 50.9 / 53.1 | 142.1 / 137.5 | 283,118 / 266,327 | 184,467 / 170,702 |
| 两层委派 | Fable → Sol | v1→v2 | 81,130 / 70,562 | 50.9 / 54.2 | 218.7 / 188.9 | 185,623 / 175,055 | 701,645 / 453,397 |
| 两层委派 | Fable → Opus | v2→v1 | 70,102 / 57,347 | 54.7 / 54.9 | 143.0 / 142.2 | 235,417 / 235,869 | 156,064 / 143,309 |
| 直接阶段 | Sol → Sol | v2→v1 | 59,295 / 37,978 | 53.6 / 46.8 | 143.2 / 143.1 | 158,373 / 137,056 | 131,330 / 155,448 |

## 首轮候选与质量

普通源码切片检查的是实际产品解析器，注册检查 12 项、预冻结独立检查 6 项。委派与直接卡按各自冻结的写入范围、真实注册测试、留出输入及独立代码审核判定首轮交付。Perl 补充诊断对两臂同样执行。每臂登记一次首次实施，实施次数有独立上限。关闭审核后的自动返工，候选与失败记录均以首轮结果计。

| 卡来源 | 规划者 → 实施者 | v1 首候选 | v1 验收 | v2 首候选 | v2 验收 |
| --- | --- | --- | --- | --- | --- |
| 普通单卡 | Fable → Sol | c35a5c84[^run-20] | 通过 | 58325400[^run-21] | 通过 |
| 普通单卡 | Fable → Opus | 8d09e646[^run-22] | 通过 | 3898aae0[^run-23] | 通过 |
| 普通单卡 | Fable → Terra | 0ce000dc[^run-24] | 通过 | 无候选[^run-25] | 无候选 |
| 普通单卡 | Fable → Sonnet | 3bce2a9f[^run-26] | 通过 | 2153979f[^run-27] | 通过 |
| 普通单卡 | Opus → Sol | 2f7d7359[^run-28] | 通过 | 7229a9a5[^run-29] | 通过 |
| 普通单卡 | Opus → Opus | 606f67cf[^run-30] | 通过 | b9971a13[^run-31] | 通过 |
| 普通单卡 | Opus → Terra | f235957e[^run-32] | 通过 | 1a5eb666[^run-33] | 通过 |
| 普通单卡 | Opus → Sonnet（T57 clamp） | 6fc68e80[^run-4] | 通过 | 6200a450[^run-4] | 通过 |
| 普通单卡 | Opus → Sonnet（T-0078 full） | 5398391b[^run-34] | 通过 | fa40203d[^run-34] | 通过 |
| 普通单卡 | Sonnet → Sol | 46239b39[^run-35] | 通过 | 89f0505f[^run-36] | 通过 |
| 普通单卡 | Sonnet → Opus | 1be1e742[^run-37] | 通过 | c7ea61b6[^run-38] | 通过 |
| 普通单卡 | Sonnet → Terra | 379e219e[^run-39] | 通过 | ebbebd27[^run-40] | 通过 |
| 普通单卡 | Sonnet → Sonnet | 3dc80f77[^run-41] | 通过 | e0979fc4[^run-42] | 通过 |
| 三层委派 | Sol → Terra | 19c81ab0[^run-43] | 通过 | 1f3cca44[^run-43] | 补测有缺陷 |
| 三层委派 | Sol → Sonnet | 6c36c8c8[^run-44] | 通过 | a46fc320[^run-45] | 通过 |
| 三层委派 | Opus → Terra | 2691692e[^run-46] | 补测有缺陷 | fa22cd7d[^run-47] | 补测有缺陷 |
| 三层委派 | Opus → Sonnet | 842b13bc[^run-48] | 补测有缺陷 | 9498bf9e[^run-49] | 补测有缺陷 |
| 两层委派 | Astra → Sol | 1540ab54[^run-50] | 通过 | dd5358d0[^run-51] | 通过 |
| 两层委派 | Astra → Opus | 47088d4f[^run-52] | 通过 | 5accea80[^run-53] | 通过 |
| 两层委派 | Fable → Sol | 817aa684[^run-54] | 通过 | 3b375e00[^run-55] | 通过 |
| 两层委派 | Fable → Opus | a7206442[^run-56] | 通过 | 4aec14ca[^run-57] | 通过 |
| 直接阶段 | Sol → Sol | 38f12b3f[^run-58] | 通过 | aee38d9c[^run-59] | 通过 |

## 含准备耗时与缓存估价

每项仍为 v1 / v2。耗时为一次完整共享准备加本臂实施、宿主测试及代码审核的命令实耗之和，便于比较单独完成时的开销。Fable → Terra 普通卡的 v2 止于拒收，只计实际发生的命令。历史 T67 另含 0.1 秒单卡专项检查。Claude 金额取原生客户端含缓存列表估价，Codex 金额与两家实际账单均未知。

| 卡来源 | 规划者 → 实施者 | 含准备命令秒 | Claude 含准备估价（美元） |
| --- | --- | ---: | ---: |
| 普通单卡 | Fable → Sol | 351.5 / 349.5 | 1.63707 / 1.62497 |
| 普通单卡 | Fable → Opus | 307.9 / 300.5 | 1.45214 / 1.46715 |
| 普通单卡 | Fable → Terra | 337.6 / 248.6 | 1.61013 / 1.38117 |
| 普通单卡 | Fable → Sonnet | 288.5 / 293.1 | 1.38842 / 1.37176 |
| 普通单卡 | Opus → Sol | 217.4 / 235.2 | 0.72830 / 0.71013 |
| 普通单卡 | Opus → Opus | 223.8 / 214.0 | 0.55329 / 0.53120 |
| 普通单卡 | Opus → Terra | 219.8 / 215.6 | 0.68775 / 0.68048 |
| 普通单卡 | Opus → Sonnet（T57 clamp） | 162.5 / 157.8 | 0.19188 / 0.19912 |
| 普通单卡 | Opus → Sonnet（T-0078 full） | 548.2 / 538.2 | 1.11794 / 1.10067 |
| 普通单卡 | Sonnet → Sol | 211.6 / 229.7 | 0.44522 / 0.42670 |
| 普通单卡 | Sonnet → Opus | 158.5 / 154.0 | 0.19422 / 0.17148 |
| 普通单卡 | Sonnet → Terra | 231.5 / 221.1 | 0.40708 / 0.41225 |
| 普通单卡 | Sonnet → Sonnet | 147.8 / 148.8 | 0.13539 / 0.12489 |
| 三层委派 | Sol → Terra | 229.4 / 242.0 | 0.46771 / 0.45395 |
| 三层委派 | Sol → Sonnet | 253.0 / 246.5 | 0.22372 / 0.22930 |
| 三层委派 | Opus → Terra | 316.2 / 330.0 | 1.32243 / 1.17587 |
| 三层委派 | Opus → Sonnet | 283.0 / 267.7 | 0.83354 / 0.81713 |
| 两层委派 | Astra → Sol | 340.2 / 351.0 | 0.65609 / 0.63954 |
| 两层委派 | Astra → Opus | 343.8 / 339.2 | 0.53145 / 0.51139 |
| 两层委派 | Fable → Sol | 415.0 / 385.1 | 1.81626 / 1.93301 |
| 两层委派 | Fable → Opus | 331.3 / 330.5 | 1.51299 / 1.47901 |
| 直接阶段 | Sol → Sol | 236.7 / 236.6 | 0.33770 / 0.34964 |

## 原 21 格试验的自动选择与 C 阶段

自动选择发生在 `resolve_dispatch` 完成后，使用实际选中的实施者、冻结的卡来源和规划请求。普通 Opus 5.5 → Sonnet 5.5 的双卡复现记录原有 `auto_opus_sonnet`。上表五个暂定组合记录 `auto_single_card_v2`，其余 15 格记录 `auto_conservative` 并使用 v1。普通与委派分别匹配冻结来源，三层 Opus → Sonnet 仍用 v1。三层委派由 Sol 或 Opus 拆卡，由 Terra 或 Sonnet 实施。两层可由 Astra 或 Fable 拆卡，由 Sol 或 Opus 实施。两种拓扑的项目咨询席可以独立选择。用户规则的调度 `task_type` 另存。六个采用格均请求 high，策略按确切型号匹配所有允许档位。历史 Sol → Terra 与本次三层 Opus → Terra 实施请求 medium。换型号须有自己的证据。独立审核者及纯顶层咨询者单独计量。上游没有实报型号时保留已验证的冻结请求，已知冲突的型号走 v1，例如历史别名 `claude-3-opus-20240229`。[选择器](../src/multi_agent/core/handoff_routing.py) · [别名及冻结来源测试](../tests/unit/test_handoff_routing.py)

CLI、HTTP、工作台支持省略、auto、v1、v2，保留两个完整版本名。批量逐卡决策和覆盖。直接阶段启动时可封存手选值，已绑定但未首次派发的任务从阶段恢复或单卡入口均继承原选项。首次派发回退后按最终实施者选格式，普通重试沿用首个实际生效版本，正式返工使用独立返工模板。新历史可读回生效版本、选择依据与派发结果。旧记录保持原始序列化，T57 两个启动事件分别与原 marker 和冻结版本的 925 / 5,304 字节相符。T67 及 T57 的冻结提示也通过逐字节回放。[使用说明](workbench.md#choose-the-first-implementation-handoff) · 历史 envelope 双重核对[^run-60] · [批量入口用例](../tests/unit/test_task_batch.py)

首次接入自动路由时通过 77 项冻结回放、135 项前端单测和 4 个 Chromium 正常入口场景。浏览器场景使用真实 HTTP、Git、SQLite 和离线模型传输，覆盖直接阶段恢复、叶卡单张与批量、手选与自动、返工及历史展示。四份 HTTP 场景共比较 273 个响应，其中 26 份随字段变化更新。高并发初录出现客户端超时，单独重录及对比成功。Ruff、格式、mypy 与生产构建均通过。静态分析与回放[^run-61] · 前端与 HTTP 核对[^run-62] · Chromium 回执含初次诊断[^run-63]

后端全量回归的 3,636 项均通过。该轮在五格暂定政策生效前启动，随后在最终政策上通过全部新增的 38 项。按 JUnit 用例名对照当时收集出的 3,674 项，逐项都有通过记录。全量及最终新增用例核对[^run-64]

最终 6/15 策略通过 63 项选择、回退和旧封存重试回归，以及 7 项正常 CLI 普通卡/委派执行用例。当时前端的 139 项单测、50 项 Web 验证、TypeScript、ESLint 和生产构建均通过。新增 Chromium 流程将批次设 v1，让两层 Fable → Sol 叶卡显式 auto，得到 v2 及单卡暂定原因，另一 Fable → Opus 叶卡继承批次 v1，读回手动原因。独立普通卡流程验证已复现原因、手选 v2 与冻结重试。最终后端回执[^run-65] · 新策略浏览器与 API 回执[^run-66] · 最终前端、Web 及 60 笔旧样本核对[^run-62]

**C 阶段本轮三项均暂缓。** 已定位的失败来自哈希转录、Perl 参数别名和数值精度。委派金额卡已经冻结了分发器、函数接口及十进制合计要求。两层 Astra 首次将集成条件写入叶卡时，既有独立审卡阻止了派发。22 次新普通卡实施的首个成功编辑之前都只读过一次目标解析器。现有样本未建立反复找错实现位置、规划持续漏掉约束、或普通重试重复同类失败的证据。优先保留本次发现的可执行反例，按各格的实测质量决定默认格式。[阶段触发条件](model-handoff-optimization-plan.md) · 22 次普通卡读取与编辑原生回执[^run-67] · 委派逐臂诊断[^run-5]


## 离线复算

公开仓库可以在离线环境中重放首次交接的渲染、手动覆盖及自动路由决定。在仓库根目录运行：

```sh
uv run pytest -q tests/unit/test_handoff_routing.py tests/unit/test_historical_handoffs.py
```

历史上的 21 格离线复算还需要该批次的原生回执、数据库及随批次封存的脚本。持有原归档时，将 `ACCEPTANCE_ARCHIVE` 指向归档根，在本仓库执行下列命令。它们重算原 21 格试验；收紧后的 19 格的对账记录见归档中的 `handoff-tier-boundary-20261130/audit_archive.py`。

```sh
uv sync --frozen
workbench_python="$(pwd)/.venv/bin/python"
cd "${ACCEPTANCE_ARCHIVE:?set this to the acceptance archive root}/handoff-route-20261130"
python3 -B ordinary/audit.py
"$workbench_python" -B verify_selections.py
python3 -B decide.py
python3 -B consolidate.py
python3 -B render.py
```

</details>

[^run-1]: `handoff-tier-boundary-20261130/audit-after.json`
[^run-2]: `handoff-route-20261130/matrix-results.json`
[^run-3]: `handoff-route-20261130/ordinary/audit.json`
[^run-4]: `handoff-ab-20261129/sonnet/result.json`
[^run-5]: `handoff-route-20261130/delegated/result.json`
[^run-6]: `handoff-route-20261130/decide.py`
[^run-7]: `handoff-route-20261130/matrix-registration.json`
[^run-8]: `handoff-route-20261130/ordinary/Fable-codex/cli/Terra-v2-run.stdout.json`
[^run-9]: `handoff-route-20261130/verification/ordinary-fable-terra-failure.json`
[^run-10]: `handoff-route-20261130/delegated/README.md`
[^run-11]: `handoff-route-20261130/workbench/identity.json`
[^run-12]: `handoff-route-20261130/shadow-decisions.json`
[^run-13]: `handoff-route-20261130/verification/selection-policy-audit.json`
[^run-14]: `handoff-route-20261130/ordinary/protocol.json`
[^run-15]: `handoff-route-20261130/ordinary/reference-slice-check.json`
[^run-16]: `handoff-ab-20261129/terra/project-plan.json`
[^run-17]: `handoff-route-20261130/ordinary/order-balance-amendment.json`
[^run-18]: `handoff-route-20261130/delegated/order-balance-amendment.json`
[^run-19]: `handoff-route-20261130/summary.json`
[^run-20]: `handoff-route-20261130/ordinary/Fable-codex/Sol-v1/outcome.json`
[^run-21]: `handoff-route-20261130/ordinary/Fable-codex/Sol-v2/outcome.json`
[^run-22]: `handoff-route-20261130/ordinary/Fable-claude-code/Opus-v1/outcome.json`
[^run-23]: `handoff-route-20261130/ordinary/Fable-claude-code/Opus-v2/outcome.json`
[^run-24]: `handoff-route-20261130/ordinary/Fable-codex/Terra-v1/outcome.json`
[^run-25]: `handoff-route-20261130/ordinary/Fable-codex/Terra-v2/outcome.json`
[^run-26]: `handoff-route-20261130/ordinary/Fable-claude-code/Sonnet-v1/outcome.json`
[^run-27]: `handoff-route-20261130/ordinary/Fable-claude-code/Sonnet-v2/outcome.json`
[^run-28]: `handoff-route-20261130/ordinary/Opus-codex/Sol-v1/outcome.json`
[^run-29]: `handoff-route-20261130/ordinary/Opus-codex/Sol-v2/outcome.json`
[^run-30]: `handoff-route-20261130/ordinary/Opus-claude-code/Opus-v1/outcome.json`
[^run-31]: `handoff-route-20261130/ordinary/Opus-claude-code/Opus-v2/outcome.json`
[^run-32]: `handoff-route-20261130/ordinary/Opus-codex/Terra-v1/outcome.json`
[^run-33]: `handoff-route-20261130/ordinary/Opus-codex/Terra-v2/outcome.json`
[^run-34]: `handoff-ab-opus-02-20261129/sonnet/result.json`
[^run-35]: `handoff-route-20261130/ordinary/Sonnet-codex/Sol-v1/outcome.json`
[^run-36]: `handoff-route-20261130/ordinary/Sonnet-codex/Sol-v2/outcome.json`
[^run-37]: `handoff-route-20261130/ordinary/Sonnet-claude-code/Opus-v1/outcome.json`
[^run-38]: `handoff-route-20261130/ordinary/Sonnet-claude-code/Opus-v2/outcome.json`
[^run-39]: `handoff-route-20261130/ordinary/Sonnet-codex/Terra-v1/outcome.json`
[^run-40]: `handoff-route-20261130/ordinary/Sonnet-codex/Terra-v2/outcome.json`
[^run-41]: `handoff-route-20261130/ordinary/Sonnet-claude-code/Sonnet-v1/outcome.json`
[^run-42]: `handoff-route-20261130/ordinary/Sonnet-claude-code/Sonnet-v2/outcome.json`
[^run-43]: `handoff-ab-20261129/terra/result.json`
[^run-44]: `handoff-route-20261130/delegated/Sol/Sol-Sonnet/v1/objective/result.json`
[^run-45]: `handoff-route-20261130/delegated/Sol/Sol-Sonnet/v2/objective/result.json`
[^run-46]: `handoff-route-20261130/delegated/Opus/Opus-Terra/v1/objective/result.json`
[^run-47]: `handoff-route-20261130/delegated/Opus/Opus-Terra/v2/objective/result.json`
[^run-48]: `handoff-route-20261130/delegated/Opus/Opus-Sonnet/v1/objective/result.json`
[^run-49]: `handoff-route-20261130/delegated/Opus/Opus-Sonnet/v2/objective/result.json`
[^run-50]: `handoff-route-20261130/delegated/Astra/Astra-Sol/v1/objective/result.json`
[^run-51]: `handoff-route-20261130/delegated/Astra/Astra-Sol/v2/objective/result.json`
[^run-52]: `handoff-route-20261130/delegated/Astra/Astra-Opus/v1/objective/result.json`
[^run-53]: `handoff-route-20261130/delegated/Astra/Astra-Opus/v2/objective/result.json`
[^run-54]: `handoff-route-20261130/delegated/Fable/Fable-Sol/v1/objective/result.json`
[^run-55]: `handoff-route-20261130/delegated/Fable/Fable-Sol/v2/objective/result.json`
[^run-56]: `handoff-route-20261130/delegated/Fable/Fable-Opus/v1/objective/result.json`
[^run-57]: `handoff-route-20261130/delegated/Fable/Fable-Opus/v2/objective/result.json`
[^run-58]: `handoff-route-20261130/delegated/direct/direct-Sol/v1/objective/result.json`
[^run-59]: `handoff-route-20261130/delegated/direct/direct-Sol/v2/objective/result.json`
[^run-60]: `handoff-route-20261130/t57-legacy-envelopes.json`
[^run-61]: `handoff-route-20261130/verification/static-replay.log`
[^run-62]: `handoff-route-20261130/verification/web-frontend.json`
[^run-63]: `handoff-route-20261130/browser/summary.json`
[^run-64]: `handoff-route-20261130/verification/final-checks.json`
[^run-65]: `handoff-route-20261130/verification/final-backend-validation.json`
[^run-66]: `handoff-route-20261130/browser/expanded/summary.json`
[^run-67]: `handoff-route-20261130/verification/ordinary-reading.json`
