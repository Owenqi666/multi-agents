// The same page states as states.test.tsx, rendered from the bridge's recorded samples
// (docs/web-api/samples, T-0069). Skipped where the samples are not present.

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { DelegateStage, DirectStage, Job, ProjectPlan, Resource, ReviewRound, StageRun, Workspace } from '../api/types';
import { requestFrom, type RoleId } from '../components/RoleModel';
import { RoundSummary } from '../pages/bits';
import { IntegrationPage } from '../pages/IntegrationPage';
import { JobPage } from '../pages/JobPages';
import { PlanPage } from '../pages/PlanPage';
import { StagePage } from '../pages/StagePage';
import { DiffPage, LogPage } from '../pages/ViewerPages';
import { fakeTransport } from './fake';

const files = import.meta.glob<unknown>('@samples/*/*.json', { eager: true, import: 'default' });

function sample<T>(scenario: string, file: string): T {
  const key = Object.keys(files).find((k) => k.endsWith(`/${scenario}/${file}`));
  if (!key) throw new Error(`missing sample ${scenario}/${file}`);
  return structuredClone(files[key]) as T;
}

const have = Object.keys(files).some((k) => k.endsWith('/cancel/050.json'));
const workspace = () => sample('accept', '006.json');

it.each(['accept', 'cancel', 'dual-partial', 'rework'])('preserves historical model evidence without choosing it for a live %s role', (scenario) => {
  const ws = sample<Workspace>(scenario, '006.json');
  const families = {
    advisor: ['Astra', 'Fable'], planner: ['Astra', 'Fable'], stage_lead: ['Sol'], stage_splitter: ['Sol', 'Opus'],
    top_level_splitter: ['Astra', 'Fable'], leaf_executor: ['Terra', 'Sonnet'], middle_executor: ['Sol', 'Opus'],
    implementation: ['Sol', 'Opus', 'Terra', 'Sonnet'], fallback: ['Sol', 'Opus', 'Terra', 'Sonnet'],
    review: ['Astra', 'Sol', 'Terra', 'Fable', 'Opus', 'Sonnet'],
  } satisfies Record<RoleId, string[]>;
  const claudeEfforts = ['low', 'medium', 'high', 'xhigh', 'max'];
  const codexEfforts = [...claudeEfforts, 'ultra'];
  for (const role of Object.keys(families) as RoleId[]) {
    const candidates = ws.presets.roles.find((row) => row.id === role)!.candidates;
    expect(requestFrom(ws, role)).toBeNull();
    expect(candidates.map((candidate) => candidate.family), role).toEqual(families[role]);
    for (const candidate of candidates) {
      const expected = ['Astra', 'Sol', 'Terra'].includes(candidate.family) ? codexEfforts : claudeEfforts;
      expect(candidate.efforts, `${role} / ${candidate.family}`).toEqual(expected);
    }
  }
});

describe.skipIf(!have)('录制样例里的页面状态', () => {
  const showJob = async (job: Job) => {
    setTransport(fakeTransport({ [`/jobs/${job.job_id}`]: job }));
    render(<JobPage id={job.job_id} />);
    await screen.findByText(/概况/);
  };

  it('does not submit a stale delegate claim from a legacy catalog', async () => {
    const ws = sample<Workspace>('accept', '006.json');
    ws.presets.roles = ws.presets.roles.filter((r) => ['advisor', 'planner', 'stage_lead', 'implementation', 'fallback', 'review'].includes(r.id));
    delete ws.defaults!.delegation;
    const plan = sample<Resource<ProjectPlan>>('accept', '016.json');
    const projectId = plan.data!.goal.project_id;
    const submit = vi.fn(() => ({ job_id: 'legacy-start', state: 'queued' }));
    setTransport(fakeTransport({
      '/workspace': ws, '/jobs': { items: [] },
      [`/resources/project-plan/${plan.id}`]: plan,
      [`/resources/project/${projectId}`]: sample('accept', '013.json'),
      [`/resources/project-stages/${plan.id}`]: { kind: 'project-stages', id: plan.id, data: { plan_id: plan.id, stages: [] }, artifacts: [] },
    }, { '/jobs': submit }));
    await jobs.init();
    render(<PlanPage id={plan.id} />);
    const form = (await screen.findAllByRole('radio', { name: /分派：/ }))[0]!.closest('.claim') as HTMLElement;
    fireEvent.click(within(form).getByRole('radio', { name: /分派：/ }));
    expect(within(form).queryByRole('radio', { name: /^两层/ })).toBeNull();
    const claim = within(form).getByRole('button', { name: '领取这个阶段' }) as HTMLButtonElement;
    expect(claim.disabled).toBe(true);
    fireEvent.click(claim);
    expect(submit).not.toHaveBeenCalled();
  });

  it('exit code 2 without a result: refused, stderr as written', async () => {
    const job = sample<Job>('accept', '043.json');
    expect(job.exit_code).toBe(2);
    expect(job.result).toBeNull();
    await showJob(job);
    expect(screen.getByText('被拒绝的原因')).toBeTruthy();
    expect(screen.getByText((job.stderr_tail ?? '').trim().split('\n')[0]!, { exact: false })).toBeTruthy();
  });

  it('cancelling, then cancelled with exit code 130', async () => {
    const done = sample<Job>('cancel', '044.json');
    const receipt = sample<{ state: Job['state'] }>('cancel', '043.json');
    await showJob({ ...done, state: receipt.state, exit_code: null, result: null, finished_at: null });
    expect(screen.getAllByText('已请求取消').length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: '取消作业' })).toBeNull();
  });

  it('a finished cancel reads as 已取消', async () => {
    await showJob(sample<Job>('cancel', '044.json'));
    expect(screen.getAllByText('已取消').length).toBeGreaterThan(0);
  });

  it('interrupted after a hard restart, with guidance', async () => {
    await showJob(sample<Job>('cancel', '050.json'));
    expect(screen.getAllByText('已中断').length).toBeGreaterThan(0);
    expect(screen.getByText(/服务重启时这个作业还没结束/)).toBeTruthy();
  });

  it('lock_busy stage, diff and log answers say they are readable after the job', async () => {
    setTransport(fakeTransport({
      '/jobs': { items: [] },
      '/workspace': workspace(),
      '/resources/stage/stage-100001c0000000000000000000000000': sample('cancel', '040.json'),
      '/diffs/task/10000110000000000000000000000000': sample('cancel', '041.json'),
    }));
    await jobs.init();
    const stage = render(<StagePage id="stage-100001c0000000000000000000000000" />);
    expect(await screen.findByText('上次读取时仓库正忙')).toBeTruthy();
    expect(screen.getByText('请稍后重新读取阶段。')).toBeTruthy();
    expect(screen.queryByText(/作业运行中|自动读取/)).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '重新读取' }).disabled).toBe(false);
    stage.unmount();
    render(<DiffPage kind="task" id="10000110000000000000000000000000" />);
    expect(await screen.findByText('上次读取时仓库正忙')).toBeTruthy();
    expect(screen.getByText('请稍后重新读取diff。')).toBeTruthy();
    expect(screen.queryByText(/作业运行中|自动读取/)).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '重新读取' }).disabled).toBe(false);
  });

  it('a lock_busy log page has no text to show', async () => {
    const page = sample<{ text: string | null; lock_busy?: boolean }>('cancel', '042.json');
    expect(page.lock_busy).toBe(true);
    setTransport(fakeTransport({ '/artifacts/x': page }));
    render(<LogPage id="x" title="测试日志" locking={false} />);
    expect(await screen.findByText('上次读取时仓库正忙')).toBeTruthy();
    expect(screen.getByText('请稍后重新读取日志。')).toBeTruthy();
    expect(screen.queryByText(/作业运行中|自动读取/)).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '重新读取' }).disabled).toBe(false);
  });

  it('dual review with an unreported model, and a single review', () => {
    const dual = sample<{ data: ReviewRound }>('dual-partial', '049.json').data;
    const view = render(<RoundSummary round={dual} />);
    expect(screen.getByText('双席，互不可见')).toBeTruthy();
    const seat2 = screen.getByText('seat-2').closest('li')!;
    expect(within(seat2).getAllByText('未确认').length).toBeGreaterThan(0);
    expect(within(seat2).getByText('请求')).toBeTruthy();
    view.unmount();
    render(<RoundSummary round={sample<{ data: ReviewRound }>('rework', '046.json').data} />);
    expect(screen.getByText('单席')).toBeTruthy();
  });

  it('resumes a ready unimplemented direct stage with the frozen handoff', async () => {
    const response = sample<{ data: DirectStage }>('accept', '027.json');
    const stage = response.data;
    stage.implementation_template = 'v2';
    stage.planning.phase = 'ready';
    stage.implementation = null;
    stage.task_run_id = null;
    stage.dispatch_error = null;
    const post = vi.fn(() => ({ job_id: 'resume-direct', state: 'queued' }));
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${stage.stage_run_id}`]: response }, { '/jobs': post }));
    await jobs.init();
    render(<StagePage id={stage.stage_run_id} />);
    const resume = await screen.findByRole('button', { name: '恢复阶段' }) as HTMLButtonElement;
    expect(screen.getByText('v2 · 短交接')).toBeTruthy();
    expect(screen.queryByLabelText('实施交接模板')).toBeNull();
    await waitFor(() => expect(resume.disabled).toBe(false));
    fireEvent.click(resume);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'project.stage.resume', args: { stage_run_id: stage.stage_run_id } }));
  });

  it('direct and delegate stages', async () => {
    const direct = sample<{ data: { stage_run_id: string } }>('accept', '027.json');
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${direct.data.stage_run_id}`]: direct }));
    await jobs.init();
    const a = render(<StagePage id={direct.data.stage_run_id} />);
    expect(await screen.findByText('直接模式')).toBeTruthy();
    a.unmount();
    const delegate = sample<{ data: StageRun }>('accept', '053.json');
    delete delegate.data.topology;
    setTransport(fakeTransport({ '/workspace': workspace(), [`/resources/stage/${delegate.data.stage_run_id}`]: delegate }));
    render(<StagePage id={delegate.data.stage_run_id} />);
    expect(await screen.findByText('三层分派')).toBeTruthy();
    expect(screen.getByText('T-0800')).toBeTruthy();
  });

  it('sends a rejected leaf to its splitter and stops for independent review', async () => {
    const response = sample<Resource<DelegateStage>>('accept', '053.json');
    const stage = response.data!;
    const leaf = stage.leaves[0]!;
    leaf.planning!.phase = 'revision_required';
    leaf.task_run_id = null;
    leaf.implementation = null;
    leaf.review_ready = leaf.candidate_verified = false;
    leaf.unmet_dependencies = [];
    const post = vi.fn(() => ({ job_id: 'revise-leaf', state: 'queued' }));
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${stage.stage_run_id}`]: response }, { '/jobs': post }));
    await jobs.init();
    render(<StagePage id={stage.stage_run_id} />);
    const revise = await screen.findByRole('button', { name: '按审卡意见修订' }) as HTMLButtonElement;
    await waitFor(() => expect(revise.disabled).toBe(false));
    fireEvent.click(revise);
    await waitFor(() => expect(post).toHaveBeenCalledWith({
      action: 'project.stage.leaf', args: { stage_run_id: stage.stage_run_id, card_id: leaf.card_id, revise: true, review_only: true },
    }));
  });

  it('publishes an approved scratch card through its stage and shows a sibling receipt', async () => {
    const response = sample<Resource<DelegateStage>>('accept', '053.json');
    const stage = response.data!;
    stage.scratch_workspace_id = stage.stage_run_id;
    for (const leaf of stage.leaves) {
      leaf.implementation = null;
      leaf.task_run_id = null;
      leaf.candidate_verified = false;
      leaf.review_ready = true;
      leaf.unmet_dependencies = [];
    }
    const [pending, finished] = stage.leaves;
    finished!.scratch_delivery = { verified: true, status: 'completed', root: '/workbench/stage-scratch/leaf/files',
      artifacts: [{ path: 'checks/ledger.md', bytes: 5, sha256: 'f'.repeat(64) }] };
    const post = vi.fn(() => ({ job_id: 'publish-artifact', state: 'queued' }));
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${stage.stage_run_id}`]: response }, { '/jobs': post }));
    await jobs.init();
    render(<StagePage id={stage.stage_run_id} />);
    const publish = await screen.findByRole('button', { name: '生成仓外产物' }) as HTMLButtonElement;
    expect(screen.getByText('checks/ledger.md')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '合并子卡' })).toBeNull();
    expect(screen.queryByRole('button', { name: /并行实施/ })).toBeNull();
    await waitFor(() => expect(publish.disabled).toBe(false));
    fireEvent.click(publish);
    await waitFor(() => expect(post).toHaveBeenCalledWith({
      action: 'project.stage.leaf', args: { stage_run_id: stage.stage_run_id, card_id: pending!.card_id },
    }));
  });

  it.each(['untouched', 'batch-auto', 'mixed', 'single'])('keeps batch and leaf handoff choices independent (%s)', async (scenario) => {
    const response = sample<Resource<DelegateStage>>('accept', '053.json');
    const stage = response.data!;
    for (const leaf of stage.leaves) {
      leaf.implementation = null;
      leaf.task_run_id = null;
      leaf.review_ready = true;
    }
    const ids = stage.leaves.map((leaf) => leaf.planning!.planning_run_id);
    const post = vi.fn(() => ({ job_id: 'run-leaves', state: 'queued' }));
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${stage.stage_run_id}`]: response }, { '/jobs': post }));
    await jobs.init();
    render(<StagePage id={stage.stage_run_id} />);
    const batch = await screen.findByRole('button', { name: '并行实施 2 张子卡' });
    const global = screen.getByRole('combobox', { name: '批量实施默认交接模板' });
    const [first, second] = screen.getAllByRole('combobox', { name: '实施交接模板' });
    if (scenario !== 'untouched') fireEvent.change(global, { target: { value: 'v1' } });
    if (scenario === 'batch-auto') fireEvent.change(global, { target: { value: 'auto' } });
    if (scenario === 'mixed') {
      fireEvent.change(first!, { target: { value: 'auto' } });
      fireEvent.change(second!, { target: { value: 'v2' } });
      fireEvent.change(second!, { target: { value: '' } });
    }
    const action = scenario === 'single' ? screen.getAllByRole('button', { name: '实施' })[0]! : batch;
    await waitFor(() => expect((action as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(action);
    await waitFor(() => expect(post).toHaveBeenCalledWith(scenario === 'single'
      ? { action: 'task.run', args: { planning_run_id: ids[0] } }
      : { action: 'task.run_batch', args: {
        planning_run_ids: ids,
        ...(scenario === 'batch-auto' ? { implementation_template: 'auto' } : {}),
        ...(scenario === 'mixed' ? { implementation_template: 'v1', implementation_templates: { [ids[0]!]: 'auto' } } : {}),
      } }));
  });

  it('keeps prior leaf evidence readable when the actual splitter cannot dispatch this stage', async () => {
    const response = sample<Resource<DelegateStage>>('accept', '053.json');
    const stage = response.data!;
    stage.leaf_dispatch_blocked = true;
    stage.leaves[0]!.implementation = null;
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/stage/${stage.stage_run_id}`]: response }));
    await jobs.init();
    render(<StagePage id={stage.stage_run_id} />);
    expect(await screen.findByText(/原阶段的执行设置不兼容/)).toBeTruthy();
    expect(screen.getByText('T-0801')).toBeTruthy();
    expect(screen.getByText('implementation-managed-v1')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '实施' })).toBeNull();
    expect(screen.queryByRole('button', { name: /并行实施/ })).toBeNull();
  });

  it('an integration with a rework offers its increment; one without does not', async () => {
    const reworked = sample<{ data: { integration_id: string } }>('rework', '055.json');
    setTransport(fakeTransport({ '/jobs': { items: [] }, '/workspace': workspace(), [`/resources/integration/${reworked.data.integration_id}`]: reworked }));
    await jobs.init();
    const a = render(<IntegrationPage id={reworked.data.integration_id} />);
    expect(await screen.findByText('返工增量')).toBeTruthy();
    a.unmount();
    const plain = sample<{ data: { integration_id: string } }>('accept', '052.json');
    setTransport(fakeTransport({ '/workspace': workspace(), [`/resources/integration/${plain.data.integration_id}`]: plain }));
    render(<IntegrationPage id={plain.data.integration_id} />);
    await screen.findByText('累计 diff');
    expect(screen.queryByText('返工增量')).toBeNull();
  });
});
