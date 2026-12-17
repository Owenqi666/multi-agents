import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { DelegateStage, ProjectPlan, Stage, StageRun, Workspace } from '../api/types';
import { WorkspaceProvider } from '../api/workspace';
import { delegateStage, directStage, plan } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { PlanPage } from '../pages/PlanPage';
import { StagePage } from '../pages/StagePage';
import { deriveStory } from '../stage/derive';
import { fakeTransport } from './fake';

const digest = 'a1'.repeat(32);
const workspace: Workspace = {
  repository: '/repo', target_branch: 'main', head: plan.goal.baseline_commit, read_only: false, environments: {},
  presets: { source: 'test', rules: {}, roles: ['stage_lead', 'review'].map((id) => ({
    id, label: id, families: ['Astra'],
    candidates: [{ provider: 'codex', family: 'Astra', model: 'gpt-6.3-astra', efforts: ['ultra'] }],
  })) },
};

function scratch(): DelegateStage {
  const stage = structuredClone(delegateStage);
  stage.scratch_workspace_id = stage.stage_run_id;
  stage.scratch_acceptance_sha256 = null;
  stage.candidate = stage.integration = stage.test_attempt = stage.review_round_id = null;
  stage.can_integrate = stage.candidate_verified = stage.tests_passed = stage.review_satisfied = false;
  stage.planning.next_action = { kind: 'project_stage', detail: 'Select a leaf.' };
  for (const leaf of stage.leaves) {
    leaf.implementation = leaf.candidate = leaf.task_run_id = null;
    leaf.candidate_verified = false;
    leaf.scratch_delivery = { verified: true, status: 'completed', root: '/artifacts', artifacts: [] };
  }
  return stage;
}

const resource = <T,>(kind: string, id: string, data: T) => ({ kind, id, data, artifacts: [] });

async function show(stage: Stage, archive = false) {
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/workspace': { ...workspace, read_only: archive },
    [`/resources/stage/${stage.stage_run_id}`]: resource('stage', stage.stage_run_id, stage),
  });
  setTransport(fake);
  await jobs.init();
  render(<WorkspaceProvider><StagePage id={stage.stage_run_id} /></WorkspaceProvider>);
  await screen.findByRole('heading', { name: /门槛|Gates/ });
  return fake;
}

it.each(['zh', 'en'] as const)('guides the first independent review after all leaf checks without running it (%s)', async (lang) => {
  setLangForTest(lang);
  const stage = scratch();
  const fake = await show(stage);
  expect(document.body.textContent).toContain(`--data-dir "$DATA" project stage review-scratch ${stage.stage_run_id}`);
  expect(document.body.textContent).toMatch(lang === 'zh' ? /可能调用.*模型/ : /may invoke.*model/);
  expect(document.body.textContent).not.toMatch(/去领取子卡|Claim the leaf cards|Select a leaf/);
  expect(document.querySelector('.caption .a-role')?.textContent).toMatch(lang === 'zh' ? /核验产物/ : /Verifies artifacts/);
  expect(fake.calls.some((call) => call.startsWith('POST'))).toBe(false);
  expect(deriveStory({ stage }).beats.at(-1)?.id).toBe('scratch-delivery');
});

it.each(['archive', 'missing', 'unreviewed', 'unverified split', 'no leaves', 'old bridge'])(
  'does not propose the CLI review for %s', async (scenario) => {
    const stage = scratch();
    if (scenario === 'missing') stage.leaves[0]!.scratch_delivery = null;
    if (scenario === 'unreviewed') stage.leaves[0]!.review_ready = false;
    if (scenario === 'unverified split') stage.split_verified = false;
    if (scenario === 'no leaves') stage.leaves = [];
    if (scenario === 'old bridge') delete stage.scratch_acceptance_sha256;
    await show(stage, scenario === 'archive');
    expect(document.body.textContent).not.toContain('review-scratch');
    expect(screen.queryByText('仓外阶段已验收')).toBeNull();
    if (scenario === 'missing') expect(screen.getByRole('button', { name: '生成仓外产物' })).toBeTruthy();
  });

it.each(['zh', 'en'] as const)('shows the exact accepted package even if an original leaf cannot be read (%s)', async (lang) => {
  setLangForTest(lang);
  const stage = scratch();
  stage.scratch_acceptance_sha256 = digest;
  stage.leaves[0]!.scratch_delivery = null;
  stage.leaves[0]!.scratch_delivery_unavailable = true;
  await show(stage);
  expect(screen.getByText(digest)).toBeTruthy();
  expect(document.body.textContent).toMatch(lang === 'zh' ? /原始产物无法重新核验/ : /Cannot recheck the original artifacts/);
  expect(document.body.textContent).not.toMatch(/review-scratch|生成仓外产物|Generate external artifacts|去领取子卡|Claim the leaf cards/);
  expect(deriveStory({ stage }).beats.at(-1)?.id).toBe('scratch-acceptance');
});

it.each(['review_started', 'invalid_record'] as const)('keeps %s distinct from both first review and acceptance', async (problem) => {
  const stage = scratch();
  stage.scratch_acceptance_problem = problem;
  await show(stage);
  expect(document.body.textContent).toMatch(problem === 'review_started' ? /已有审核记录|审核目录/ : /验收记录.*核验失败/);
  if (problem === 'review_started') expect(document.body.textContent).toContain(`scratch-review-${stage.stage_run_id}`);
  expect(document.body.textContent).toMatch(/修订计划.*重新领取/);
  expect(document.body.textContent).not.toMatch(/review-scratch|去领取子卡/);
});

it('keeps a scratch review history readable without suggesting changes to an archive', async () => {
  setLangForTest('en');
  const stage = scratch();
  stage.scratch_acceptance_problem = 'review_started';
  await show(stage, true);
  expect(document.body.textContent).toContain(`scratch-review-${stage.stage_run_id}`);
  expect(document.body.textContent).not.toMatch(/review-scratch|revise the plan|[一-鿿]/);
});

it('keeps an inconsistent scratch workspace from recommending an independent review', async () => {
  const stage = scratch();
  stage.scratch_workspace_id = 'another-run';
  await show(stage);
  expect(document.body.textContent).not.toContain('review-scratch');
  expect(document.body.textContent).toMatch(/验收记录.*核验失败/);
});

function scenario(stage: Stage, inherited = false) {
  const source: ProjectPlan = { ...plan, document: { title: 'Plan', stages: [
    { stage_id: stage.stage_id, title: 'First', goal: 'Read inputs', depends_on: [] },
    { stage_id: 'next', title: 'Next', goal: 'Use inputs', depends_on: [stage.stage_id] },
  ] } };
  const current = inherited ? { ...structuredClone(source), plan_id: 'revision', source_plan_id: source.plan_id } : source;
  const row: StageRun = {
    plan_id: stage.plan_id, stage_run_id: stage.stage_run_id, stage_id: stage.stage_id, mode: stage.mode,
    planning_run_id: stage.planning_run_id, scratch_workspace_id: stage.scratch_workspace_id,
    execution_baseline: stage.execution_baseline, dependencies: [], created_at: stage.created_at, dispatch_error: null,
  };
  const list = resource('project-stages', source.plan_id, { plan_id: source.plan_id, stages: [row] });
  const detail = resource('stage', stage.stage_run_id, stage);
  const first = resource('project-plan', source.plan_id, source);
  const answers: Record<string, unknown> = {
    '/jobs': { items: [] }, '/workspace': workspace,
    [`/resources/project/${plan.goal.project_id}`]: resource('project', plan.goal.project_id, { plans: [] }),
    [`/resources/project-plan/${current.plan_id}`]: resource('project-plan', current.plan_id, current),
    [`/resources/project-stages/${current.plan_id}`]: resource('project-stages', current.plan_id, { plan_id: current.plan_id, stages: [] }),
    [`/resources/project-plan/${source.plan_id}`]: first,
    [`/resources/project-stages/${source.plan_id}`]: list,
    [`/resources/stage/${stage.stage_run_id}`]: detail,
  };
  return { current, first, list, row, detail, answers };
}

async function checkClaim(test: ReturnType<typeof scenario>, allowed: boolean) {
  const fake = fakeTransport(test.answers);
  setTransport(fake);
  await jobs.init();
  render(<PlanPage id={test.current.plan_id} />);
  const row = (await screen.findByText('Next')).closest('li')!;
  const claim = await within(row).findByRole('button', { name: '领取这个阶段' }) as HTMLButtonElement;
  await waitFor(() => {
    expect(row.textContent).not.toMatch(/正在读取|正在核对/);
    expect(claim.disabled).toBe(!allowed);
  });
  if (!allowed) {
    fireEvent.click(claim);
    expect(fake.calls.some((call) => call.startsWith('POST'))).toBe(false);
  }
  expect(document.body.textContent).toContain('仓外阶段');
  return fake.calls;
}

function continuation() {
  const test = scenario(structuredClone(delegateStage), true);
  const { current, first, answers, row } = test;
  Object.assign(current, { origin: 'continuation' });
  current.goal.goal_id = 'continued-goal';
  current.goal.project_id = 'continued-project';
  delete answers['/resources/project-plan/' + first.id];
  delete answers['/resources/project-stages/' + first.id];
  delete answers['/resources/stage/' + row.stage_run_id];
  answers['/resources/project/continued-project'] = resource('project', 'continued-project', { plans: [] });
  const receipt = {
    stage_id: row.stage_id, stage_run_id: row.stage_run_id, plan_id: first.id,
    candidate: 'c'.repeat(40), test_attempt: 2, review_round_id: 'review-a',
    integration: {
      integration_id: 'integration-a', candidate: 'c'.repeat(40), test_attempt: 2,
      test_evidence_hash: digest, review_round_id: 'review-a', review_snapshot_id: 'b'.repeat(64),
    },
  };
  const list = { plan_id: current.plan_id, stages: [] as StageRun[], continued_prerequisites: [receipt] };
  answers['/resources/project-stages/' + current.plan_id] = resource('project-stages', current.plan_id, list);
  return { test, receipt, list };
}

it('uses a carried acceptance in this checkout without trying to open the old project', async () => {
  const { test, receipt } = continuation();
  const calls = await checkClaim(test, true);
  const first = screen.getByText('First').closest('li')!;
  expect(first.textContent).toContain('已继承验收');
  expect(within(first).getByText(receipt.candidate).tagName).toBe('CODE');
  expect(within(first).getByText('在当前仓库重新领取').closest('details')?.open).toBe(false);
  expect(calls).not.toContain('GET /resources/project-plan/' + test.first.id);
  expect(calls).not.toContain('GET /resources/project-stages/' + test.first.id);
  expect(calls).not.toContain('GET /resources/stage/' + test.row.stage_run_id);
  expect(document.querySelector('a[href$="/' + test.first.id + '"]')).toBeNull();
});

it('uses a continued receipt on a subsequent revision', async () => {
  const { test } = continuation();
  Object.assign(test.current, { origin: 'pm', source_plan_id: 'local-first' });
  const calls = await checkClaim(test, true);
  expect(calls).not.toContain('GET /resources/project-plan/local-first');
});

it.each(['valid', 'unverified', 'wrong goal', 'local', 'mixed'])(
  'checks the original live stage on return to its checkout (%s)', async (state) => {
    const { test, list } = continuation();
    const lookup = '/resources/stage/' + test.row.stage_run_id;
    const detail = test.detail.data;
    detail.review_satisfied = state !== 'unverified';
    test.answers[lookup] = test.detail;
    if (state !== 'mixed') list.continued_prerequisites = [];
    if (state === 'local') list.stages.push({ ...test.row, plan_id: list.plan_id, stage_run_id: 'local' });
    Object.assign(list, { local_stage_sources: [{ ...test.row, goal_id: state === 'wrong goal' ? 'other' : detail.goal_id }] });
    const calls = await checkClaim(test, state === 'valid');
    if (state === 'valid') {
      expect(calls).toContain('GET ' + lookup);
      expect(screen.getByText('同仓历史阶段')).toBeTruthy();
    }
    expect(document.body.textContent).not.toContain('已继承验收');
  });

it.each(['missing', 'duplicate', 'stage', 'plan', 'candidate', 'review', 'test', 'local', 'snapshot', 'mixed'])(
  'does not use a %s or mismatched continuation to claim the next stage', async (defect) => {
    const { test, receipt, list } = continuation();
    switch (defect) {
      case 'missing': list.continued_prerequisites = []; break;
      case 'duplicate': list.continued_prerequisites.push(receipt); break;
      case 'stage': receipt.stage_id = 'other'; break;
      case 'plan': receipt.plan_id = list.plan_id; break;
      case 'candidate': receipt.integration.candidate = 'b'.repeat(40); break;
      case 'review': receipt.integration.review_round_id = 'different'; break;
      case 'test': receipt.integration.test_attempt++; break;
      case 'snapshot': receipt.integration.review_snapshot_id = 'not-a-snapshot'; break;
      case 'mixed': Object.assign(receipt, { scratch: digest, scratch_baseline: receipt.candidate }); break;
      case 'local': list.stages.push({ ...test.row, plan_id: list.plan_id, stage_run_id: 'new-run' }); break;
    }
    const calls = await checkClaim(test, false);
    expect(calls).not.toContain('GET /resources/project-plan/' + test.first.id);
  });

it('checks a carried scratch acceptance without relying on an integration', async () => {
  const { test, list, receipt } = continuation();
  Object.assign(list, { continued_prerequisites: [{
    stage_id: receipt.stage_id, stage_run_id: receipt.stage_run_id, plan_id: receipt.plan_id,
    scratch: digest, scratch_baseline: 'd'.repeat(40),
  }] });
  await checkClaim(test, true);
});

it('refuses a scratch proof mixed with Git-only fields', async () => {
  const { test, list, receipt } = continuation();
  Object.assign(list, { continued_prerequisites: [{
    stage_id: receipt.stage_id, stage_run_id: receipt.stage_run_id, plan_id: receipt.plan_id,
    scratch: digest, scratch_baseline: 'd'.repeat(40), test_attempt: 1, review_round_id: 'leftover',
  }] });
  await checkClaim(test, false);
});

it.each([false, true])('requires exact scratch acceptance even without a Git verdict (inherited %s)', async (inherited) => {
  const stage = scratch();
  stage.scratch_acceptance_sha256 = digest;
  await checkClaim(scenario(stage, inherited), true);
});

it.each(['old bridge', 'leaf only', 'bad hash', 'review_started', 'invalid_record'])(
  'does not use a stray Git verdict to unlock scratch prerequisites (%s)', async (state) => {
    const stage = scratch();
    stage.review_satisfied = true;
    if (state === 'old bridge') delete stage.scratch_acceptance_sha256;
    if (state === 'bad hash') stage.scratch_acceptance_sha256 = 'g'.repeat(64);
    if (state === 'review_started' || state === 'invalid_record') {
      stage.scratch_acceptance_problem = state;
      stage.scratch_acceptance_sha256 = digest;
    }
    await checkClaim(scenario(stage), false);
  });

it.each(['source plan', 'source list', 'row', 'envelope', 'run', 'stage', 'plan', 'goal', 'baseline', 'workspace', 'changed definition'])(
  'does not inherit evidence from a mismatched %s', async (key) => {
    const stage = scratch();
    stage.scratch_acceptance_sha256 = digest;
    const test = scenario(stage, true);
    switch (key) {
      case 'source plan': test.first.data.plan_id = 'other'; break;
      case 'source list': test.list.data.plan_id = 'other'; break;
      case 'row': test.row.plan_id = 'other'; break;
      case 'envelope': test.detail.id = 'other'; break;
      case 'run': stage.stage_run_id = 'other'; break;
      case 'stage': stage.stage_id = 'other'; break;
      case 'plan': stage.plan_id = 'other'; break;
      case 'goal': stage.goal_id = 'other'; break;
      case 'baseline': stage.execution_baseline = 'b'.repeat(40); break;
      case 'workspace': stage.scratch_workspace_id = 'other'; break;
      case 'changed definition': test.current.document!.stages[0]!.goal = 'Different'; break;
    }
    await checkClaim(test, false);
  });

it.each([false, true])('uses the Git review gate for Git prerequisites (review satisfied %s)', async (satisfied) => {
  const stage = structuredClone(delegateStage);
  stage.review_satisfied = satisfied;
  if (!satisfied) stage.scratch_acceptance_sha256 = digest;
  await checkClaim(scenario(stage), satisfied);
});

it.each([[false, false], [false, true], [true, false], [true, true]])(
  'checks every prerequisite for a mixed claim (scratch %s, Git %s)', async (accepted, reviewed) => {
    const stage = scratch();
    if (accepted) {
      stage.scratch_acceptance_sha256 = digest;
      stage.leaves[0]!.scratch_delivery = null;
      stage.leaves[0]!.scratch_delivery_unavailable = true;
    }
    const test = scenario(stage);
    const git = { ...directStage, review_satisfied: reviewed };
    test.current.document!.stages.unshift({ stage_id: git.stage_id, title: 'Git', goal: 'Patch', depends_on: [] });
    test.current.document!.stages.at(-1)!.depends_on.push(git.stage_id);
    test.list.data.stages.push(git);
    test.answers[`/resources/stage/${git.stage_run_id}`] = resource('stage', git.stage_run_id, git);
    await checkClaim(test, accepted && reviewed);
    const row = screen.getByText('Next').closest('li')!;
    expect(row.textContent?.includes(`仓外阶段 ${stage.stage_id}`)).toBe(!accepted);
    expect(row.textContent?.includes(`等待前置阶段通过测试和审核：${git.stage_id}`)).toBe(!reviewed);
  });

it.each(['detail busy', 'detail error', 'claims error', 'earlier busy', 'wrong detail', 'wrong claims', 'earlier mismatch'] as const)(
  'refreshes the claims and retries the prerequisite without losing the draft (%s)', async (failure) => {
    const english = failure === 'detail error';
    if (english) setLangForTest('en');
    const test = scenario({ ...directStage, review_satisfied: true }, failure.startsWith('earlier'));
    const earlierPath = `/resources/project-plan/${test.first.id}`;
    const claims = `/resources/project-stages/${test.current.plan_id}`;
    const detail = `/resources/stage/${test.row.stage_run_id}`;
    const path = failure.includes('claims') ? claims : failure.startsWith('earlier') ? earlierPath : detail;
    const valid = test.answers[path];
    let reads = 0;
    test.answers[path] = () => {
      if (++reads > 1) return valid;
      if (failure === 'wrong detail') return { ...test.detail, id: 'other' };
      if (failure === 'wrong claims') return { ...test.list, id: 'other' };
      if (failure === 'earlier mismatch') return { ...test.first, id: 'other' };
      if (failure.includes('error')) throw new Error('offline');
      return { lock_busy: true };
    };
    const transport = fakeTransport(test.answers);
    setTransport(transport);
    await jobs.init();
    render(<PlanPage id={test.current.plan_id} />);
    const row = within((await screen.findByText('Next')).closest('li')!);
    const claim = await row.findByRole('button', { name: english ? 'Claim this stage' : '领取这个阶段' }) as HTMLButtonElement;
    const retry = await screen.findByRole('button', { name: english ? 'Read again' : '重新读取' });
    expect(reads).toBe(1);
    expect(claim.disabled).toBe(true);
    fireEvent.click(claim);
    const input = row.getByRole('textbox', { name: english ? 'Execution baseline (optional)' : '执行基线（可选）' });
    fireEvent.change(input, { target: { value: 'feature-branch' } });
    const before = transport.calls.length;
    fireEvent.click(retry);
    await waitFor(() => expect(claim.disabled).toBe(false));
    expect(row.getByDisplayValue('feature-branch')).toBe(input);
    expect(reads).toBe(2);
    // Retry mutable eligibility, keeping the immutable current plan. If the
    // prerequisite is inherited, resolve its owner again before its detail.
    expect(transport.calls.filter(c => c === `GET /resources/project-plan/${test.current.plan_id}`)).toHaveLength(1);
    expect(transport.calls.filter(c => c === 'GET ' + claims)).toHaveLength(2);
    expect(transport.calls.slice(before)).toEqual([
      'GET ' + claims,
      ...(failure.startsWith('earlier') ? ['GET ' + earlierPath, `GET /resources/project-stages/${test.first.id}`] : []),
      'GET ' + detail,
    ]);
    expect(transport.calls.some((call) => call.startsWith('POST'))).toBe(false);
    expect(screen.queryByRole('button', { name: /重新读取|Read again/ })).toBeNull();
  });

it.each(['busy', 'offline', 'inherited'] as const)(
  'rechecks mutable claims before retrying a prerequisite detail (%s)', async (failure) => {
    const inherited = failure === 'inherited';
    const test = scenario({ ...directStage, review_satisfied: true }, inherited);
    const listPath = `/resources/project-stages/${test.current.plan_id}`;
    const detailPath = `/resources/stage/${test.row.stage_run_id}`;
    test.answers[detailPath] = () => {
      if (failure === 'offline') throw new Error('offline');
      return { lock_busy: true };
    };
    const transport = fakeTransport(test.answers);
    setTransport(transport);
    await jobs.init();
    render(<PlanPage id={test.current.plan_id} />);
    const retry = await screen.findByRole('button', { name: '重新读取' });
    const row = within((await screen.findByText('Next')).closest('li')!);
    const claim = await row.findByRole<HTMLButtonElement>('button', { name: '领取这个阶段' });
    expect(claim.disabled).toBe(true);
    const before = transport.calls.length;
    test.answers[detailPath] = test.detail;
    // Another tab claimed the next stage or started the previously
    // inherited prerequisite locally while this tab showed the error.
    if (inherited) {
      const run = { ...test.row, plan_id: test.current.plan_id, stage_run_id: 'local' };
      test.answers[listPath] = resource('project-stages', run.plan_id, { plan_id: run.plan_id, stages: [run] });
      test.answers['/resources/stage/local'] = resource('stage', 'local', {
        ...test.detail.data, ...run, review_satisfied: false,
      });
    } else {
      test.list.data.stages.push({ ...test.row, stage_id: 'next', stage_run_id: 'taken' });
    }
    fireEvent.click(retry);
    if (inherited) {
      expect(await row.findByText(/等待前置阶段通过测试和审核/)).toBeTruthy();
      expect(claim.disabled).toBe(true);
    } else {
      expect(await row.findByText(/已领取/)).toBeTruthy();
      expect(row.queryByRole('button', { name: '领取这个阶段' })).toBeNull();
    }
    expect(transport.calls.slice(before)).toEqual(inherited
      ? ['GET ' + listPath, 'GET /resources/stage/local'] : ['GET ' + listPath]);
    expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
  });

it.each(['plan', 'claims', 'detail'] as const)('can retry an empty response for a stage prerequisite (%s)', async (missing) => {
  const test = scenario({ ...directStage, review_satisfied: true });
  const path = {
    plan: `/resources/project-plan/${test.current.plan_id}`,
    claims: `/resources/project-stages/${test.current.plan_id}`,
    detail: `/resources/stage/${test.row.stage_run_id}`,
  }[missing];
  const valid = test.answers[path];
  test.answers[path] = null;
  const transport = fakeTransport(test.answers);
  setTransport(transport);
  await jobs.init();
  render(<PlanPage id={test.current.plan_id} />);
  const retry = await screen.findByRole('button', { name: '重新读取' });
  expect(document.body.textContent).not.toMatch(/TypeError|Cannot read properties/);
  expect(screen.queryAllByRole<HTMLButtonElement>('button', { name: '领取这个阶段' }).every(b => b.disabled)).toBe(true);
  test.answers[path] = valid;
  fireEvent.click(retry);
  const row = within((await screen.findByText('Next')).closest('li')!);
  const claim = await row.findByRole<HTMLButtonElement>('button', { name: '领取这个阶段' });
  await waitFor(() => expect(claim.disabled).toBe(false));
  expect(transport.calls.filter(c => c === 'GET ' + path)).toHaveLength(2);
  expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
});

it.each(['plan', 'claims', 'already claimed'] as const)(
  'rechecks dependent records after the cached parent recovers (%s)', async (fault) => {
    const test = scenario({ ...directStage, review_satisfied: true });
    const planPath = `/resources/project-plan/${test.current.plan_id}`;
    const listPath = `/resources/project-stages/${test.current.plan_id}`;
    const stagePath = `/resources/stage/${test.row.stage_run_id}`;
    const failed = fault === 'claims' ? listPath : planPath;
    const valid = test.answers[failed];
    const transport = fakeTransport(test.answers);
    setTransport(transport);
    await jobs.init();
    const page = <PlanPage id={test.current.plan_id} />;
    const first = render(page);
    const next = async () => within((await screen.findByText('Next')).closest('li')!);
    const button = async () => (await next()).findByRole<HTMLButtonElement>('button', { name: '领取这个阶段' });
    const original = await button();
    await waitFor(() => expect(original.disabled).toBe(false));
    first.unmount();
    test.answers[failed] = () => { throw new Error('offline'); };
    render(page);
    const retry = await screen.findByRole('button', { name: '重新读取' });
    expect((await button()).disabled).toBe(true);
    expect(transport.calls.filter(c => c === 'GET ' + stagePath)).toHaveLength(1);
    test.answers[failed] = valid;
    if (fault === 'already claimed') {
      test.list.data.stages.push({ ...test.row, stage_id: 'next', stage_run_id: 'taken' });
    } else {
      test.answers[stagePath] = resource('stage', test.row.stage_run_id, { ...directStage, review_satisfied: false });
    }
    fireEvent.click(retry);
    if (fault === 'already claimed') {
      const row = await next();
      expect(await row.findByText(/已领取/)).toBeTruthy();
      expect(row.queryByRole('button', { name: '领取这个阶段' })).toBeNull();
    } else {
      expect(await screen.findByText(/等待前置阶段通过测试和审核/)).toBeTruthy();
      expect((await button()).disabled).toBe(true);
    }
    expect(transport.calls.filter(c => c === 'GET ' + stagePath)).toHaveLength(fault === 'already claimed' ? 1 : 2);
    expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
  });

it('waits for a known active job without repeated stage reads or a manual retry', async () => {
  const test = scenario({ ...directStage, review_satisfied: true });
  const job = { job_id: 'active', state: 'running', action: 'project.owner.work' };
  const transport = fakeTransport({ ...test.answers, '/jobs': { items: [job] }, '/jobs/active': job });
  setTransport(transport);
  await jobs.init();
  render(<PlanPage id={test.current.plan_id} />);
  await screen.findByText(/暂时无法读取前置阶段/);
  expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
  expect(transport.calls.some(c => c.startsWith('GET /resources/stage/'))).toBe(false);
  expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
});

it('requires a fresh delivery on returning to a cached plan after the lock is released', async () => {
  const test = scenario({ ...directStage, review_satisfied: true }, true);
  const path = `/resources/stage/${test.row.stage_run_id}`;
  const transport = fakeTransport(test.answers);
  setTransport(transport);
  await jobs.init();
  const view = render(<PlanPage id={test.first.id} />);
  const claim = async () => within((await screen.findByText('Next')).closest('li')!)
    .findByRole<HTMLButtonElement>('button', { name: '领取这个阶段' });
  const original = await claim();
  await waitFor(() => expect(original.disabled).toBe(false));
  test.answers[path] = { lock_busy: true };
  view.rerender(<PlanPage id={test.current.plan_id} />);
  expect(await screen.findByText(/暂时无法读取前置阶段/)).toBeTruthy();
  expect((await claim()).disabled).toBe(true);
  view.rerender(<PlanPage id={test.first.id} />);
  const retry = await screen.findByRole('button', { name: '重新读取' });
  expect((await claim()).disabled).toBe(true);
  test.answers[path] = resource('stage', directStage.stage_run_id, { ...directStage, review_satisfied: false });
  fireEvent.click(retry);
  expect(await screen.findByText(/等待前置阶段通过测试和审核/)).toBeTruthy();
  expect((await claim()).disabled).toBe(true);
  expect(transport.calls.filter(c => c === 'GET ' + path)).toHaveLength(4);
  expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
});

it('reports a mismatched current plan instead of waiting forever for the wrong version', async () => {
  const test = scenario(scratch());
  test.first.id = 'other';
  const transport = fakeTransport(test.answers);
  setTransport(transport);
  await jobs.init();
  render(<PlanPage id={test.current.plan_id} />);
  expect(await screen.findByText(/计划记录与请求不符/)).toBeTruthy();
  expect(screen.queryByRole('button', { name: '领取这个阶段' })).toBeNull();
  test.first.id = test.current.plan_id;
  fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
  expect(await screen.findByText('Next')).toBeTruthy();
  expect(transport.calls.some(c => c.startsWith('POST'))).toBe(false);
});

it.each(['current row', 'current detail', 'prior detail', 'workspace'])(
  'does not borrow another stage’s Git review (%s)', async (key) => {
    const test = scenario(structuredClone(delegateStage), key === 'prior detail');
    if (key === 'current row') test.row.plan_id = 'other';
    else if (key === 'workspace') test.row.scratch_workspace_id = test.row.stage_run_id;
    else test.detail.data.stage_run_id = 'other';
    await checkClaim(test, false);
  });

it('does not display an accepted scratch package under another stage URL', async () => {
  const stage = scratch();
  stage.scratch_acceptance_sha256 = digest;
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': workspace,
    '/resources/stage/other': resource('stage', 'other', stage),
  }));
  await jobs.init();
  render(<StagePage id="other" />);
  expect(await screen.findByText(/阶段记录与请求不符/)).toBeTruthy();
  expect(document.body.textContent).not.toContain(digest);
});

it.each(['zh', 'en'] as const)('explains the Git receipt after a target move and the separate merge (%s)', async (lang) => {
  setLangForTest(lang);
  await show(delegateStage);
  expect(document.body.textContent).toMatch(lang === 'zh' ? /目标分支移动后.*原接受收据/ : /target branch moves.*original acceptance receipt/);
  expect(document.body.textContent).toMatch(lang === 'zh' ? /阶段分支.*基线/ : /stage branch.*baseline/);
  expect(document.body.textContent).toContain('multi-agent/stages/');
  expect(document.body.textContent).not.toMatch(/接受不影响|acceptance does not affect/);
});

it('keeps integration creation separate from merging a direct candidate', async () => {
  await show(directStage);
  expect(screen.getByRole('button', { name: '创建集成' })).toBeTruthy();
  expect(document.body.textContent).toContain('另行在 Git 中合并');
  expect(screen.queryByText('合进目标分支')).toBeNull();
});
