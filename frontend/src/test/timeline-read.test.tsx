import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import { useReadsInFlight } from '../api/reads';
import { ApiError, UnrecordedRead, type Query } from '../api/transport';
import { collabHistory, collabStage, consultation, plan } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { HomePage } from '../pages/HomePage';
import { StagePage } from '../pages/StagePage';
import { deriveStory } from '../stage/derive';
import { fakeTransport } from './fake';

const id = collabStage.stage_run_id;
const prior = collabHistory[0]!;
const parentId = prior.integration_id;
const stagePath = '/resources/stage/' + id;
const parentPath = '/resources/integration/' + parentId;
const stage = {
  ...collabStage,
  integration: {
    ...collabStage.integration!,
    evidence: { ...collabStage.integration!.evidence, rework: prior.evidence.rework },
  },
};
const parent = { integration_id: parentId, candidate: prior.candidate, ...prior.evidence };
const resource = (kind: string, id: string, data: unknown) => ({ kind, id, data, artifacts: [] });
const valid = resource('stage', id, stage);
const previous = resource('integration', parentId, parent);
const titles = () => Array.from(document.querySelectorAll('.stage-frame .tick'), (t) => t.getAttribute('title'));
const ending = ['代码审核', '返工', '复测', '复审', '接受'];

function connect(overrides: Record<string, unknown> = {}) {
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/attention': { items: [], complete: true },
    '/workspace': {
      repository: '/repo', target_branch: 'main', head: plan.goal.baseline_commit, read_only: true,
      environments: {}, presets: { source: 'test', rules: {}, roles: [] },
    },
    '/runs': { items: [{ kind: 'stage', id, parent_id: plan.plan_id, label: 'summary', updated_at: stage.created_at }] },
    ['/resources/project-plan/' + plan.plan_id]: resource('project-plan', plan.plan_id, plan),
    ['/resources/consultation/' + consultation.consultation_id]: resource('consultation', consultation.consultation_id, consultation),
    [stagePath]: valid, [parentPath]: previous, ...overrides,
  });
  setTransport(fake);
  return fake.calls;
}

it.each(['zh', 'en'] as const)('keeps a CLI stage visible without claiming the project list is empty (%s)', async (lang) => {
  setLangForTest(lang);
  const later = {
    kind: 'project-plan', id: 'plan-1', label: 'Stage later', reason: 'choose_stage',
    detail: 'Implement later', href: '/plans/plan-1?stage=later',
  };
  const calls = connect({ '/runs': { items: [] }, '/attention': { items: [later], complete: true } });
  await jobs.init();
  render(<HomePage />);
  const link = await screen.findByRole('link', { name: later.label });
  expect(link.getAttribute('href')).toBe(later.href);
  expect(screen.getByText(lang === 'zh' ? '可以领取这个阶段' : 'This stage can be claimed')).toBeTruthy();
  expect(screen.getByRole('link', { name: lang === 'zh' ? '提出目标' : 'New goal' }).getAttribute('href')).toBe('/new');
  expect(calls.some((call) => call.startsWith('POST'))).toBe(false);
  expect(screen.queryByText(/^(还没有项目|No projects yet)$/)).toBeNull();
  expect(screen.getByText(lang === 'zh' ? '新建项目' : 'New project')).toBeTruthy();
});

it.each(['zh', 'en'] as const)('keeps the original home prompt when both lists are empty (%s)', async (lang) => {
  setLangForTest(lang);
  const calls = connect({ '/runs': { items: [] } });
  await jobs.init();
  render(<><Pending /><HomePage /></>);
  await waitFor(() => {
    expect(calls).toContain('GET /attention');
    expect(screen.queryByText('Reads pending')).toBeNull();
  });
  expect(await screen.findByText(lang === 'zh' ? '还没有项目' : 'No projects yet')).toBeTruthy();
  expect(screen.getByRole('link', { name: lang === 'zh' ? '提出目标' : 'New goal' }).getAttribute('href')).toBe('/new');
  expect(screen.queryByRole('link', { name: 'Stage later' })).toBeNull();
});

it('keeps the plan while waiting for the initial job list and does not read the stage early', async () => {
  const calls = connect();
  render(<HomePage />);
  await waitFor(() => expect(titles()).toContain('项目计划'));
  expect(calls).not.toContain('GET ' + stagePath);
  expect(screen.getByText('正在读取阶段…')).toBeTruthy();
  await act(() => jobs.init());
  await waitFor(() => expect(titles().slice(-5)).toEqual(ending));
  expect(screen.queryByText('正在读取阶段…')).toBeNull();
});

it.each(['zh', 'en'] as const)('offers a first-stage retry even with a visible plan (%s)', async (lang) => {
  setLangForTest(lang);
  let blocked = true;
  const calls = connect({ [stagePath]: () => blocked ? { lock_busy: true } : valid });
  await jobs.init();
  render(<HomePage />);
  await waitFor(() => expect(calls).toContain('GET ' + stagePath));
  expect(calls).not.toContain('GET ' + parentPath);
  await screen.findByText(lang === 'zh' ? /暂时无法读取阶段/ : /Cannot read the stage yet/);
  blocked = false;
  fireEvent.click(screen.getByRole('button', { name: lang === 'zh' ? '重新读取' : 'Read again' }));
  await waitFor(() => expect(calls).toContain('GET ' + parentPath));
  await waitFor(() => expect(titles().length).toBeGreaterThan(10));
  expect(calls.filter(c => c === 'GET ' + stagePath)).toHaveLength(2);
  expect(calls.filter(c => c === 'GET ' + parentPath)).toHaveLength(1);
  expect(calls.some(c => c.startsWith('POST'))).toBe(false);
});

it.each([
  ['home', 'other record', { ...valid, data: { ...stage, stage_run_id: 'other' } }],
  ['home', 'other resource', { ...valid, id: 'other' }],
  ['home', 'other kind', { ...valid, kind: 'task' }],
  ['home', 'empty record', { ...valid, data: null }],
  ['stage', 'other record', { ...valid, data: { ...stage, stage_run_id: 'other' } }],
] as const)('rejects mismatched stages with a retry on %s (%s)', async (page, _fault, reply) => {
  let wrong = true;
  const calls = connect({ [stagePath]: () => wrong ? reply : valid });
  await jobs.init();
  render(page === 'home' ? <HomePage /> : <StagePage id={id} />);
  await screen.findByText(/阶段记录与请求不符/);
  if (page === 'stage') expect(screen.queryAllByText('读不到阶段').length).toBeLessThanOrEqual(1);
  expect(calls).not.toContain('GET ' + parentPath);
  expect(titles()).not.toContain('接受');
  wrong = false;
  fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
  await waitFor(() => expect(titles().slice(-5)).toEqual(ending));
  expect(screen.queryByText(/阶段记录与请求不符/)).toBeNull();
});

it.each(['home', 'stage'])('reads the correct full timeline once on %s', async (page) => {
  const calls = connect();
  await jobs.init();
  render(page === 'home' ? <HomePage /> : <StagePage id={id} />);
  await waitFor(() => expect(titles().slice(-5)).toEqual(ending));
  expect(calls.filter(c => c === 'GET ' + parentPath)).toHaveLength(1);
  expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
});

const faults = {
  busy: { lock_busy: true },
  lost: new ApiError(0, 'network', 'offline'),
  absent: new ApiError(404, 'not_found', 'unknown'),
  empty: null,
  envelope: { ...previous, id: 'other' },
  kind: { ...previous, kind: 'task' },
  id: { ...previous, data: { ...parent, integration_id: 'other' } },
  missing: { ...previous, data: null },
  cycle: { ...previous, data: { ...parent, rebased_from: stage.integration.integration_id } },
  child: { ...previous, data: { ...parent, rework: { ...parent.rework, child_id: 'elsewhere' } } },
};

const claim = {
  kind: 'project-plan', id: 'plan-1', label: 'Stage later', reason: 'choose_stage',
  detail: 'Implement later', href: '/plans/plan-1?stage=later',
};
const approval = {
  kind: 'integration', id: 'i1', label: 'Report', reason: 'accept_integration',
  detail: 'Reviewed', href: '/integrations/i1',
};

// Leave the page after a complete read, then return without resetting the session cache.
async function revisitHome(slow: '/runs' | '/attention', hadRows: boolean, fail = false) {
  let back = false;
  const fake = fakeTransport({
    '/jobs': { items: [] },
    '/runs': { items: [] },
    '/attention': () => {
      if (back && fail) return new ApiError(500, 'read_error', 'Inbox offline');
      const items = back ? (hadRows || slow === '/runs' ? [] : [claim]) : (hadRows ? [claim, approval] : []);
      return { items, complete: true };
    },
  });
  let resume!: () => void;
  const gate = new Promise<void>((resolve) => { resume = resolve; });
  setTransport({
    async get<T>(path: string, query?: Query) {
      if (back && path === slow) await gate;
      return fake.get<T>(path, query);
    },
    post: fake.post,
  });
  await jobs.init();
  const page = <><Pending /><HomePage /></>;
  const first = render(page);
  await screen.findByText(hadRows ? approval.label : /^(还没有项目|No projects yet)$/);
  await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
  expect(screen.queryByText(/^(待刷新|pending refresh)$/)).toBeNull();
  first.unmount();
  back = true;
  render(page);
  await screen.findByText('Reads pending');
  await waitFor(() => expect(fake.calls.filter((call) => call === 'GET ' + (slow === '/runs' ? '/attention' : '/runs'))).toHaveLength(2));
  return async () => {
    await act(async () => { resume(); await gate; });
    await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
    expect(fake.calls.sort()).toEqual(['GET /attention', 'GET /attention', 'GET /jobs', 'GET /runs', 'GET /runs']);
  };
}

for (const lang of ['zh', 'en'] as const) {
  const zh = lang === 'zh';
  const empty = zh ? '还没有项目' : 'No projects yet';
  const pending = zh ? '待刷新' : 'pending refresh';
  it.each(['/runs', '/attention'] as const)('does not infer an empty project from cached lists on return (' + lang + ', waiting for %s)', async (slow) => {
    setLangForTest(lang);
    const finish = await revisitHome(slow, false);
    try {
      expect(screen.queryByText(empty)).toBeNull();
      expect(screen.getByText(zh ? '新建项目' : 'New project')).toBeTruthy();
    } finally {
      await finish();
    }
    if (slow === '/runs') {
      expect(screen.getByText(empty)).toBeTruthy();
    } else {
      expect(screen.getByRole('link', { name: claim.label }).getAttribute('href')).toBe(claim.href);
      expect(screen.queryByText(pending)).toBeNull();
      expect(screen.queryByText(empty)).toBeNull();
    }
  });

  it('only attributes verified candidates and timestamps to the corresponding reading (' + lang + ')', async () => {
    setLangForTest(lang);
    const ready = [
      { kind: 'task', id: 't', label: 'Task', reason: 'test_task', detail: '', href: '/tasks/t' },
      { kind: 'stage', id: 's', label: 'Stage', reason: 'integrate_stage', detail: '', href: '/stages/s' },
    ];
    const verified = /候选已核验|阶段审核已通过|candidate is verified|stage review passed/i;
    const stamp = /标着「待刷新」的是|Rows marked .* were read at/;
    const full = { items: ready, complete: true };
    let answer: unknown = full;
    const calls = connect({ '/runs': { items: [] }, '/attention': () => answer });
    await jobs.init();
    render(<HomePage />);
    const refresh = () => fireEvent.click(screen.getByRole('button', { name: zh ? '刷新待办' : 'Refresh the list' }));
    expect(await screen.findAllByText(verified)).toHaveLength(2);

    answer = { items: [claim], complete: false };
    refresh();
    await screen.findByText(stamp);
    expect(screen.getAllByText(pending)).toHaveLength(2);
    expect(screen.getByText(zh ? '可以领取这个阶段' : 'This stage can be claimed')).toBeTruthy();
    expect.soft(screen.queryAllByText(verified)).toHaveLength(0);

    answer = new ApiError(500, 'read_error', 'Offline again');
    refresh();
    await screen.findByText(/Offline again/);
    // The stages are from two different readings. They cannot share a single timestamp.
    expect.soft(screen.queryAllByText(pending)).toHaveLength(3);
    expect.soft(screen.queryByText(stamp)).toBeNull();
    expect.soft(screen.queryAllByText(verified)).toHaveLength(0);
    for (const row of [...ready, claim]) {
      expect(screen.getByRole('link', { name: row.label }).getAttribute('href')).toBe(row.href);
    }

    answer = full;
    refresh();
    await waitFor(() => expect(screen.queryByText(/Offline again/)).toBeNull());
    expect(screen.getAllByText(verified)).toHaveLength(2);
    expect(screen.queryByText(pending)).toBeNull();
    expect(screen.queryByText(claim.label)).toBeNull();
    expect(calls.sort()).toEqual([...Array(4).fill('GET /attention'), 'GET /jobs', 'GET /runs']);
  });

  it.each([false, true])('keeps old inbox links without advertising stale actions (' + lang + ', failure %s)', async (fail) => {
    setLangForTest(lang);
    const finish = await revisitHome('/attention', true, fail);
    const checkPending = () => {
      for (const row of [claim, approval]) {
        const link = screen.getByRole('link', { name: row.label });
        expect(link.getAttribute('href')).toBe(row.href);
        expect(link.closest('li')!.textContent).toContain(pending);
        expect(link.closest('li')!.textContent).not.toMatch(/可以领取|可以接受|can be claimed|ready to accept/i);
      }
    };
    try {
      checkPending();
    } finally {
      await finish();
    }
    if (fail) {
      checkPending();
      expect(screen.getByText(/Inbox offline/)).toBeTruthy();
    } else {
      expect(screen.queryByRole('link', { name: approval.label })).toBeNull();
      expect(screen.getByText(empty)).toBeTruthy();
    }
  });
}

function Pending() {
  return useReadsInFlight() ? <span>Reads pending</span> : null;
}

it.each(Object.keys(faults) as (keyof typeof faults)[])('makes incomplete parent history explicit and retries only that read (%s)', async (fault) => {
  let fail = true;
  const calls = connect({ [parentPath]: () => fail ? faults[fault] : previous });
  await jobs.init();
  render(<><Pending />{fault === 'lost' || fault === 'id' ? <StagePage id={id} /> : <HomePage />}</>);
  await waitFor(() => expect(calls).toContain('GET ' + parentPath));
  await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
  expect(titles()).toContain('接受');
  expect(titles()).not.toContain('代码审核');
  expect(titles()).not.toContain('返工');
  const button = await screen.findByRole('button', { name: '重新读取' });
  expect(screen.getByText(/集成历史/)).toBeTruthy();
  if (fault === 'absent') expect(screen.getByText(/找不到这条记录/)).toBeTruthy();
  if (fault === 'empty') expect(screen.getByText(/集成历史不完整/)).toBeTruthy();
  fail = false;
  fireEvent.click(button);
  await waitFor(() => expect(titles().slice(-5)).toEqual(ending));
  expect(calls.filter(c => c === 'GET ' + stagePath)).toHaveLength(1);
  expect(calls.filter(c => c === 'GET ' + parentPath)).toHaveLength(2);
  expect(calls.some(c => c.startsWith('POST'))).toBe(false);
  expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
});

it('does not remember an empty response or a mismatched stage as the last successful read', async () => {
  const replies = [null, { ...valid, id: 'other' }, new ApiError(0, 'network', 'offline'), valid];
  const calls = connect({ [stagePath]: () => replies.shift() });
  await jobs.init();
  render(<HomePage />);
  for (const warning of [/阶段记录与请求不符/, /阶段记录与请求不符/, /连不上本机服务/]) {
    await screen.findByText(warning);
    expect(screen.queryByText(/上次成功读取/)).toBeNull();
    expect(calls).not.toContain('GET ' + parentPath);
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
  }
  await waitFor(() => expect(titles().slice(-5)).toEqual(ending));
});

it('distinguishes unrecorded history from a real error and avoids a retry loop', async () => {
  const calls = connect({ [parentPath]: new UnrecordedRead(404, 'not_found', 'missing exchange') });
  await jobs.init();
  render(<HomePage />);
  await screen.findByText('这段回放没有录制集成历史。');
  expect(calls.filter(c => c === 'GET ' + parentPath)).toHaveLength(1);
  expect(screen.queryByText(/找不到这条记录/)).toBeNull();
  expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
});

it('follows the rebase parent before the shared rework reservation', async () => {
  const priorChild = stage.integration.integration_id;
  const newer = { ...stage.integration, integration_id: 'rebased', evidence: { ...stage.integration.evidence, rebased_from: priorChild } };
  const original = { integration_id: priorChild, ...stage.integration.evidence, acceptance: null };
  const calls = connect({
    [stagePath]: { ...valid, data: { ...stage, integration: newer } },
    ['/resources/integration/' + priorChild]: resource('integration', priorChild, original),
  });
  await jobs.init();
  render(<HomePage />);
  await waitFor(() => expect(titles()).toContain('返工'));
  expect(calls.filter(c => c.startsWith('GET /resources/integration/'))).toEqual([
    'GET /resources/integration/' + priorChild, 'GET ' + parentPath,
  ]);
  expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
});

// A record can have both an incoming repair and a different, later reservation.
// Keep the incoming id separate from the rework this record itself requested.
const middleId = stage.integration.integration_id;
const middlePath = '/resources/integration/' + middleId;
const newestId = 'in-accepted-second';
const newestCandidate = 'f10a8743c012';
const firstRepair = { ...prior.evidence.rework,
  request: { ...prior.evidence.rework.request, review_round_id: prior.evidence.reviews![0]!.round_id } };
const firstRecord = resource('integration', parentId, { ...parent, rework: firstRepair, rework_parent_id: null });

function twoRepairs(pending: boolean, olderAttempt = false) {
  const secondRound = { ...prior.evidence.reviews![0]!, round_id: 'ir-second', snapshot_id: 'snap-second', test_attempt: 1 };
  const secondRepair = {
    rework_id: 'rw-02', source_id: middleId, child_id: pending ? null : newestId,
    request: { ...firstRepair.request, review_round_id: secondRound.round_id },
    result: pending ? null : { status: 'succeeded' },
  };
  const middleEvidence = {
    ...stage.integration.evidence, rework_parent_id: parentId, rebased_from: null,
    rework: secondRepair, reviews: [secondRound], acceptance: null,
  };
  const middle = { ...stage.integration, evidence: middleEvidence, review_satisfied: false };
  const latest = {
    ...stage.integration, integration_id: newestId, candidate: newestCandidate,
    evidence: {
      ...stage.integration.evidence, rework_parent_id: middleId, rework: secondRepair,
      test: { ...stage.integration.evidence.test!, candidate: newestCandidate },
    },
  };
  const active = pending ? middle : latest;
  const originalTest = middleEvidence.test!;
  const newerTest = { ...originalTest, attempt: 2 };
  const currentStage = {
    ...stage, integration: active, candidate: active.candidate, review_satisfied: !pending,
    review_round_id: active.evidence.reviews![0]!.round_id,
  };
  return {
    [stagePath]: resource('stage', id, currentStage),
    [middlePath]: resource('integration', middleId, {
      integration_id: middleId, candidate: middle.candidate, ...middleEvidence,
      verification: 'verified', test_evidence_verification: 'verified',
      // Synthetic history control. The source review still pins attempt 1.
      ...(olderAttempt && { test: newerTest, test_history: [originalTest, newerTest] }),
    }),
    [parentPath]: firstRecord,
  };
}

const paintLineage = (page: 'home' | 'stage') =>
  render(<><Pending />{page === 'home' ? <HomePage /> : <StagePage id={id} />}</>);
const integrationReads = (calls: string[]) => calls.filter(c => c.startsWith('GET /resources/integration/'));
const afterMerge = () => {
  const steps = titles();
  expect(steps).toContain('合并');
  return steps.slice(steps.indexOf('合并') + 1);
};

for (const page of ['home', 'stage'] as const) {
  it.each([false, true])('keeps the incoming repair when the middle integration starts another on ' + page + ' (pending %s)', async (pending) => {
    const calls = connect(twoRepairs(pending));
    await jobs.init();
    paintLineage(page);
    await waitFor(() => expect(integrationReads(calls)).toEqual(
      (pending ? [parentPath] : [middlePath, parentPath]).map(path => 'GET ' + path),
    ));
    await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
    const throughMiddle = ['测试', '代码审核', '返工', '复测', '复审'];
    if (pending) {
      expect(afterMerge().slice(0, throughMiddle.length)).toEqual(throughMiddle);
      expect(afterMerge().filter(t => t === '复测')).toHaveLength(1);
      expect(afterMerge()).not.toContain('接受');
    } else {
      expect(afterMerge()).toEqual([...throughMiddle, '返工', '复测', '复审', '接受']);
      fireEvent.click(screen.getAllByTitle('复测')[0]!);
      expect(screen.getByText(/历史测试成功/)).toBeTruthy();
    }
    expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
    expect(calls.filter(c => c === 'GET ' + stagePath)).toHaveLength(1);
    expect(calls.some(c => c.startsWith('POST'))).toBe(false);
  });

  it.each([
    ['missing record', new ApiError(404, 'not_found', 'No parent')],
    ['absent rework field', resource('integration', parentId, { ...parent, rework: undefined })],
    ['no reverse edge', resource('integration', parentId, { ...parent, rework: null })],
    ['unrelated source', resource('integration', parentId, { ...parent, rework: { ...firstRepair, source_id: 'elsewhere' } })],
    ['both endpoints wrong', resource('integration', parentId, { ...parent, rework: { ...firstRepair, source_id: 'elsewhere', child_id: 'other' } })],
    ['unpublished child', resource('integration', parentId, { ...parent, rework: { ...firstRepair, child_id: null } })],
    ['other child', resource('integration', parentId, { ...parent, rework: { ...firstRepair, child_id: 'other' } })],
  ] as const)('keeps the current receipt but rejects a mismatched direct repair on ' + page + ' (%s)', async (_reason, invalid) => {
    let bad = true;
    const child = { ...stage.integration, evidence: {
      ...stage.integration.evidence, rework_parent_id: parentId, rework: firstRepair,
    } };
    const calls = connect({
      [stagePath]: resource('stage', id, { ...stage, integration: child, candidate: child.candidate,
        review_round_id: child.evidence.reviews![0]!.round_id }),
      [parentPath]: () => bad ? invalid : firstRecord,
    });
    await jobs.init();
    paintLineage(page);
    await waitFor(() => expect(integrationReads(calls)).toEqual(['GET ' + parentPath]));
    await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
    expect(afterMerge()).toEqual(['复测', '复审', '接受']);
    expect(screen.getByText(/集成历史/)).toBeTruthy();
    const before = calls.length;
    bad = false;
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
    await waitFor(() => expect(afterMerge()).toEqual(['测试', ...ending]));
    expect(calls.slice(before)).toEqual(['GET ' + parentPath]);
    expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
    expect(calls.some(c => c.startsWith('POST'))).toBe(false);
  });

  it('does not infer a repair from shared data on ' + page + ' when the direct parent is explicitly absent', async () => {
    const root = { ...stage.integration, evidence: {
      ...stage.integration.evidence, rework: firstRepair, rework_parent_id: null, rebased_from: null,
    } };
    const calls = connect({ [stagePath]: resource('stage', id, { ...stage, integration: root }) });
    await jobs.init();
    paintLineage(page);
    await waitFor(() => expect(afterMerge()).toContain('接受'));
    await waitFor(() => expect(screen.queryByText('Reads pending')).toBeNull());
    expect(integrationReads(calls)).toEqual([]);
    expect(afterMerge()).toEqual(['测试', '代码审核', '接受']);
    expect(calls.some(c => c.startsWith('POST'))).toBe(false);
  });

  it.each([true, false])('uses explicit rebase history independently of repair evidence on ' + page + ' (shared %s)', async (shared) => {
    const baseId = shared ? middleId : parentId;
    const child = {
      ...stage.integration, integration_id: newestId, candidate: newestCandidate,
      evidence: {
        ...stage.integration.evidence, rebased_from: baseId, rework_parent_id: null,
        rework: shared ? firstRepair : null,
        test: { ...stage.integration.evidence.test!, candidate: newestCandidate },
      },
    };
    const middle = {
      integration_id: middleId, candidate: stage.integration.candidate, ...stage.integration.evidence,
      reviews: [{ ...prior.evidence.reviews![0]!, round_id: 'ir-pre-rebase', snapshot_id: 'snap-pre-rebase' }],
      acceptance: null, rework_parent_id: parentId, rework: firstRepair,
    };
    const calls = connect({
      [stagePath]: resource('stage', id, { ...stage, integration: child, candidate: newestCandidate,
        review_round_id: child.evidence.reviews![0]!.round_id }),
      [middlePath]: resource('integration', middleId, middle),
      [parentPath]: shared ? firstRecord : resource('integration', parentId, { ...parent, rework: null, rework_parent_id: null }),
    });
    await jobs.init();
    paintLineage(page);
    await waitFor(() => expect(afterMerge()).toEqual([
      '测试', '代码审核', ...(shared ? ['返工', '复测', '复审'] : []), '复测', '复审', '接受',
    ]));
    expect(integrationReads(calls)).toEqual((shared ? [middlePath, parentPath] : [parentPath]).map(path => 'GET ' + path));
    expect(screen.queryByRole('button', { name: '重新读取' })).toBeNull();
    expect(calls.some(c => c.startsWith('POST'))).toBe(false);
  });
}

it('does not apply a newer verification to the older test pinned by the repair', async () => {
  const calls = connect(twoRepairs(false, true));
  await jobs.init();
  paintLineage('stage');
  await waitFor(() => expect(afterMerge()).toEqual([
    '测试', '代码审核', '返工', '复测', '复审', '返工', '复测', '复审', '接受',
  ]));
  fireEvent.click(screen.getAllByTitle('复测')[0]!);
  expect(screen.getByText(/曾运行成功，当前证据未核验/)).toBeTruthy();
  expect(calls.some(c => c.startsWith('POST'))).toBe(false);
});

it('counts blocking findings separately from the host observation attached to a repair', () => {
  setLangForTest('zh');
  const count = (findings: unknown[]) => {
    const rework = { ...firstRepair, request: { ...firstRepair.request, findings } };
    const integrationHistory = [{ ...prior, evidence: { ...prior.evidence, rework } }];
    return deriveStory({ stage: collabStage, integrationHistory }).beats.find(b => b.id === 'rework-' + parentId)?.carry;
  };
  const one = { seat: 'reviewer-1', finding: { severity: 'P1', id: 'status' } };
  const two = { seat: 'reviewer-2', finding: { severity: 'P1', id: 'message' } };
  const checks = [{ name: 'exported-status', passed: false }];
  const observation = { host_behavior_observation: { checks }, repair_checks: checks };
  expect(count([one])).toBe('1 条阻塞意见');
  expect(count([one, two])).toBe('2 条阻塞意见');
  expect(count([one, observation])).toBe('1 条阻塞意见');
  expect(count([one, two, observation])).toBe('2 条阻塞意见');
});
