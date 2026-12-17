import { expect, test, type Page } from '@playwright/test';
import type { ImplementationAttempt, RoleRequest } from '../src/api/types';
import { checkSessionLog, sessionArtifacts, sessionResource } from './session-logs';
import { act, ASTRA, jobRequest, NetworkLog, OfflineEnv, expectRole, readback, refreshEnvironments } from './support';

interface Attempt {
  request: {
    template_selection?: ImplementationAttempt['request']['template_selection'];
    worktree: string;
    decision: {
      requested: RoleRequest | null;
      choice: RoleRequest;
      reason: string;
      selection_history: { choice: RoleRequest; outcome: string }[];
    };
  };
  runtime: { reported_model: string | null; reported_effort: string | null; failure_category: string | null };
  events: {
    kind: string;
    dispatch_policy?: { requested: RoleRequest | null; fallbacks: RoleRequest[] };
  }[];
  usage_evidence: { source: string; counts: Record<string, number> } | null;
  runtime_reroutes: { source: string; from_model: string; to_model: string; reason: string }[] | null;
}

interface TaskReadback {
  phase: string;
  verification: string;
  candidate: string | null;
  attempts: Attempt[];
}

async function openPlan(page: Page, origin: string, id: string) {
  await page.getByRole('link', { name: '单卡', exact: true }).click();
  await page.getByLabel('规划运行 ID', { exact: true }).fill(id);
  await page.getByRole('button', { name: '打开规划', exact: true }).click();
  await expect(page).toHaveURL(origin + '/task-plans/' + id);
}

async function taskReadback(page: Page, url: string) {
  return readback<TaskReadback>(page, url.replace('/tasks/', '/api/resources/task/') + '?implementation=1');
}

function preparation(attempt: Attempt) {
  return attempt.events.find((event) => event.kind === 'task_execution_prepared')?.dispatch_policy;
}

function attemptView(page: Page, number: number) {
  return page.getByRole('list', { name: '实施尝试' }).locator(':scope > li').filter({
    has: page.getByText(`第 ${number} 次实施`, { exact: true }),
  });
}

test('独立单卡限流后用同一 Astra 配置重试，保留实施证据并拒绝降级', async ({ page }) => {
  const env = await OfflineEnv.start('task-evidence');
  const net = new NetworkLog(page);
  try {
    const plans = env.standalonePlans!;
    await page.goto(env.url);
    await openPlan(page, env.url, plans.codex);
    await refreshEnvironments(page);
    await expectRole(page, '实施模型');
    await expect(page.getByRole('button', { name: '添加备选' })).toHaveCount(0);

    await page.getByRole('combobox', { name: '实施交接模板', exact: true }).selectOption('v2');
    const firstRequest = jobRequest(page, 'task.run');
    await act(page, '开始实施');
    expect((await firstRequest).postDataJSON().args).toEqual({
      planning_run_id: plans.codex, implementation_template: 'v2',
      implementation: ASTRA,
    });
    await expect(page).toHaveURL(/\/tasks\//);
    const codexTask = page.url();
    const failed = await taskReadback(page, codexTask);
    expect(failed.phase).toBe('failed');
    expect(failed.attempts).toHaveLength(1);
    expect(failed.attempts[0]!.request).toMatchObject({ prompt_template_version: 'implementation-handoff-v2', template_selection: { request: 'v2', reason: 'explicit' } });
    await expect(attemptView(page, 1)).toContainText('implementation-handoff-v2');
    expect(preparation(failed.attempts[0]!)).toMatchObject({ requested: ASTRA, fallbacks: [] });
    expect(failed.attempts[0]!.runtime.failure_category).toBe('rate_limited');
    expect(failed.attempts[0]!.usage_evidence).toBeNull();
    expect(failed.attempts[0]!.runtime_reroutes).toBeNull();
    await expect(attemptView(page, 1)).toContainText(failed.attempts[0]!.request.worktree);
    await expect(attemptView(page, 1)).toContainText('未确认');
    await expect(page.getByRole('button', { name: '添加备选', exact: true })).toHaveCount(0);

    const retryRequest = jobRequest(page, 'task.retry');
    await act(page, '重试实施');
    expect((await retryRequest).postDataJSON().args).toEqual({ planning_run_id: plans.codex });
    await expect(page).toHaveURL(codexTask);
    const completed = await taskReadback(page, codexTask);
    expect(completed).toMatchObject({ phase: 'awaiting_delivery', verification: 'verified' });
    expect(completed.candidate).toMatch(/^[a-f0-9]{40}$/);
    expect(completed.attempts).toHaveLength(2);
    const first = completed.attempts[0]!;
    const second = completed.attempts[1]!;
    expect(first).toEqual(failed.attempts[0]);
    expect(second.request.worktree).not.toBe(first.request.worktree);
    expect(second.request).toMatchObject({ prompt_template_version: 'implementation-handoff-v2', template_selection: { reason: 'frozen_retry' } });
    expect(preparation(second)).toEqual(preparation(first));
    expect(second.request.decision).toMatchObject({
      requested: ASTRA, choice: ASTRA, reason: 'explicit_request',
      selection_history: [{ choice: ASTRA, outcome: 'selected_request' }],
    });
    expect(second.runtime).toMatchObject({ reported_model: null, reported_effort: null });
    expect(second.usage_evidence).toMatchObject({
      source: 'thread/tokenUsage/updated',
      counts: { 'total.inputTokens': 31, 'total.totalTokens': 44, 'last.totalTokens': 27 },
    });
    expect(second.runtime_reroutes).toEqual([]);

    const postsBeforeReload = net.posts().length;
    await page.reload();
    await expect(page).toHaveURL(codexTask);
    for (const [number, worktree] of [first, second].map((item, index) => [index + 1, item.request.worktree] as const)) {
      await expect(attemptView(page, number)).toContainText(worktree);
    }
    const visible = attemptView(page, 2);
    for (const text of ['请求', '工作台选择', '运行时报告', '冻结备选链', '用量', ASTRA.model, 'ultra', '未确认', '无备选', '采用指定模型', '44']) {
      await expect(visible).toContainText(text);
    }
    expect(net.posts().length).toBe(postsBeforeReload);
    expect(await taskReadback(page, codexTask)).toEqual(completed);
    const codexSessions = await sessionResource<TaskReadback>(page, env.url, 'task', codexTask.split('/').at(-1)!);
    expect(codexSessions.artifacts.some((artifact) => artifact.coordinates?.implementation_attempt === 1)).toBe(false);
    const unsealed = page.locator('.session-log-group').filter({ has: page.getByRole('heading', { name: '实施尝试 1', exact: true }) });
    await expect(unsealed.getByText('没有可验证的会话日志。', { exact: true })).toBeVisible();
    const retryLog = await checkSessionLog(page, env.url, sessionArtifacts(codexSessions, { implementation_attempt: 2 }), ASTRA.model);

    await openPlan(page, env.url, plans.claude);
    await expectRole(page, '实施模型');
    const jobIds = async () => {
      const r = await page.request.get(`${env.url}/api/jobs`);
      expect(r.ok()).toBeTruthy();
      return ((await r.json()).items as { job_id: string }[]).map((job) => job.job_id).sort();
    };
    const before = await jobIds();
    const rejected = [];
    for (const args of [
      { planning_run_id: plans.claude, implementation: { ...ASTRA, model: 'gpt-6.2-astra' } },
      { planning_run_id: plans.claude, implementation: { ...ASTRA, effort: 'high' } },
      { planning_run_id: plans.claude, implementation: ASTRA, fallbacks: [{ provider: 'claude-code', model: 'claude-opus-5-5', effort: 'high' }] },
    ]) {
      const refused = await page.request.post(`${env.url}/api/jobs`, { headers: { Origin: env.url }, data: { action: 'task.run', args } });
      expect(refused.status()).toBe(400);
      rejected.push({ args, status: refused.status(), response: await refused.json() });
    }
    expect(await jobIds()).toEqual(before);
    const defaultRequest = jobRequest(page, 'task.run');
    await act(page, '开始实施');
    expect((await defaultRequest).postDataJSON().args).toEqual({ planning_run_id: plans.claude, implementation: ASTRA });
    await expect(page).toHaveURL(/\/tasks\//);
    const frontend = await taskReadback(page, page.url());
    expect(frontend).toMatchObject({ phase: 'awaiting_delivery', verification: 'verified' });
    expect(frontend.candidate).toMatch(/^[a-f0-9]{40}$/);
    const automatic = frontend.attempts[0]!;
    expect(automatic.request).toMatchObject({
      prompt_template_version: 'implementation-handoff-v2',
      template_selection: { request: 'auto', reason: 'auto_astra_v2', source_kind: 'ordinary', planner_model: ASTRA.model },
      decision: { requested: ASTRA, choice: ASTRA },
    });
    await expect(attemptView(page, 1)).toContainText('Astra 默认使用 v2 短交接');
    const sessions = await sessionResource<TaskReadback>(page, env.url, 'task', page.url().split('/').at(-1)!);
    const frontendLog = await checkSessionLog(page, env.url, sessionArtifacts(sessions, { implementation_attempt: 1 }), ASTRA.model);

    await net.ready();
    expect(net.lockViolations()).toEqual([]);
    if (process.env.WORKBENCH_E2E_EVIDENCE) await net.record('task-evidence', {
      result: 'passed',
      verified_ready_plans: plans,
      frozen_fallbacks: preparation(second)?.fallbacks,
      retry: second.request.decision, rejected,
      session_logs: { retryLog, frontendLog },
      codex: { candidate: completed.candidate, worktree: second.request.worktree, usage: second.usage_evidence, reroutes: second.runtime_reroutes },
      handoffs: { explicit: first.request.template_selection, frozen: second.request.template_selection, automatic: automatic.request.template_selection },
    });
  } catch (error) {
    if (process.env.WORKBENCH_E2E_EVIDENCE) await net.record('task-evidence', { result: 'failed', error: String(error) });
    throw error;
  } finally {
    await env.stop();
  }
});
