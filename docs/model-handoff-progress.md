# 模型交接优化实施记录

本文记录当时的运行和采用决定。六臂摘要与候选标识见[仓内试跑清单](handoff-live-trials.json)。 脚注列出原始证据在运行方本地归档中的相对路径。

2026-11-29，在 `9d989b89fd65606c15f09639e0ea105a16aadf39` 的本地 checkout 实施。历史样本固定在各自的产品提交，清单保存输入、候选和审核证据，三份短交接可直接打开核对。[历史样例与证据](handoff-history.md) · [最终规划书](model-handoff-optimization-plan.md)

**当前派发范围。** 顶层 Fable/Astra 把实施任务交给 Sol/Opus，三层流程再由中层向 Terra/Sonnet 派子卡。内置目录现有 19 个首次接卡组合，6 格自动 v2、13 格自动 v1。已有支持组合覆盖 20 对同卡实测、40 次实施。普通 Opus → Sonnet 用 v2 有两张独立卡的证据。普通 Fable → Sol、Opus → Opus、Opus → Terra，以及两层委派 Astra → Opus、Fable → Sol 暂按单卡证据采用 v2。每次实施仍可手选交接格式。[当前支持的组合及逐格决定](model-handoff-routing.md)

11 月 30 日先前的 A/B 报告按当时的 21 格登记，原档包含 22 对、44 个实施臂。19 种现行组合均已覆盖，原始会话和实际花费按实验发生时的范围留存。原始实机总账[^run-1] · 原策略重放[^run-2]

本次离线核验可读回全部 44 个历史实施臂。用两张已冻结的普通卡测试新 CLI 派发时，跨层请求在绑定任务和分配工作区前被拒绝。浏览器分别提交跨层默认值、手选 v1 的跨层主选、手选 v2 的跨层备选，三次均返回 HTTP 409，队列未增加；随后同一张 Fable 卡交由 Opus 成功实施并核验。浏览器使用模拟提供方，本轮未新增实机费用。历史与层级核验[^run-3] · CLI 与集成返工核验[^run-4] · 浏览器回执[^run-5]

最终收集的 3,704 项后端单测均有通过记录，另有 77 项回放、143 项前端测试通过。首轮并发执行读到了旧路由断言，并遇到亚秒级子进程测试超时。按最终用例清单补测后，使用本机短临时路径单独重跑完整子进程测试模块，246 项全部通过。两层和三层的委派集成测试也已重跑，逐卡核对实际发出的 v1 或 v2 及其冻结来源。最终逐项核对[^run-6] · 子进程测试[^run-7] · 委派集成[^run-8] · 回放[^run-9] · 工作台验证[^run-10]

## 11 月 30 日接卡档位实机复验

六个自动采用 v2 的组合各完成一对 ultra（Sol/Terra）或 max（Opus/Sonnet）首次实施，并与各自同一冻结卡的 high 回执比较。原 12 臂有 9 个候选通过全部验收，3 次因 Claude 的界面通知早于权限声明而终止。修复受限实施适配器后，两条受影响路线各补做完整一对 max，4 个候选全部通过。取各组完整可比的一对，v2 实施用量六组都更少，四组更早结束审核。保留六组现有自动策略及手动覆盖，未对其它档位外推。适配器和运行时回归 356 项通过，历史回放 77 项通过。[六组实机逐臂数据、单列补测和路由决定](model-handoff-effort-trial.md)

T-0078 普通 Opus → Sonnet 另完成一次审核协议对齐。历史 high 的两份首候选各由 Terra/high 按与 max 完全相同的 `review-v1` 复评。四个候选均通过原注册测试 12/12、盲测 6/6，四次独立审核均为 `ready`、零发现。v2 在 high 和 max 的 Sonnet 实施分别少用 8,248 和 76,454 个 token。max 的 v2 早 43.606 秒结束，Codex 独审多用 1,502 个 token。这张卡在两个档位都继续选 v2。两次补审实际新增 54,472 个 Codex token，实施次数为 0。high 的实施与新审核跨日，原托管审核的费用及时间另列。四候选同协议比较、原始账目与实测边界[^run-11]

以下按实施时间保留 A、B 阶段与 11 月 29 日两轮试跑结果。当时仅提供手选，现在省略模板参数会自动选择。[当前入口说明](workbench.md#choose-the-first-implementation-handoff)

## A 阶段 · 首次实施期限

| 入口 | 省略 `--timeout` 或 `--grace` 时该项的取值 |
| --- | --- |
| 委派叶卡一键实施、审核后单张实施、页面「实施」 | 该叶卡通过复核时封存的阶段策略 |
| 页面「并行实施」及 CLI `task run-batch` | 对每张卡分别解析。委派卡取其复核策略，普通卡使用普通默认值 |
| 普通单卡 `task run` | 180 秒，宽限 2 秒 |
| 普通重试、正式返工 | 复用该任务首次实施封存的有效策略，包括历史 180 秒记录 |

CLI `task run` 和 `task run-batch` 支持在首次启动时分别覆盖期限与宽限。委派卡实施者仍须与冻结的提供方、型号和档位相符。实际取值保存在每次尝试的 `TaskExecutionPrepared.policy`。用 `task show --task "$TASK_ID" --database "$DB" --history` 可同时读到启动版本、完整提示、调度和生效策略。[单张与批量入口](../src/multi_agent/cli/task_cli.py) · [委派回归](../tests/unit/test_project_delegation_dependencies.py)

## B 阶段 · 选择模板与复现

B 阶段初版的首次实施默认使用 `implementation-managed-v1`。短交接 `implementation-handoff-v2` 通过 CLI 显式选择，普通单卡、已审委派叶卡和批量入口均可使用。示例中的 `$WORK` 是数据库同目录下一个尚未创建的路径，`$PLAN_ID` 是已审卡的规划运行 ID。

```sh
uv run python -m multi_agent task run "$PLAN_ID" \
  --database "$DB" --repository "$REPO" --directory "$WORK" \
  --implementation-template implementation-handoff-v2
```

批量运行在 `task run-batch "$PLAN_A" "$PLAN_B"` 后使用相同选项。委派的一键入口可以在首次领取时直接指定模板。

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_ID" "$CARD_ID" \
  --implementation codex gpt-6.1-terra medium \
  --implementation-template implementation-handoff-v2
```

上述型号和档位来自 T67 示例，实际取值须符合项目规则。已单独审卡的叶卡沿用其冻结角色。要让后续新任务固定使用旧版，显式传 `--implementation-template implementation-managed-v1`。普通重试使用首次实施所选模板，正式返工使用 `rework-managed-v1`，从被审核的候选及其失败证据开始。[启动与冷读核验](../src/multi_agent/cli/task_context.py) · [版本化渲染](../src/multi_agent/cli/task_prompt.py)

短交接从同一组冻结输入生成。普通单卡逐字保留需求，包括换行、代码和生效条件。已验证的委派叶卡解开宿主生成的两层阶段文本，检查选中卡、投影和母规划阶段原文，分别展示单卡义务与阶段验收。写入范围、保护范围、工作区、用户决定、依赖来源、返回结构和越界上报方式都可从交接文本定位。候选、独立测试和审核继续使用原有证据绑定。[渲染器](../src/multi_agent/cli/task_handoff.py) · [语义用例](../tests/unit/test_handoff_render.py)

## 离线验收

| 检查 | 已核对的结果 |
| --- | --- |
| 后端全量 | `scripts/verify.sh` 五步全部通过。Ruff 检查和格式、mypy、3,587 项单元测试、77 项回放均通过。 |
| 冻结历史 | 4 份旧提示与归档的实际 UTF-8 字节和 SHA-256 一致。3 份短交接可从同一冻结输入逐字节重建。 |
| 替代 CLI 与临时仓库 | 一键和审核后单张采用 20 秒、0.2 秒。一个批次同时保存普通卡的 180/2 和委派卡的 20/0.2。单项覆盖、旧 180/2 记录重试、返工和拒绝更换冻结执行者均通过。 |
| 短交接语义 | 需求外观像阶段 JSON 的普通单卡保留全文。目标只差一个字符时分别呈现。保留用户决定中的例外、新建文件的范围、长 Unicode 原文、未核实依赖的声明来源，以及测试参数内嵌换行的参数边界。 |
| 浏览器 | 两条 Chromium 用例通过。页面上的一键、单张、并行和返工操作都从实际尝试记录读回 300/2。 |
| 前端 | 构建通过。重录后的 `check` 通过，包括 TypeScript、ESLint 和 128 项 Vitest 测试。 |
| HTTP 录制 | 在临时仓库重录 accept、rework、dual-partial 和 cancel。按项目的录制比较规则，273 个 JSON 文件中有 16 份响应受影响，共更新 20 处叶卡实施期限，从 180 改为 300 秒。 |

历史内容的逐项核对和浏览器用例见[历史基线](handoff-history.md)、[阶段领取及并行实施](../frontend/e2e/claim.spec.ts)和[一键、单张及返工](../frontend/e2e/review-fixes.spec.ts)。

## 2026-11-29 实机同卡 A/B

在上述本地 checkout 使用正常工作台 CLI。每条路径实时生成并复核一张卡，在首次绑定实施任务前封存，复制给该路径的两臂。每臂一个新模型会话、一次实施机会，关闭自动返工。实施后分别从首候选运行注册测试和独立代码审核。两条路径在同一时段交错运行，Terra 先 v1 后 v2，Sonnet 先 v2 后 v1。试跑约定及工作台源码摘要[^run-12]

| 路径 | 从历史复用 | 本次实时执行及当轮验收 |
| --- | --- | --- |
| Sol → Terra，委派收入卡 | T67 已有金额功能的提交 `5eff443e`、分发器、规则和 Perl 检查 | Sol 规划并拆出收入和支出两卡，Opus 独立复核收入卡，两臂分别实施该卡。收入候选只增加 `app/income.pl`，宿主检查 `income` 和注册的 `suite`。支出和集成均在本次试跑范围之外，`delegated` 仍是合入两卡后的验收。 |
| Opus → Sonnet，普通单卡 | T57 起始提交 `695cfcde`、规则、受保护的 build 和 9 项 test 用例 | 新需求要求首次就交付含端点的 `1..8` 页数钳位，保留 docstring，只改 `preview.py`。Opus 草拟、Terra 独立审卡，两臂分别实施。历史 T57 原任务仍按“先原样导入，初测预期失败，经审核授权才修复”评分。此次实测覆盖单次交付，历史两阶段顺序已有离线回放。 |

T67 的历史收入卡已绑定到实施任务，T57 的历史任务已完成首次实施和正式返工。正常入口会拒绝对已有实施记录的任务再次首次派发。两套历史归档原样保留，实时规划及复核的费用在下文各计一次。[历史任务与候选](handoff-history.md) · [首次派发检查](../src/multi_agent/cli/task_cli.py) · 本次收入卡的原始目标[^run-13] · 本次普通卡的原始需求[^run-14]

两臂分别从隔离仓库和数据库正常绑定，运行 ID、宿主所有权、时间戳及模型会话独立。Terra 两次实施工作区的绝对路径分别含 `v1` 和 `v2`，Sonnet 轮流使用相同的规范路径。每对核对了需求原文、卡、冻结规则、规划来源、基线、初始工作树摘要、调度与工具策略、输出结构、注册测试命令和审核席位。实施均为 300 秒、宽限 2 秒、最多一次。委派卡继承审卡时冻结的期限，普通卡本次显式指定 300/2。注册测试期限 Terra 为 300/2、Sonnet 为 60/2，代码审核均为 300/2。Codex CLI 为 0.169.0，Claude Code 为 2.1.325。委派卡及检查约定[^run-15] · 普通卡及检查约定[^run-16]

### 首轮交付与用时

每个首候选都以指定基线为直接父提交，变更路径与该卡的单文件写入范围一致。四次审核均核对了各自的候选及独立测试，均返回 `ready`，非预期返工实际发生 0 次。每对两份候选的 Git 树不同。四臂配对、候选与回执摘要[^run-17]

| 实施臂（同卡顺序） | 首候选 | 独立验收与审核 | 实施秒 | 测试秒 | 审核秒 | 命令耗时合计秒 | 启动实施到审核结束实际秒 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Terra v1（先） | `19c81ab0` | income、suite 通过，审核无发现 | 38.875 | 29.953 | 58.437 | 127.265 | 149.492 |
| Terra v2（后） | `1f3cca44` | income、suite 通过，审核有一项非阻塞 P2 | 41.822 | 28.740 | 69.285 | 139.847 | 140.002 |
| Sonnet v1（后） | `6fc68e80` | build、test 通过，9/9，审核无发现 | 32.364 | 38.845 | 42.696 | 113.904 | 113.955 |
| Sonnet v2（先） | `6200a450` | build、test 通过，9/9，审核无发现 | 31.373 | 38.359 | 39.475 | 109.207 | 109.260 |

Terra 的测试秒数含单独在只读候选副本上执行的 `income` 和工作台注册的 `suite`。最后一列按两条 UTC 回执相减，包含命令之间的调度间隔。Terra v1 从交回候选到启动专项检查间隔约 22 秒，因此即使 v2 的实施、测试与审核命令合计多用 12.582 秒，两端时间戳之间仍短约 9.49 秒。共享规划和事后探针另计。Terra 审核后的 `task show --history` 冷读各用 11.585 和 11.348 秒。两条路径交错，从第一条规划启动到第四次审核结束实际经过 489.61 秒。Terra 完整回执[^run-18] · Terra 命令与时间[^run-19] · Sonnet 命令与时间[^run-20]

**Terra v2 的接口差异可复现。** 审核项 `INCOME-ALIAS-MUTATION` 指向 `app/income.pl` 第 5–8 行。代码直接改写 Perl 参数别名以去除符号和前导零。两候选从真实分发器执行 `income +007 0008 -9 0` 均输出 `15\n`。把相同的四个字符串字面量直接传给 `main::ledger_income` 时，v1 返回 15，v2 因改写只读值在第 7 行退出 255。该直接调用是阅码后增加的诊断。独立 Opus 审核只收到注册测试材料，也识别出此问题。两臂还通过了后补的 30 位金额混合求和检查。v1 诊断[^run-21] · v2 诊断[^run-22] · v2 审核原件[^run-23] · 大整数期望与输出[^run-24]

**Sonnet 两臂均保留原 docstring，另通过 5/5 补充探针。** 补充探针覆盖极大正负数、布尔值和整数子类，核对返回值与精确类型。探针在 v2 候选生成后、查看任一候选代码前登记，两臂在正式审核后使用相同探针。预定主要验收仍为冻结卡、注册的 9 项用例和独立审核。探针登记[^run-25] · 两份候选及探针回执[^run-26]

### 模型用量与定位

下表为实施会话的提供方终态计数。输入列已含缓存，缓存读写列展示其中的组成。Codex 取单个会话最后一次累计 `total`，输出已含推理。Claude 取终态未缓存输入、缓存写入、缓存读取和输出之和。Codex 的 `last.inputTokens` 峰值单列，Claude 未提供可比峰值。原生日志计量、序号及 SHA-256[^run-27]

| 实施臂 | 提示 UTF-8 字节 | 含缓存输入 | 缓存读 | 缓存写 | 输出 | 实施总 token | 单次输入观测峰值 | 首次成功编辑前只读调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Terra v1 | 17,092 | 40,389 | 26,496 | 0 | 389 | 40,778 | 13,911 | 1 |
| Terra v2 | 9,710 | 44,702 | 40,832 | 0 | 563 | 45,265 | 11,878 | 2 |
| Sonnet v1 | 11,463 | 32,901 | 26,638 | 6,257 | 763 | 33,664 | 未知 | 1 |
| Sonnet v2 | 5,933 | 25,092 | 16,494 | 8,592 | 654 | 25,746 | 未知 | 1 |

Terra 两臂都用一条命令读取 `app/amount.pl`、`bin/ledger.pl`、`checks/ledger.pl`，v2 在此之前多用一次 `pwd` 和 `rg` 枚举路径。Sonnet 两臂均先读取 `preview.py` 再写入。Terra 实施请求 `gpt-6.1-terra medium`，实际型号与档位未知。Sonnet 实施请求 `claude-sonnet-5-5 high`，两臂均实报该型号，实际档位未知。Sonnet v2 写入缓存较多，即使总 token 较少，客户端的实施列表价估算仍从 v1 的 0.03533 美元升至 0.04257 美元。实际账单与计费请求数未知。Sonnet 原生计量与口径[^run-28]

按原生日志从实施请求到宿主收到首次成功编辑的完成事件，Terra v1/v2 为 11.148 / 13.812 秒，Sonnet v1/v2 为 4.306 / 3.178 秒。此间包含模型思考和工具交互。各只读调用的起止事件与接收时间均可从原生日志定位。四臂首次编辑事件[^run-27]

### 共享规划及分提供方总账

| 路径 | 同卡只执行一次的准备 | Codex token | Claude token | 共享命令秒 |
| --- | --- | ---: | ---: | ---: |
| Sol → Terra | `gpt-6.2-sol high` 项目规划 48,866、拆卡 36,617，`claude-opus-5-5 high` 独立审卡 42,093 | 85,483 | 42,093 | 101.963 |
| Opus → Sonnet | `claude-opus-5-5 high` 草拟 40,572，`gpt-6.1-terra high` 独立审卡 41,936 | 41,936 | 40,572 | 48.627 |

| 实施臂 | 臂内 Codex token | 臂内 Claude token | 含一份共享规划的 Codex token | 含一份共享规划的 Claude token |
| --- | ---: | ---: | ---: | ---: |
| Terra v1 | 40,778 实施 | 107,529 审核 | 126,261 | 149,622 |
| Terra v2 | 45,265 实施 | 109,497 审核 | 130,748 | 151,590 |
| Sonnet v1 | 91,518 审核 | 33,664 实施 | 133,454 | 74,236 |
| Sonnet v2 | 70,616 审核 | 25,746 实施 | 112,552 | 66,318 |

真实会话共 13 个，含 5 次共享规划或审卡、4 次首次实施、4 次候选审核，各一次尝试。13 份环境探测记录单列。注册测试在工作台命令沙箱执行，专项及事后诊断直接执行固定命令，均为零模型轮次。Terra 的本地目标确认另用 0.168 秒。按提供方汇总整个试跑、每份共享规划只计一次，Codex 为 **375,596 token**，Claude 为 **359,101 token**。Claude 各席实报相应型号，Codex 会话可核对请求型号，实际型号未知。两家的 token 单位及缓存计价分别解读。分提供方总账与原始证据索引[^run-27]

### 第一轮结束时的 C 阶段决定

**两条路径均保留 v1 默认，v2 继续显式选择。此次不启动 C 阶段的三项开发。** Terra v2 的提示较短，但实施多用 4,487 token、多花 2.947 秒，并出现一个可复现的接口缺陷。Sonnet v2 的实施少用 7,918 token，注册测试和审核均通过，从实施启动到审核结束约快 4.70 秒。每条路径仅一张卡、每个版本仅一次，顺序、提供方缓存与审核行为都会影响观测。尚无独立任务重复证据支持默认切换。

- **宿主阅读指针**的触发条件尚未出现。Terra v2 多一次枚举，最终读取与 v1 相同的三个文件。Sonnet 两臂都直接找到目标。
- **规划模板**继续沿用现有版本。两臂都收到冻结的函数名、签名与分发器约定。Terra v2 的差异已定位到参数别名写入，当前证据无法归因于规划或交接遗漏。
- **普通重试反馈**缺少适用样本。四臂均首轮交付，T57 历史上授权的正式返工单独保留。

结案时，当前 checkout 的 154 份已登记工作台源文件与开跑前的 SHA-256 全部相符。复跑冻结历史与短交接两组测试，20 项通过。配对审计与原生用量两份 JSON 均逐字节重建一致。

离线复核时，在验收目录运行 `python3 -B verify_pairing.py` 可重新比对冻结输入、Git 对象、测试和审核绑定。`python3 -B metrics.py` 从原生 CLI 日志重新生成计数。两项都无需模型额度。本次没有 FeatureBench 实例清单，评分直接使用各卡冻结的产品检查。后续外部数据集沿用已有导出入口。配对复核脚本[^run-29] · 原生计量脚本[^run-30] · [FeatureBench 导出说明](featurebench.md)

## 第二张普通卡的反序实机复验

选取工作台自身 T-0078 补丁审阅中的行尾解析缺陷。输入采用历史修复父版本 `813e779e` 的全部 1,193 个 Git 条目，另加冻结规则和独立测试，以 `4907ee0f` 建立无远端的实验基线。产品的 DiffView 调用 `frontend/src/diff/parse.ts` 的 `parseDiff`。验收要求不同物理行尾下的文件、元数据、内容和行号一致，只能改这个解析器。注册检查直接执行产品 TypeScript。基线通过 4/12，历史修复通过 12/12。独立盲测在两臂启动前冻结，基线 0/6，历史修复 6/6。两组检查均覆盖 CRLF 和混合行尾。此次产品验收的边界是解析结果。产品来源、冻结范围与检查[^run-31] · 预登记[^run-32] · 盲测程序[^run-33]

原始需求让同一对字节 `0D 0A` 可以解释为物理 CRLF 行尾，也可以解释为内容末尾的 CR 加一个 LF 行尾。Opus 两次实时草拟、Terra 两次独立审卡，均要求修订。当时尚未实施。实验负责人依照历史产品行为与已冻结的验收，明确这对字节按物理行尾处理，保留行内 CR，再用同一基线新建规划。第三次实时草拟和复核通过，两个实施臂共用这份卡。首次未通过的准备计入总账。要求澄清与时间[^run-34] · 两份库及共享规划标识[^run-35]

第一张普通卡按 v2→v1 运行，此卡按 **v1→v2** 运行。正常工作台 CLI 在相同规范路径下分别绑定任务。两臂的草拟席为 Opus high，审卡与候选审核均请求 Terra high，实施均请求 Sonnet high。实施与审核期限各 300 秒、宽限 2 秒，注册测试期限为 60 秒、宽限 2 秒。每臂只给一次首次实施，关闭自动返工。现场规划、实施和审核使用真实 CLI。第二张卡的工作台固定了当时 154 份源码及卡 schema，后续本地拓扑开发独立进行。代码树、数据库、归属、运行 ID、绑定时间和原生会话独立，两臂的实质输入逐项一致。工作台源码摘要[^run-36] · 模型与工具登记[^run-37]

### 结果与总账

历史缺陷编号为 T-0078。实时 Opus 为这轮冻结卡分配了 `T-0077`。两个首候选分别为 `5398391b` 和 `fa40203d`，各自以同一基线为直接父提交，只修改 `frontend/src/diff/parse.ts`。两者都通过注册检查 **12/12**、独立盲测 **6/6**，独立代码审核均返回 `ready`、零发现，实际非预期返工均为 **0**。两份 Git 树不同。两臂候选、实际补丁、测试与审核[^run-38] · v1 盲测[^run-39] · v2 盲测[^run-40]

| 本次普通卡 | 提示字节 | Sonnet 未缓存输入 / 缓存读 / 缓存写 / 输出 | 实施 token | 实施估价（美元） | 实施 / 独立测试 / 独立审核（秒） | 实施启动到审核结束（秒） |
| --- | ---: | --- | ---: | ---: | --- | ---: |
| v1（先） | 14,234 | 6 / 31,580 / 10,886 / 1,436 | 43,908 | 0.0610740 | 84.628 / 87.344 / 56.606 | 229.079 |
| v2（后） | 9,062 | 6 / 26,822 / 7,868 / 964 | 35,660 | 0.0438062 | 74.210 / 75.637 / 68.699 | 219.011 |

两臂均在首次成功编辑前读取一次目标文件。从宿主发送实施请求到收到成功编辑回执，v1、v2 分别为 5.344、5.225 秒。表中各阶段取 CLI 命令实际耗时，末列按首尾 UTC 回执计算，包含命令间隔。两臂命令耗时合计分别为 228.578、218.547 秒。计入一次全部共享准备后，命令耗时分别为 548.188、538.156 秒。实验从首次草拟到第二臂审核结束实际经过 928.615 秒，含规格澄清、两套环境绑定及调度间隔。逐命令 UTC 回执[^run-41] · 用量、编辑回执和计算定义[^run-42]

| 提供方口径 | Claude token | Codex token | Claude 含缓存列表估价（美元） | 命令耗时（秒） |
| --- | ---: | ---: | ---: | ---: |
| 初版共享准备，两次草拟、两次审卡 | 346,839 | 74,592 | 0.6548642 | 193.611 |
| 澄清版共享准备，一次草拟、一次审卡 | 239,895 | 34,439 | 0.4020000 | 125.999 |
| v1 另加的实施、测试、审核 | 43,908 | 92,254 | 0.0610740 | 228.578 |
| v2 另加的实施、测试、审核 | 35,660 | 116,814 | 0.0438062 | 218.547 |
| v1 单独完成此卡，含全部准备 | 630,642 | 201,285 | 1.1179382 | 548.188 |
| v2 单独完成此卡，含全部准备 | 622,394 | 225,845 | 1.1006704 | 538.156 |
| 本次实际试验，全部准备仅计一次 | **666,302** | **318,099** | **1.1617444** | **766.734** |

十个真实模型会话各计一次。Claude 总数为未缓存输入、缓存写、缓存读与输出之和，美元列取客户端对应型号的含缓存列表价估算。Codex 取每个会话最后一次累计总量，含缓存输入和推理输出。Claude 实报型号符合所选 Opus/Sonnet。Codex 的实际型号、所有席位的实际推理档位、Codex 金额及实际账单未知。第二张卡的 v2 少用 8,248 个实施 token，但后续 Codex 审核多用 24,560 个 token。两家分别按各自口径解释；完整流程的成本节省尚无证据。按提供方与会话的总账[^run-42] · 离线重算[^run-43]

### 两张普通卡合看与采用范围

**建议在 Opus 草拟、Sonnet 实施，且目标明确、范围单一、能独立测试的普通卡上优先采用 v2。** 两张独立卡在对调先后顺序后均首轮达标，均无非预期返工。页数钳位卡的实施用量少 23.5%，从实施启动到审核结束快 4.695 秒；补丁解析卡少 18.8%，同口径快 10.067 秒。第一张卡的 Sonnet 含缓存实施估价上升，第二张下降。每卡每版仅一次、仅两个窄范围任务，缓存、独立审核行为与共享宿主负载都会影响观测。本轮交付采用判断，现有手动选择入口可显式使用 v2，自动按角色选格式留待独立变更。第一张普通卡[^run-26] · 第二张普通卡[^run-38]

Sol 拆、Terra 实施的委派卡保留 v1 默认。其 v2 实施多用 4,487 token，并有可复现的参数别名问题。新实现支持的其他拓扑也沿用现有默认值，各组合的实机收益仍待各自证据。六臂按**任务类型、实际选定的规划者、末层实际选定的实施者、实施模板版本**归档，同时区分请求型号与提供方实报型号。项目顾问可单选或并用；六臂的测量边界止于各自有记录的模型。[六臂可复核索引](handoff-live-trials.json)

**C 阶段三项均暂缓。** 两张普通卡的两版都一次读取正确文件。补丁卡的准备开销主要来自原需求给同一字节序列赋予了两种含义，独立审卡在实施前捕获。六臂均未产生普通实施重试，登记的 T57 历史返工有独立授权。现有证据未达到增加宿主阅读指针、改规划模板或增加普通重试反馈的触发条件。

## 两层与三层委派的实现与离线验收

| 业务层级 | 拆阶段卡 | 各叶卡的实施席 | 默认独立审卡 |
| --- | --- | --- | --- |
| 三层委派 | 中层 Sol 或 Opus | Terra 或 Sonnet | Sol 拆由 Opus 审，Opus 拆由 Sol 审 |
| 两层委派 | 顶层 Astra 或 Fable | Sol 或 Opus | Astra 拆由 Opus 审，Fable 拆由 Sol 审 |

顶层项目咨询可选择 Fable、Astra 或两者，正式项目计划由选定的一位生成。两层下 Fable 可以拆多张卡交给 Opus，两个业务角色就能衔接，无须安排 Terra/Sonnet 实施席。两种委派均按叶卡所属基线的冻结规则限制可选型号和路径，均支持单张领取、先审后实施、批量、按原席位重试、上游变化后的重冻。下游阶段读取已通过独立测试与审核的集成候选及 `StageIntegrationProof`。原有直接模式仍由 Sol 拟一张阶段卡并实施。[配置与正常入口示例](workbench.md) · [角色选择和冻结规则校验](../src/multi_agent/core/project_roles.py) · [依赖与重冻用例](../tests/unit/test_project_delegation_dependencies.py) · [下游集成证明用例](../tests/unit/test_project_delegation_flow.py)

阶段第一次预留事务即保存拆卡席与审卡席。恢复、叶卡投影、重冻、详情和列表均使用当时的 `PlanningInput.draft_request`，可恢复首次预留后中断的 Fable，也可恢复 PM 修改后顶层 `planner_request` 为空的项目。原 Sol 请求和历史直接实施继续可读。HTTP 与 CLI 列表、重启后的详情回显同一拓扑。重复启动时仍传既有的 `mode=delegate`，仅重送原拆卡者、省略拓扑即可读回同一条记录。与已冻结角色冲突的请求在 HTTP 入口返回 409。两层时间线将 Sol/Opus 显示在中层实施席，其他实际出现的审核席按其记录展示。[CLI 八种拆卡与实施组合](../tests/unit/test_project_delegation_roles.py) · [HTTP、CLI、停启、批量与重复提交](../tests/unit/test_web_project_flow.py) · [时间线](../frontend/src/stage/weave.ts)

Claude 旧拆卡请求把单卡 schema 的 `$defs` 放在数组元素里，实际 CLI 在解析 `--json-schema` 时找不到根引用 `#/$defs/task_id`。已在 Claude 的发送参数上将定义移到根级。两份合法卡可解析，错误编号及其他非法样本会拒绝。禁网运行真实 Claude 二进制时，旧参数在 schema 校验报错，修正参数通过编译并进入鉴权。本项验证覆盖参数和 schema；新路由的模型输出采用离线传输夹具回归。历史 T67 的真实数据库冷读已核对原提示、上下文 schema、调用清单及 Codex 原始参数。[CLI 参数用例](../tests/unit/test_split_wire_schema.py) · 旧参数现场错误[^run-44] · 新参数现场诊断[^run-45] · T67 冷读取证[^run-46]

浏览器使用实际 HTTP 服务、SQLite 和 Git，以及可复现的替代模型 CLI。三条 Chromium 场景覆盖直接实施、默认三层和两层 Fable→Opus 的独立审卡、两张子卡并行、集成测试、审核与接受。八种拆卡与实施模型配对均从工作台 CLI 创建的 Fable 顶层计划启动，包括 Fable→Sol→Sonnet。HTTP 另覆盖 Fable+Astra 双顾问、Fable 定稿、PM 修订后再选两层或三层。真实提供方效果采用上文三张卡的配对结果。四组 API 样本独立重录两次，273 份中 18 份随拓扑、角色或规则字段更新，原有动态日志大小保留。[浏览器领取与集成场景](../frontend/e2e/claim.spec.ts) · [HTTP 样本](web-api/samples/) · [比较规则](../tests/unit/test_web_offline_samples.py)

前端 TypeScript、ESLint、生产构建和 131 项 Vitest 全部通过。浏览器本轮三份回执记录了 19、1、17 个作业，锁违规均为 0。另对重复 `start` 省略拓扑的运行中页面做了定向复验。三份本轮浏览器回执及摘要[^run-47] · [运行中泳道回归](../frontend/src/stage/derive.test.ts)

11 月 30 日完成本轮后端全量验证。`scripts/verify.sh` 的 Ruff、格式、mypy、**3,607 项单元测试**及 **77 项回放**均通过。全量回归运行期间，重复领取的 HTTP/CLI 共用解析、冻结冲突预检及顶层 Fable 组合用例完成收尾，另以最终代码复跑相应的 36 项入口检查、4 个覆盖八种配对的参数化用例，以及 lint、format、typecheck，均通过。两份实机摘要和六臂索引也已离线逐字节重建。后端全量运行日志[^run-48] · 六臂索引重建脚本[^run-49]

[^run-1]: `handoff-route-20261130/summary.json`
[^run-2]: `handoff-route-20261130/verification/final-checks.json`
[^run-3]: `handoff-tier-boundary-20261130/audit-after.json`
[^run-4]: `handoff-tier-boundary-20261130/entry-and-repair.json`
[^run-5]: `handoff-tier-boundary-20261130/browser/final/task-evidence.json`
[^run-6]: `handoff-tier-boundary-20261130/final-unit-results.json`
[^run-7]: `handoff-tier-boundary-20261130/unit-runtime-suite.log`
[^run-8]: `handoff-tier-boundary-20261130/mixed-tier-flow.log`
[^run-9]: `handoff-tier-boundary-20261130/static-replay.log`
[^run-10]: `handoff-tier-boundary-20261130/web-frontend.json`
[^run-11]: `handoff-effort-20261130/compat-max/standalone-high-followup/report.md`
[^run-12]: `handoff-ab-20261129/trial-protocol.json`
[^run-13]: `handoff-ab-20261129/terra/goal.txt`
[^run-14]: `handoff-ab-20261129/sonnet/requirements.txt`
[^run-15]: `handoff-ab-20261129/terra/predeclared.json`
[^run-16]: `handoff-ab-20261129/sonnet/registration.json`
[^run-17]: `handoff-ab-20261129/pairing-audit.json`
[^run-18]: `handoff-ab-20261129/terra/result.json`
[^run-19]: `handoff-ab-20261129/terra/commands.jsonl`
[^run-20]: `handoff-ab-20261129/sonnet/cli/`
[^run-21]: `handoff-ab-20261129/terra/v1/diagnostics.json`
[^run-22]: `handoff-ab-20261129/terra/v2/diagnostics.json`
[^run-23]: `handoff-ab-20261129/terra/v2/review.json`
[^run-24]: `handoff-ab-20261129/terra/v2/supplement.json`
[^run-25]: `handoff-ab-20261129/sonnet/supplementary-oracle.json`
[^run-26]: `handoff-ab-20261129/sonnet/result.json`
[^run-27]: `handoff-ab-20261129/metrics.json`
[^run-28]: `handoff-ab-20261129/sonnet/README.md`
[^run-29]: `handoff-ab-20261129/verify_pairing.py`
[^run-30]: `handoff-ab-20261129/metrics.py`
[^run-31]: `handoff-ab-opus-02-20261129/sonnet/card-protocol.md`
[^run-32]: `handoff-ab-opus-02-20261129/trial-protocol.json`
[^run-33]: `handoff-ab-opus-02-20261129/qa/holdout.mjs`
[^run-34]: `handoff-ab-opus-02-20261129/sonnet/protocol-amendment.json`
[^run-35]: `handoff-ab-opus-02-20261129/sonnet/planning-fork.json`
[^run-36]: `handoff-ab-opus-02-20261129/workbench/identity.json`
[^run-37]: `handoff-ab-opus-02-20261129/sonnet/registration.json`
[^run-38]: `handoff-ab-opus-02-20261129/sonnet/result.json`
[^run-39]: `handoff-ab-opus-02-20261129/qa/v1.json`
[^run-40]: `handoff-ab-opus-02-20261129/qa/v2.json`
[^run-41]: `handoff-ab-opus-02-20261129/sonnet/cli/`
[^run-42]: `handoff-ab-opus-02-20261129/metrics.json`
[^run-43]: `handoff-ab-opus-02-20261129/metrics.py`
[^run-44]: `handoff-ab-opus-02-20261129/split-schema-compatibility/legacy-diagnostic.json`
[^run-45]: `handoff-ab-opus-02-20261129/split-schema-compatibility/fixed-diagnostic.json`
[^run-46]: `handoff-ab-opus-02-20261129/split-schema-compatibility/t67-cold-replay.json`
[^run-47]: `handoff-ab-opus-02-20261129/topology-checks/browser/summary.json`
[^run-48]: `handoff-ab-opus-02-20261129/topology-checks/backend.log`
[^run-49]: `handoff-ab-opus-02-20261129/catalog_trials.py`
