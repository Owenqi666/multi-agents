import { Profiler } from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { Query } from '../api/transport';
import type { PlanningView, WholeTaskOwner, Workspace } from '../api/types';
import { useWorkspace, WorkspaceProvider } from '../api/workspace';
import { GoalPage } from '../pages/ProjectPages';
import { TaskPlanPage } from '../pages/TaskPlanPage';
import { fakeTransport } from './fake';

const request = { provider: 'codex', model: 'gpt-6.3-astra', effort: 'ultra' };
const astra = { family: 'Astra', provider: 'codex', model: request.model, efforts: ['ultra'] };
const sol = { family: 'Sol', provider: 'codex', model: 'gpt-6.2-sol', efforts: ['high'] };
const expected = '请求 gpt-6.3-astra · ultra';
const goal = 'Check the first visible record';
const current = 'b'.repeat(40);
const prior = 'a'.repeat(40);

type Order = 'workspace' | 'record';
type Scenario = 'allowed' | 'frozen' | 'unavailable' | 'stale';

function gate() {
  let release!: () => void;
  const promise = new Promise<void>((resolve) => { release = resolve; });
  return { promise, release };
}

// Observe the provider's committed state independently of the form.
function WorkspaceProbe() {
  const { data, loading } = useWorkspace();
  return data && !loading ? <span data-testid="workspace-read" /> : null;
}

// Copy strings and booleans immediately. Retaining live DOM nodes would let a
// later render overwrite the evidence from the first one.
function snapshot(plan: boolean) {
  const text = document.body.textContent ?? '';
  const role = (name: string) => document.querySelector('[role="group"][aria-label="' + name + '"]')
    ?.textContent?.slice(name.length) ?? null;
  const buttons = Array.from(document.querySelectorAll('button'));
  const action = buttons.find((b) => b.textContent === (plan ? '开始实施' : '运行整题工作流'));
  return {
    workspace: !!document.querySelector('[data-testid="workspace-read"]'),
    record: text.includes(goal), model: role(plan ? '实施模型' : '独立审核'), advisor: role('支持顾问'),
    disabled: action?.matches(':disabled') ?? null, frozen: text.includes('冻结规则未允许此模型'),
    fallback: text.includes('添加备选'), stale: text.includes('old tests') || text.includes('old decision'),
    unsigned: text.includes('尚未独审') && text.includes(current),
  };
}

async function open(kind: 'plan' | 'goal', first: Order, scenario: Scenario) {
  const plan = kind === 'plan';
  const unavailable = scenario === 'unavailable';
  const workspace: Workspace = {
    repository: '/repo', head: 'base', target_branch: 'main', read_only: false, environments: {},
    presets: { source: 'test', rules: {}, roles: ['implementation', 'review', 'advisor'].map((id) => ({
      id, label: id, families: [], candidates: unavailable && id === (plan ? 'implementation' : 'review')
        ? [sol] : [sol, astra],
    })) },
  };
  const planning: PlanningView = {
    planning_run_id: 'p', task_run_id: null, phase: 'ready', verification: 'verified',
    card: { goal }, attempts: { draft: [], review: [] }, next_action: { kind: 'run', detail: '' },
    dispatch_configurable: true, implementation_limits: { default_requires_override: true,
      allowed_models: scenario === 'frozen' ? [sol.model] : [sol.model, astra.model] },
  };
  const owner: WholeTaskOwner = scenario === 'stale' ? {
    goal_id: 'g', status: 'candidate_ready', implementation: request, attempts: [], candidate: current,
    review: { candidate: prior, seat: request, outcome: 'approved', summary: 'old decision', findings: [] },
    public_evidence: { candidate: prior, text: 'old tests' },
  } : { goal_id: 'g', status: 'not_started', implementation: null, candidate: null, review: null, attempts: [] };
  const record = plan ? '/resources/plan/p' : '/resources/goal/g';
  const post = vi.fn(() => ({ job_id: 'capture', state: 'queued' }));
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/workspace': workspace,
    '/jobs/capture': { job_id: 'capture', action: plan ? 'task.run' : 'project.owner.work',
      state: 'finished', exit_code: 0, error: null, result: {} },
    [record]: (query: Query | undefined) => ({
      kind, id: plan ? 'p' : 'g', artifacts: [],
      data: plan ? planning : { goal_id: 'g', project_id: 'project', confirmed_goal: goal, owner: query?.owner === '1' ? owner : null },
    }),
  }, { '/jobs': post });
  const holds = { workspace: gate(), record: gate() };
  setTransport({ ...fake, async get<T>(path: string, query?: Query) {
    const response = await fake.get<T>(path, query);
    if (path === '/workspace') await holds.workspace.promise;
    if (path === record) await holds.record.promise;
    return response;
  } });
  const frames: ReturnType<typeof snapshot>[] = [];
  await jobs.init();
  render(<Profiler id="first-view" onRender={() => { frames.push(snapshot(plan)); }}>
    <WorkspaceProvider><WorkspaceProbe />{plan ? <TaskPlanPage id="p" /> : <GoalPage id="g" />}</WorkspaceProvider>
  </Profiler>);
  await act(async () => holds[first].release());
  expect(fake.calls).toContain('GET /workspace');
  expect(fake.calls).toContain('GET ' + record);
  expect(snapshot(plan)).toMatchObject({ workspace: first === 'workspace', record: first === 'record', disabled: null });
  expect(post).not.toHaveBeenCalled();
  if (!plan && first === 'record' && scenario === 'allowed') {
    fireEvent.click(screen.getByLabelText('负责人请求协助时调用顾问'));
    expect(snapshot(false)).toMatchObject({ model: '未确认', advisor: '未确认', disabled: null });
  }
  await act(async () => holds[first === 'workspace' ? 'record' : 'workspace'].release());
  expect(frames.some((frame) => frame.workspace && frame.record)).toBe(true);
  for (const frame of frames) {
    expect(frame.stale || frame.fallback).toBe(false);
    if (frame.record && scenario === 'stale') expect(frame.unsigned).toBe(true);
    if (!frame.record || !frame.workspace) {
      expect(frame.disabled).toBeNull();
      expect(frame.frozen).toBe(false);
      expect(frame.model).toBe(frame.record && !plan ? '未确认' : null);
      if (frame.advisor !== null) expect(frame.advisor).toBe('未确认');
    } else {
      expect(frame.model).toBe(unavailable ? '未确认' : expected);
      expect(frame.frozen).toBe(scenario === 'frozen');
      if (unavailable || scenario === 'frozen') expect(frame.disabled).toBe(true);
      if (frame.advisor !== null) expect(frame.advisor).toBe(expected);
    }
  }
  expect(post).not.toHaveBeenCalled();
  return post;
}

for (const first of ['workspace', 'record'] as const) {
  it.each(['allowed', 'frozen', 'unavailable'] as const)('checks the plan from the first commit (%s, ' + first + ' first)', async (scenario) => {
    const post = await open('plan', first, scenario);
    const run = screen.getByRole<HTMLButtonElement>('button', { name: '开始实施' });
    expect(run.disabled).toBe(scenario !== 'allowed');
    if (scenario === 'frozen') expect(screen.getByText(/冻结规则未允许此模型/)).toBeTruthy();
    fireEvent.click(run);
    if (scenario !== 'allowed') {
      expect(post).not.toHaveBeenCalled();
      return;
    }
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith({ action: 'task.run', args: { planning_run_id: 'p', implementation: request } });
    await act(async () => { await jobs.waitFor('capture'); });
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each(['allowed', 'unavailable', 'stale'] as const)('checks owner roles and previous evidence (%s, ' + first + ' first)', async (scenario) => {
    const post = await open('goal', first, scenario);
    if (scenario === 'stale') {
      expect(screen.getByText('尚未独审')).toBeTruthy();
      expect(screen.getByRole('group', { name: '独立审核' }).textContent).toContain('gpt-6.3-astra · ultra');
      return;
    }
    if (first === 'workspace' || scenario === 'unavailable') fireEvent.click(screen.getByLabelText('负责人请求协助时调用顾问'));
    expect(snapshot(false).advisor).toBe(expected);
    const run = screen.getByRole<HTMLButtonElement>('button', { name: '运行整题工作流' });
    expect(run.disabled).toBe(scenario === 'unavailable');
    fireEvent.click(run);
    if (scenario === 'unavailable') {
      expect(post).not.toHaveBeenCalled();
      return;
    }
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith({ action: 'project.owner.work', args: {
      goal_id: 'g', implementation: request, seat: request, advisor: request, timeout: 3600,
    } });
    await act(async () => { await jobs.waitFor('capture'); });
    expect(post).toHaveBeenCalledTimes(1);
  });
}
