import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { Candidate, ImplementationAttempt, Job, PlanningView, ReviewRound, TaskView, Workspace } from '../api/types';
import { directStage } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { ReviewPage } from '../pages/ReviewPage';
import { TaskPage } from '../pages/TaskPage';
import { TaskPlanPage } from '../pages/TaskPlanPage';
import { fakeTransport } from './fake';
import { renderWithReadyWorkspace } from './ready-workspace';

const sol = { provider: 'codex', model: 'gpt-6.2-sol', effort: 'high' };
const terra = { provider: 'codex', model: 'gpt-6.1-terra', effort: 'low' };
const sonnet = { provider: 'claude-code', model: 'claude-sonnet-5-5', effort: 'low' };
const astra = { provider: 'codex', model: 'gpt-6.3-astra', effort: 'ultra' };
const candidates: Candidate[] = [
  { family: 'Astra', provider: 'codex', model: astra.model, efforts: ['ultra'] },
  { family: 'Sol', provider: 'codex', model: sol.model, efforts: ['high'] },
  { family: 'Terra', provider: 'codex', model: terra.model, efforts: ['high', 'low'] },
  { family: 'Sonnet', provider: 'claude', model: sonnet.model, efforts: ['high', 'low'] },
];
const workspace: Workspace = {
  repository: '/repo', target_branch: 'main', head: 'base', read_only: false,
  environments: { claude: null, codex: null },
  presets: {
    source: 'test', rules: {},
    roles: ['implementation', 'fallback'].map((id) => ({ id, label: id, families: [], candidates })),
  },
};
const plan: PlanningView = {
  planning_run_id: 'plan-1', task_run_id: null, phase: 'ready', verification: 'verified',
  card: { goal: 'Update the checked output' }, attempts: { draft: [], review: [] },
  next_action: { kind: 'run', detail: 'The reviewed plan is ready for implementation.' },
  dispatch_configurable: true,
};
const done: Job = {
  job_id: 'task-run-job', action: 'task.run', state: 'finished', exit_code: 0, result: {}, error: null,
};
const read = (kind: string, id: string, data: unknown) => ({ kind, id, data, artifacts: [] });

async function showPlan(record: PlanningView) {
  const post = vi.fn(() => ({ job_id: done.job_id, state: 'queued' }));
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': workspace, [`/jobs/${done.job_id}`]: done,
    '/resources/plan/plan-1': read('plan', 'plan-1', record),
  }, { '/jobs': post }));
  await jobs.init();
  await renderWithReadyWorkspace(<TaskPlanPage id="plan-1" />);
  await screen.findByText('Update the checked output');
  return post;
}

describe('已复核独立单卡的实施配置', () => {
  it.each([true, false])('requests Astra explicitly when allowed (override %s)', async (override) => {
    const post = await showPlan({
      ...plan, implementation_limits: { allowed_models: [astra.model, sol.model], default_requires_override: override },
    });
    expect(screen.getByRole('group', { name: '实施模型' }).textContent).toContain(astra.model);
    expect(screen.queryByRole('button', { name: '添加备选' })).toBeNull();
    fireEvent.change(screen.getByRole('combobox', { name: '实施交接模板' }), { target: { value: 'v2' } });
    const submit = screen.getByRole<HTMLButtonElement>('button', { name: '开始实施' });
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'task.run', args: {
      planning_run_id: 'plan-1', implementation: astra, implementation_template: 'v2',
    } }));
    await jobs.waitFor(done.job_id);
  });

  it.each([{ allowed: [] }, { allowed: [sol.model] }])('disables execution when Astra is outside the frozen rules $allowed', async ({ allowed }) => {
    await showPlan({ ...plan, implementation_limits: { allowed_models: allowed, default_requires_override: true } });
    expect(screen.getByText(/冻结规则未允许此模型/)).toBeTruthy();
    expect((screen.getByRole('button', { name: '开始实施' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('button', { name: '添加备选' })).toBeNull();
  });

  it.each(['auto', 'v1', 'v2'])('submits an explicit %s handoff independently of the model settings', async (choice) => {
    const post = await showPlan(plan);
    const picker = screen.getByLabelText('实施交接模板');
    fireEvent.change(picker, { target: { value: choice } });
    const submit = screen.getByRole<HTMLButtonElement>('button', { name: '开始实施' });
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'task.run', args: { planning_run_id: 'plan-1', implementation: astra, implementation_template: choice } }));
    await jobs.waitFor(done.job_id);
  });

  it('requests Astra with no fallbacks when the form is left empty', async () => {
    const post = await showPlan(plan);
    const submit = screen.getByRole<HTMLButtonElement>('button', { name: '开始实施' });
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'task.run', args: { planning_run_id: 'plan-1', implementation: astra } }));
    await jobs.waitFor(done.job_id);
  });

  it('does not offer configuration without the server capability and links an existing task', async () => {
    await showPlan({ ...plan, dispatch_configurable: undefined, task_run_id: 'task-1' });
    expect(screen.queryByRole('button', { name: '开始实施' })).toBeNull();
    expect(screen.getByRole('link', { name: '实施详情' }).getAttribute('href')).toBe('/tasks/task-1');
  });
});

it('separates attempted dispatch, reported usage and runtime reroutes for each implementation attempt', async () => {
  const attempts: ImplementationAttempt[] = [
    {
      request: { kind: 'task_attempt_started', worktree: '/repo-data/old/workspace', decision: { choice: sol, requested: sol }, started_at: null },
      runtime: { number: 1, status: 'failed', reported_model: null, reported_effort: null },
    },
    {
      request: {
        kind: 'task_attempt_started', worktree: '/repo-data/new/workspace', started_at: null,
        prompt_template_version: 'implementation-handoff-v2',
        template_selection: { source_kind: 'ordinary', planner_provider: 'claude', planner_model: 'claude-opus-5-5', reported_planner_model: null, request: 'v2', reason: 'frozen_retry' },
        decision: {
          choice: terra, requested: sol, reason: 'enabled_ordered_fallback',
          selection_history: [{ choice: sol, outcome: 'known_unavailable' }, { choice: terra, outcome: 'selected_request' }],
        },
      },
      runtime: { number: 2, status: 'succeeded', reported_model: null, reported_effort: null, result: { outcome: 'completed', required_paths: [], summary: 'Changed calc.py only.' } },
      events: [{ kind: 'task_execution_prepared', dispatch_policy: { fallbacks: [sonnet, terra] } }],
      usage_evidence: { source: 'thread/tokenUsage/updated', counts: { 'total.inputTokens': 36, 'last.inputTokens': 9, 'last.outputTokens': 0 } },
      runtime_reroutes: [{ source: 'model/rerouted', from_model: 'original', to_model: 'rerouted', reason: 'highRiskCyberActivity' }],
    },
    {
      request: {
        kind: 'task_rework_started', decision: { choice: sonnet, requested: null }, started_at: null,
        prompt_template_version: 'rework-managed-v1',
        template_selection: { source_kind: 'ordinary', planner_provider: 'claude', planner_model: 'claude-opus-5-5', reported_planner_model: 'reported-opus', request: null, reason: 'formal_rework' },
      },
      runtime: {
        number: 3, status: 'succeeded', reported_model: 'claude-reported', reported_effort: null,
        result: { outcome: 'scope_blocked', required_paths: ['.multi-agent/rules.yaml'], summary: 'The runner has no working python3.', task_hash: 'h' },
      },
      usage_evidence: { source: 'result', counts: { output_tokens: 7, client_estimated_cost_usd: 0, constructor: 2 } },
      runtime_reroutes: [],
    },
  ];
  const task: TaskView = {
    task_run_id: 'task-1', planning_run_id: 'plan-1', implementation_attempt: 3, phase: 'delivered', candidate: null,
    verification: 'verified', attempts, tests: [], reviews: [], rework_used: true, next_action: null,
  };
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': workspace, '/resources/task/task-1': read('task', 'task-1', task),
  }));
  await jobs.init();
  render(<TaskPage id="task-1" />);
  const old = within((await screen.findByRole('heading', { name: '第 1 次实施' })).closest('li')!);
  expect(old.getAllByText('未确认').length).toBeGreaterThan(0);
  expect(old.queryByText('未记录改派')).toBeNull();
  const current = within(screen.getByRole('heading', { name: '第 2 次实施' }).closest('li')!);
  expect(current.getByText('/repo-data/new/workspace')).toBeTruthy();
  expect(current.getByText('按冻结顺序选用备选')).toBeTruthy();
  expect(current.getByText('已知不可用')).toBeTruthy();
  expect(current.getByText('thread/tokenUsage/updated')).toBeTruthy();
  expect(current.getByText('累计 · 输入 token').nextElementSibling?.textContent).toBe('36');
  expect(current.getByText('最近一次 · 输入 token').nextElementSibling?.textContent).toBe('9');
  expect(current.getByText('最近一次 · 输出 token').nextElementSibling?.textContent).toBe('0');
  expect(current.getByText('model/rerouted')).toBeTruthy();
  expect(current.getByText('highRiskCyberActivity')).toBeTruthy();
  expect(current.getByText('rerouted').closest('dd')?.previousElementSibling?.textContent).toBe('运行时改派');

  const rework = within(screen.getByRole('heading', { name: '返工' }).closest('li')!);
  expect(old.queryByText('交接依据')).toBeNull();
  expect(current.getByText('implementation-handoff-v2')).toBeTruthy();
  expect(current.getByText('规划实报').textContent).toContain('未确认');
  expect(rework.getByText('正式返工模板')).toBeTruthy();
  expect(rework.getByText('交接依据').nextElementSibling?.textContent).toContain('claude / claude-opus-5-5');
  expect(rework.getByText('reported-opus')).toBeTruthy();
  expect(rework.getByText('claude-reported')).toBeTruthy();
  expect(rework.getByText('Claude 客户端估算（USD）').nextElementSibling?.textContent).toBe('0');
  expect(rework.getByText('constructor').nextElementSibling?.textContent).toBe('2');
  expect(rework.getByText('未记录改派')).toBeTruthy();

  // The implementer's own report: absent, done, and stopped for lack of scope with the paths it names.
  expect(old.getByText('实施者报告').nextElementSibling?.textContent).toBe('未确认');
  const reported = current.getByText('实施者报告').nextElementSibling!;
  expect(reported.textContent).toContain('报告完成');
  expect(reported.textContent).toContain('Changed calc.py only.');
  expect(reported.textContent).not.toContain('它说还需要改');
  const blocked = rework.getByText('实施者报告').nextElementSibling!;
  expect(blocked.querySelector('.badge-warn')?.textContent).toBe('报告改动范围不够，没有交付');
  expect(within(blocked as HTMLElement).getByText('.multi-agent/rules.yaml')).toBeTruthy();
  expect(blocked.textContent).toContain('The runner has no working python3.');
});

describe('任务审核的执行回执', () => {
  function interrupted() {
    const task = structuredClone(directStage.implementation!);
    const round: ReviewRound = { ...task.reviews[1]!, candidate: task.candidate,
      execution_incomplete: true, source_current: false, current_eligible: false, verification: 'unverified' };
    task.reviews = [round];
    task.next_action = { kind: 'task_review', test_attempt: 2, detail: 'Choose reviewers.' };
    return { task, round };
  }

  async function show(task: TaskView, expectedReviews = 1) {
    const post = vi.fn(() => ({ job_id: 'review-job', state: 'queued' }));
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/jobs/review-job': { ...done, action: 'task.review', job_id: 'review-job' },
      '/workspace': { ...workspace, presets: { ...workspace.presets, roles: ['review', 'advisor'].map((id) => ({ id, candidates })) } },
      [`/resources/task/${task.task_run_id}`]: () => read('task', task.task_run_id, task),
    }, { '/jobs': post }));
    await jobs.init();
    render(<TaskPage id={task.task_run_id} />);
    expect(await screen.findAllByRole('link', { name: /审核轮|Review round/ })).toHaveLength(expectedReviews);
    return post;
  }

  it.each(['zh', 'en'] as const)('starts a fresh review on the same test and keeps the interrupted one on record (%s)', async (lang) => {
    setLangForTest(lang);
    const zh = lang === 'zh';
    const { task, round } = interrupted();
    const post = await show(task);
    const warning = zh ? '执行回执不完整' : 'Incomplete execution receipt';
    const start = zh ? '发起新一轮审核' : 'Start a new review';
    expect(screen.queryByText(/审核通过|Review passed/)).toBeNull();
    expect(screen.getByText(warning)).toBeTruthy();
    expect(screen.getByText(zh ? /沿用测试 2 的结果/ : /results of test 2/)).toBeTruthy();
    expect(screen.getByText(zh ? /核对席位和自动返工设置/ : /check the seats and automatic rework settings/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /补跑|交叉确认|按阻塞意见返工|Retry failed seats|cross-confirm|Rework the/ })).toBeNull();
    fireEvent.click(screen.getByRole('radio', { name: zh ? '单席' : 'One seat' }));
    expect(screen.getByText(zh ? /^双席盲审时/ : /^In a two-seat blind review/)).toBeTruthy();
    const button = screen.getByRole<HTMLButtonElement>('button', { name: start });
    await waitFor(() => expect(button.disabled).toBe(false));
    task.reviews.push({ ...round, round_id: 'fresh', execution_incomplete: false, source_current: true,
      verification: 'verified', current_eligible: true });
    task.next_action = { kind: 'user_decision', detail: 'Inspect the new review.' };
    fireEvent.click(button);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'task.review', args: {
      task_run_id: task.task_run_id, implementation_attempt: 2, test_attempt: 2, seats: [astra],
    } }));
    expect(await screen.findByText(zh ? '审核通过' : 'Review passed', undefined, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByText(warning)).toBeTruthy();
    expect(screen.queryByRole('button', { name: start })).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each(['zh', 'en'] as const)('links an unresolved confirmation even after a clean opinion (%s)', async (lang) => {
    setLangForTest(lang);
    const { task, round } = interrupted();
    Object.assign(round, { execution_incomplete: false, source_current: true, verification: 'verified',
      current_eligible: false, unresolved_confirmation_review_id: 'prior-review' });
    expect(round.assessment?.status).toBe('ready');
    task.next_action = { kind: 'user_decision', detail: 'Inspect conflicting findings.' };
    const post = await show(task);
    expect(screen.queryByText(/审核通过|Review passed/)).toBeNull();
    const label = lang === 'zh' ? '查看尚未解决的交叉确认' : 'Inspect unresolved cross-confirmation';
    expect(screen.getByRole('link', { name: label }).getAttribute('href')).toBe('/reviews/prior-review');
    expect(screen.queryByRole('button', { name: /返工|开始审核|Rework the|Start review/ })).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it.each([true, false])('targets the original missing confirmation seats only on a current test (%s)', async (current) => {
    const { task, round } = interrupted();
    Object.assign(round, { execution_incomplete: false, source_current: true, verification: 'verified',
      unresolved_confirmation_review_id: 'first' });
    const parent: ReviewRound = { ...round, round_id: 'first', confirmation_round_id: 'child', source_current: current,
      test_attempt: current ? round.test_attempt : 1 };
    const child: ReviewRound = { ...structuredClone(parent), round_id: 'child', confirmation_round_id: null,
      status: 'incomplete', metadata: { kind: 'confirmation', parent_round_id: 'first', created_at: 't' } };
    child.seats[0]!.attempts[0]!.status = 'failed';
    task.reviews = [parent, round, child];
    task.next_action = { kind: 'user_decision', review_round_id: 'first', detail: 'Inspect the confirmation.' };
    const post = await show(task, 2);
    const label = '补跑失败的席位（reviewer-1）';
    if (!current) {
      expect(screen.queryByRole('button', { name: label })).toBeNull();
      return;
    }
    const retry = screen.getByRole('button', { name: label }) as HTMLButtonElement;
    await waitFor(() => expect(retry.disabled).toBe(false));
    fireEvent.click(retry);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'task.retry_review', args: {
      round_id: 'child', seat_keys: ['reviewer-1'], expected_attempts: { 'reviewer-1': 1 },
    } }));
  });

  it.each([
    ['zh', 'same'], ['en', 'same'], ['zh', 'task'], ['en', 'snapshot'], ['zh', 'parent'], ['en', 'unavailable'],
  ] as const)('checks the matching task receipt on a frozen confirmation (%s, %s)', async (lang, source) => {
    setLangForTest(lang);
    const zh = lang === 'zh';
    const { task, round } = interrupted();
    round.confirmation_round_id = 'child';
    const child: ReviewRound = { ...round, round_id: 'child', confirmation_round_id: null,
      metadata: { kind: 'confirmation', parent_round_id: round.round_id, created_at: 't' } };
    task.reviews.push(child);
    const frozen: ReviewRound = { round_id: child.round_id, snapshot_id: child.snapshot_id,
      metadata: child.metadata, status: 'ready_for_assessment', seats: child.seats, assessment: null,
      assessment_scope: 'historical_frozen_input', independent_review: false, source_current: null, verification: 'unverified' };
    const input = { kind: 'executed_task_review', executed_suite: { prepared: { checkout: { input: { task_run_id: task.task_run_id } } } } };
    const related = structuredClone(task);
    if (source === 'task') related.task_run_id = 'unrelated';
    if (source === 'snapshot') related.reviews[1]!.snapshot_id = 'different';
    if (source === 'parent') related.reviews[1]!.metadata.parent_round_id = 'other';
    const transport = fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace,
      '/resources/review/child': read('review', 'child', frozen),
      [`/resources/snapshot/${child.snapshot_id}`]: read('snapshot', child.snapshot_id, { input }),
      [`/resources/task/${task.task_run_id}`]: read('task', task.task_run_id, source === 'unavailable' ? null : related),
    });
    setTransport(transport);
    await jobs.init();
    const view = render(<ReviewPage id="child" />);
    await screen.findByRole('link', { name: zh ? '返回实施和审核' : 'Back to implementation and review' });
    await waitFor(() => expect(transport.calls).toContain(`GET /resources/task/${task.task_run_id}`));
    expect(screen.queryByText(zh ? '确认完成' : 'Confirmation done')).toBeNull();
    const warning = zh ? '执行回执不完整' : 'Incomplete execution receipt';
    if (source === 'same') {
      expect(await screen.findByText(warning)).toBeTruthy();
    } else {
      expect(screen.queryByText(warning)).toBeNull();
      expect(screen.getByText(zh ? '已收齐确认意见' : 'Confirmation responses received')).toBeTruthy();
    }
    expect(view.container.querySelectorAll('.round .badge-ok')).toHaveLength(0);
    expect(screen.queryByRole('button', { name: /补跑|Retry failed seats/ })).toBeNull();
  });

  it.each(['zh', 'en'] as const)('links a disputed original review even if its execution evidence is missing (%s)', async (lang) => {
    setLangForTest(lang);
    const { task, round } = interrupted();
    round.confirmation_round_id = 'child';
    round.unresolved_confirmation_review_id = round.round_id;
    task.reviews.push({ ...round, round_id: 'child', confirmation_round_id: null,
      metadata: { kind: 'confirmation', parent_round_id: round.round_id, created_at: 't' } });
    task.next_action = { kind: 'user_decision', review_round_id: round.round_id, detail: 'Inspect the unresolved cross-confirmation on this candidate.' };
    const post = await show(task);
    const label = lang === 'zh' ? '查看尚未解决的交叉确认' : 'Inspect unresolved cross-confirmation';
    expect(screen.getByRole('link', { name: label }).getAttribute('href')).toBe(`/reviews/${round.round_id}`);
    expect(screen.queryByRole('button', { name: /补跑|新一轮审核|Retry failed seats|Start a new review/ })).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it('does not offer retry of an older failed seat alongside a required fresh review', async () => {
    const { task, round } = interrupted();
    round.confirmation_round_id = 'child';
    const earlier: ReviewRound = { ...structuredClone(round), round_id: 'earlier', confirmation_round_id: null,
      source_current: true, verification: 'verified', status: 'incomplete', execution_incomplete: false,
      unresolved_confirmation_review_id: round.round_id, confirmation_execution_incomplete: true };
    earlier.seats[0]!.attempts[0]!.status = 'failed';
    const child: ReviewRound = { ...round, round_id: 'child', confirmation_round_id: null,
      metadata: { kind: 'confirmation', parent_round_id: round.round_id, created_at: 't' } };
    task.reviews = [round, earlier, child];
    const post = await show(task, 2);
    expect(screen.getByRole('button', { name: '发起新一轮审核' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /补跑失败的席位/ })).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it('does not claim a confirmation succeeded when its execution receipt is incomplete', async () => {
    const { task, round } = interrupted();
    round.confirmation_round_id = 'confirmation';
    task.reviews.push({ ...round, round_id: 'confirmation',
      metadata: { kind: 'confirmation', parent_round_id: round.round_id, created_at: 't' } });
    await show(task);
    expect(screen.queryByText('确认完成')).toBeNull();
    expect(screen.getByRole('button', { name: '发起新一轮审核' })).toBeTruthy();
  });

  it('offers the normal first review after a retest, without repeating recovery for the earlier test', async () => {
    const { task, round } = interrupted();
    round.test_attempt = 1;
    await show(task);
    expect(screen.getByRole('button', { name: '开始审核' })).toBeTruthy();
    expect(screen.queryByText(/沿用测试/)).toBeNull();
  });

  it('does not offer a seat retry when the other seat lacks an execution receipt', async () => {
    const { task, round } = interrupted();
    round.status = 'incomplete';
    round.assessment = { status: 'incomplete', groups: [], reasons: [] };
    round.seats[0]!.attempts[0]!.status = 'failed';
    await show(task);
    expect(screen.queryByRole('button', { name: /补跑失败的席位/ })).toBeNull();
    expect(screen.getByRole('button', { name: '发起新一轮审核' })).toBeTruthy();
  });

  it('keeps historical verdicts distinct when an older service does not report the receipt', async () => {
    const { task, round } = interrupted();
    delete round.execution_incomplete;
    task.next_action = null;
    await show(task);
    expect(screen.getByText('历史意见 · 审核通过')).toBeTruthy();
    expect(screen.queryByText('执行回执不完整')).toBeNull();
    expect(screen.queryByRole('button', { name: '发起新一轮审核' })).toBeNull();
  });

  it('keeps a failed seat retry available on a current round without the new field', async () => {
    const { task, round } = interrupted();
    delete round.execution_incomplete;
    round.source_current = true;
    round.verification = 'verified';
    round.status = 'incomplete';
    round.assessment = { status: 'incomplete', groups: [], reasons: [] };
    round.seats[0]!.attempts[0]!.status = 'failed';
    task.next_action = { kind: 'user_decision', detail: 'Inspect review.' };
    await show(task);
    expect(screen.getByRole('button', { name: '补跑失败的席位（reviewer-1）' })).toBeTruthy();
    expect(screen.queryByText('执行回执不完整')).toBeNull();
  });
});

describe('同一个候选重新测试', () => {
  const failedTest = (extra: Record<string, unknown> = {}) => ({
    task_run_id: 'task-1', implementation_attempt: 1, test_attempt: 1, candidate: 'c'.repeat(40), phase: 'failed', verification: 'verified', source_current: true,
    // Out of order on purpose: the retest sends them by sequence.
    commands: [{ sequence: 2, name: 'test', status: 'failed', exit_code: 1 }, { sequence: 1, name: 'build', status: 'passed', exit_code: 0 }],
    details: { is_current: true, retry_ready: true, finished: true, cancel_requested: false, declaration_source: 'PM' },
    ...extra,
  });
  const taskOf = (id: string, tests: unknown[], next: unknown, extra: Record<string, unknown> = {}): TaskView => ({
    task_run_id: id, planning_run_id: 'plan-1', implementation_attempt: 1, phase: 'awaiting_delivery', candidate: 'c'.repeat(40),
    verification: 'verified', attempts: [], tests, reviews: [], rework_used: false, next_action: next, ...extra,
  } as unknown as TaskView);
  const review = { kind: 'task_review', test_attempt: 1, detail: 'Select reviewers.' };

  it.each(['zh', 'en'] as const)('offers retesting without a confirmation or rework target (%s)', async (lang) => {
    setLangForTest(lang);
    const zh = lang === 'zh';
    const round = { ...directStage.implementation!.reviews[0]!, source_current: true, candidate: 'c'.repeat(40),
      assessment: { status: 'needs_rework', reasons: ['candidate_tests_failed'], groups: [] } };
    // A stale service can still suggest rework based solely on the failed tests.
    const next = { kind: 'rework', review_round_id: round.round_id, detail: '' };
    const task = taskOf('task-1', [failedTest()], next, { reviews: [round] });
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace, '/resources/task/task-1': read('task', 'task-1', task),
    }));
    await jobs.init();
    render(<TaskPage id="task-1" />);
    expect(await screen.findByRole('button', { name: zh ? '按原环境重新测试' : 'Test again in the same environment' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /交叉确认|按阻塞意见返工|cross-confirm|Rework the/ })).toBeNull();
    expect(screen.getByText(zh ? /请先查看失败的测试/ : /Inspect the failed tests/)).toBeTruthy();
  });

  it('keeps both actions for a current round with a blocking finding', async () => {
    const round = { ...directStage.implementation!.reviews[0]!, source_current: true, candidate: 'c'.repeat(40) };
    const next = { kind: 'rework', review_round_id: round.round_id, detail: '' };
    const task = taskOf('task-1', [failedTest()], next, { reviews: [round] });
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace, '/resources/task/task-1': read('task', 'task-1', task),
    }));
    await jobs.init();
    render(<TaskPage id="task-1" />);
    expect(await screen.findByRole('button', { name: '请两席交叉确认' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '按阻塞意见返工' })).toBeTruthy();
  });

  it('repeats the commands and declaration of the failed test and shows why the service refused', async () => {
    const post = vi.fn(() => ({ job_id: 'job-t', state: 'queued' }));
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace, '/resources/task/task-1': read('task', 'task-1', taskOf('task-1', [failedTest()], review)),
      '/jobs/job-t': { job_id: 'job-t', action: 'task.test', state: 'finished', exit_code: 2, result: null, error: { code: 'cli_refused', message: 'test retry must preserve its managed policy' }, error_kind: 'refused' },
    }, { '/jobs': post }));
    await jobs.init();
    render(<TaskPage id="task-1" />);
    const button = await screen.findByRole('button', { name: '按原环境重新测试' }) as HTMLButtonElement;
    expect(screen.getByText(/服务换过工具目录之后的重测暂不支持，会被拒绝/)).toBeTruthy();
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(post).toHaveBeenCalledWith({
      action: 'task.test', args: { task_run_id: 'task-1', implementation_attempt: 1, commands: ['build', 'test'], declaration_source: 'PM' },
    }));
    // Said as the service said it, without a promise that nothing ran: the record above decides.
    expect(await screen.findByText(/重新测试被服务拒绝：test retry must preserve its managed policy。上面的测试记录是重新读取的/, undefined, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByText(/它结束之前不能开始审核/)).toBeTruthy();
  });

  it('is offered only for the current test of the current implementation, and only where the service says it is ready', async () => {
    const cases: [string, TaskView][] = [
      ['the service says it is not ready', taskOf('task-a', [failedTest({ details: { is_current: true, retry_ready: false, finished: true, declaration_source: 'PM' } })], review)],
      ['an older service does not say', taskOf('task-b', [failedTest({ details: { is_current: true, finished: true, cancel_requested: false, declaration_source: 'PM' } })], review)],
      ['the record does not say who declared the commands', taskOf('task-c', [failedTest({ details: { is_current: true, retry_ready: true, finished: true } })], review)],
      ['the test belongs to an earlier implementation', taskOf('task-d', [failedTest()], { kind: 'task_test', detail: '' }, { implementation_attempt: 2 })],
      ['the record is not the current test', taskOf('task-e', [failedTest({ details: { is_current: false, retry_ready: true, finished: true, declaration_source: 'PM' } })], review)],
    ];
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace,
      ...Object.fromEntries(cases.map(([, task]) => [`/resources/task/${task.task_run_id}`, read('task', task.task_run_id, task)])),
    }));
    await jobs.init();
    for (const [why, task] of cases) {
      const view = render(<TaskPage id={task.task_run_id} />);
      await screen.findByRole('heading', { name: '测试' });
      await screen.findByText(/实施 1 · 测试 1/);
      expect(screen.queryByRole('button', { name: '按原环境重新测试' }), why).toBeNull();
      view.unmount();
    }
  });

  it('depends on the readiness of the current test alone, whatever the next step is and whether or not it was reviewed', async () => {
    const post = vi.fn(() => ({ job_id: 'job-t', state: 'queued' }));
    const round = { round_id: 'r1', snapshot_id: 's1', status: 'ready_for_assessment', seats: [], assessment: null, implementation_attempt: 1, test_attempt: 1, metadata: { kind: 'review', created_at: 't' } };
    const cases: [string, TaskView, boolean][] = [
      // Reviewed already: the next step is the rework or the user's decision, and names no test.
      ['a review asks for rework', taskOf('task-p', [failedTest()], { kind: 'rework', review_round_id: 'r1', detail: '' }, { reviews: [round] }), true],
      ['a review leaves the decision to the user', taskOf('task-q', [failedTest()], { kind: 'user_decision', detail: '' }, { reviews: [round] }), true],
      // A retest that was cancelled, or whose evidence did not verify: the record is the new current test.
      ['a cancelled retest', taskOf('task-r', [failedTest({ test_attempt: 2, phase: 'cancelled', verification: 'unverified', details: { is_current: true, retry_ready: true, finished: true, cancel_requested: true, declaration_source: 'PM' } })], { kind: 'reconciliation_required', test_attempt: 2, detail: '' }), false],
      ['the next step names another test', taskOf('task-s', [failedTest()], { ...review, test_attempt: 7 }), false],
    ];
    setTransport(fakeTransport({
      '/jobs': { items: [] }, '/workspace': workspace, '/jobs/job-t': { job_id: 'job-t', action: 'task.test', state: 'finished', exit_code: 0, result: {}, error: null, error_kind: null },
      ...Object.fromEntries(cases.map(([, task]) => [`/resources/task/${task.task_run_id}`, read('task', task.task_run_id, task)])),
    }, { '/jobs': post }));
    await jobs.init();
    for (const [why, task, reviewed] of cases) {
      const view = render(<TaskPage id={task.task_run_id} />);
      expect(await screen.findByRole('button', { name: '按原环境重新测试' }), why).toBeTruthy();
      // With a review on record the page says what becomes of it.
      expect(screen.queryByText('之前的审核会保留，它看的是上一次测试。重新测试通过后，要对新的测试结果重新送审。') !== null, why).toBe(reviewed);
      view.unmount();
    }
    // Submitted as the earlier test was: its implementation, its commands in order, its declaration.
    render(<TaskPage id="task-p" />);
    const button = await screen.findByRole('button', { name: '按原环境重新测试' }) as HTMLButtonElement;
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(post).toHaveBeenCalledWith({
      action: 'task.test', args: { task_run_id: 'task-p', implementation_attempt: 1, commands: ['build', 'test'], declaration_source: 'PM' },
    }));
  });
});

it('says on the planning page that a repeated correction opened the planning that already existed', async () => {
  setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace, '/resources/plan/plan-1': read('plan', 'plan-1', plan) }));
  await jobs.init();
  const view = render(<TaskPlanPage id="plan-1" reused />);
  await screen.findByText('Update the checked output');
  expect(screen.getByRole('status').textContent).toContain('这是之前那次提交已经建好的规划，这一次没有重复创建。它还没开始或没有完成时，可以在本页点「重试规划」继续');
  view.unmount();
  render(<TaskPlanPage id="plan-1" />);
  await screen.findByText('Update the checked output');
  expect(screen.queryByText(/这一次没有重复创建/)).toBeNull();
});

