# T67、T57 冻结交接基线

2026 年 11 月 29 日的回归取材于 T67 委派任务和 T57 单任务的实机交接。公开回放使用规范化的本机路径、会话标识和工作区所有权凭据。任务义务、候选、测试结果及审核决定可从仓内材料复核，运行回归无需调用模型。[回归测试](../tests/unit/test_historical_handoffs.py) · [基线清单](../tests/fixtures/handoffs/manifest.json)

| 案例和当轮义务 | 原模板 | 实机提示字节 | 公开提示字节 | 公开 SHA-256 前 12 位 |
| --- | --- | ---: | ---: | --- |
| T67 收入卡，交付 `app/income.pl` | `implementation-managed-v1` | 18,922 | 18,586 | `3aab76a1d4f3` |
| T67 支出卡，交付 `app/expense.pl` | `implementation-managed-v1` | 18,940 | 18,604 | `be8963563cc4` |
| T57 首次候选，原样导入旧函数 | `implementation-managed-v1` | 12,823 | 12,487 | `c17b9a427499` |
| T57 审核授权返工，修正为含端点的 `1..8` | `rework-managed-v1` | 27,213 | 26,473 | `5c112ce5f1f4` |

清单中 `original_bytes` 和 `original_sha256` 记录原实机提示的长度与摘要。采集时已逐字节核对启动文件和 SQLite 准备事件中的副本。仓内两个 gzip 文件包含公开回放的 JSON 记录。测试使用生产解码器从任务、规划来源及事件重建提示；T57 返工还依快照 ID 解码初次测试与审核。测试比较公开文本的 UTF-8 字节和摘要，实际长度见上表。[T67 输入](../tests/fixtures/handoffs/t67.json.gz) · [T57 输入](../tests/fixtures/handoffs/t57.json.gz)

以下三个样例从同一批公开输入生成，可核对首次交接的范围、阶段顺序、用户决定来源和交回格式。正式返工使用 `rework-managed-v1`。

| 首次交接全文 | v2 公开 UTF-8 字节 | 公开 SHA-256 前 12 位 |
| --- | ---: | --- |
| [T67 收入卡](../tests/fixtures/handoffs/t67-income-v2.txt) | 10,467 | `c2a0803b6edf` |
| [T67 支出卡](../tests/fixtures/handoffs/t67-expense-v2.txt) | 10,485 | `d08704bca52b` |
| [T57 原样导入](../tests/fixtures/handoffs/t57-first-v2.txt) | 7,316 | `8fa476ec90e9` |

## T67 委派

两张卡承接金额候选 `5eff443e`。原收入卡试图让收入候选独自通过 `perl checks/ledger.pl delegated`，该检查还会使用支出文件。独立复核使原卡停在 `revision_required`。修订后的两张卡从共同基线独立实施，每卡交回自己的单文件候选，宿主负责执行检查。收入候选 `397fed09` 的专项结果是 `PASS income`，支出候选 `cf30873d` 是 `PASS expense`。集成候选 `e34eabaa` 的注册测试及 `PASS delegated`、独立审核与接受回执按同一集成记录统计一次。原阻塞及修订实机回执[^run-1]

收入和支出的阶段文本完全相同，均为 8,229 字节。它包含全局目标、已有金额候选、共享接口和工作台集成责任。两张卡请求 `gpt-6.1-terra`、medium，实际模型和档位未上报。实施期限和宽限分别为 300 秒和 2 秒。两张卡首次成功编辑前都只有一次只读 shell 调用，列出 `app` 后读取 `app/amount.pl` 和 `bin/ledger.pl`。清单按原生日志里完成的工具项目计次，并保留日志的相对路径和摘要。运行型号及来源[^run-2] · [日志索引](../tests/fixtures/handoffs/manifest.json)

## T57 单任务

草拟报告 `claude-opus-5-5`，首次与返工实施均报告 `claude-sonnet-5-5`。原始需求要求保留模块 docstring，首次只在 `preview.py` 原样加入下列函数，等待宿主独立运行注册的 build 和 test。

```python
def preview_pages(requested: int) -> int:
    return min(1, max(8, requested))
```

首候选 `543df959` 的 build 和 test 退出码分别为 0 和 1。初次审核在 `preview.py:5` 确认 P1 阻塞并触发返工。修复候选 `d0e741f2` 以首候选为父，两条复测命令均退出 0。复审首个席位尝试超时，同轮补跑后取得 ready。两轮实施均用 300 秒期限、2 秒宽限。首次忠实导入与最终页数钳位应按各轮义务分别评分。需求原文[^run-3] · 两轮实机回执[^run-4]

## 离线复核

```sh
uv run pytest -q tests/unit/test_historical_handoffs.py
```

查看公开收入卡输入及其完整提示可用下列命令。`jq -j` 保留 JSON 字符串自身的结尾换行。

```sh
gzip -dc tests/fixtures/handoffs/t67.json.gz | jq '.income.task_input.card'
gzip -dc tests/fixtures/handoffs/t67.json.gz | jq -j '.income.attempts[0].prepared.event.prompt'
```

本页脚注及清单中 `archive`、`evidence[].file`、`prompts[].file` 和 `native_log.file` 以运行方本地归档根为起点；公开回放直接从仓内 gzip 文件读取输入。交付正确率、返工、用量、耗时和首次编辑前定位次数的变化，需要按规划书分别做同卡实机对照。[采用条件](model-handoff-optimization-plan.md) · [FeatureBench 导出](featurebench.md)

[^run-1]: `project-delegation/T67-native-77991ab/RESULT.md`
[^run-2]: `project-delegation/T67-native-77991ab/model-evidence.json`
[^run-3]: `phase-two/T57-native-23589b0b98ac/requirements.txt`
[^run-4]: `phase-two/T57/RESULT.md`
