import { render, screen, waitFor } from '@testing-library/react';
import { expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import { remember, useReadsInFlight } from '../api/reads';
import { ApiError } from '../api/transport';
import { WorkspaceProvider } from '../api/workspace';
import { consultation, delegateStage, plan } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { HomePage } from '../pages/HomePage';
import { StagePage } from '../pages/StagePage';
import { fakeTransport } from './fake';

const id = delegateStage.stage_run_id;
const path = '/resources/stage/' + id;
const runs = { items: [{ id, kind: 'stage', label: 'Summary', updated_at: delegateStage.created_at }] };
const roles = ['leaf_executor', 'review'].map((id) => ({
  id, candidates: [{ provider: 'codex', model: 'gpt-6.3-astra', efforts: ['ultra'] }],
}));

function Pending() {
  return useReadsInFlight() ? <span>Reading</span> : null;
}

async function hints(state: string) {
  const stage = structuredClone(delegateStage);
  stage.planning.next_action = { kind: 'project_stage', detail: 'Select a leaf.' };
  if (state === 'no receipt') stage.integration!.evidence!.acceptance = null;
  if (state === 'missing evidence') stage.integration!.evidence = null;
  if (state === 'lost verification') stage.review_satisfied = stage.integration!.review_satisfied = false;
  if (['merge', 'running', 'unclaimed', 'waiting', 'blocked', 'no executor', 'scratch', 'unverified'].includes(state)) {
    stage.integration = stage.candidate = null;
    stage.candidate_verified = stage.review_satisfied = stage.tests_passed = false;
    stage.can_integrate = state === 'merge';
    const leaf = stage.leaves[1]!;
    if (!stage.can_integrate) {
      leaf.candidate_verified = false;
      leaf.implementation = leaf.candidate = leaf.task_run_id = null;
    }
    if (!stage.can_integrate && state !== 'running') {
      leaf.planning = leaf.planning_run_id = null;
      leaf.review_ready = false;
    }
    if (state === 'waiting') leaf.unmet_dependencies = ['pending'];
    if (state === 'blocked') stage.leaf_dispatch_blocked = true;
    if (state === 'unverified') stage.split_verified = false;
    if (state === 'scratch') stage.scratch_workspace_id = id;
  }
  const record = { kind: 'stage', id, data: stage, artifacts: [] };
  const offline = new ApiError(0, 'network', 'offline');
  if (state === 'stale') remember('timeline-stage/' + id, record);
  if (state === 'stale runs') remember('runs', runs);
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/attention': { items: [], complete: true },
    '/workspace': { repository: '/repo', read_only: false, presets: { roles: state === 'no executor' ? [] : roles } },
    '/runs': state === 'stale runs' ? offline : runs,
    [path]: state === 'stale' || state === 'missing' ? offline : record,
    ['/resources/project-plan/' + plan.plan_id]: { id: plan.plan_id, data: plan },
    ['/resources/consultation/' + consultation.consultation_id]: { id: consultation.consultation_id, data: consultation },
  });
  setTransport(fake);
  await jobs.init();
  render(<WorkspaceProvider><Pending /><HomePage /><StagePage id={id} /></WorkspaceProvider>);
  await waitFor(() => {
    expect(fake.calls.filter((call) => call === 'GET ' + path)).toHaveLength(2);
    expect(screen.queryByText('Reading')).toBeNull();
  });
  expect(fake.calls.filter((call) => call === 'GET /workspace')).toHaveLength(1);
  expect(fake.calls.some((call) => call.startsWith('POST') || call.startsWith('GET /resources/integration/'))).toBe(false);
  const home = document.querySelector('.home-below .next-note')!.textContent;
  const split = document.querySelector('.section-head .next-note')?.textContent ?? '';
  return { home, split };
}

it.each(['zh', 'en'] as const)('points to the recorded integration and receipt after acceptance (%s)', async (lang) => {
  setLangForTest(lang);
  const { home, split } = await hints('accepted');
  expect(home).toMatch(lang === 'zh' ? /集成.*接受收据/ : /integration.*acceptance receipt/);
  expect(split).toBe(home);
  expect(home).not.toMatch(/领取子卡|Claim the leaf|Select a leaf/);
  expect(screen.getByRole('link', { name: lang === 'zh' ? '打开阶段' : 'Open stage' }).getAttribute('href')).toBe('/stages/' + id);
  expect(screen.getByRole('link', { name: lang === 'zh' ? '打开集成' : 'Open integration' }).getAttribute('href'))
    .toBe('/integrations/' + delegateStage.integration!.integration_id);
});

it.each(['no receipt', 'missing evidence', 'lost verification'])('points to the integration without claiming delivery for %s', async (state) => {
  const { home, split } = await hints(state);
  expect(home).toContain('集成');
  expect(split).toBe(home);
  expect(home).not.toMatch(/已交付|交付完成|领取子卡|Select a leaf/);
  if (state !== 'lost verification') expect(home).not.toContain('收据');
});

it('keeps the split instruction and its original detail for a claimable leaf', async () => {
  const { home, split } = await hints('unclaimed');
  expect(home).toContain('拆分已核验，去领取子卡。Select a leaf.');
  expect(split).toBe(home);
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '领取子卡' }).disabled).toBe(false);
});

it('points to the merge when all leaves are verified and there is no integration yet', async () => {
  const { home, split } = await hints('merge');
  expect(home).toContain('合并子卡');
  expect(split).toBe(home);
  expect(home).not.toMatch(/收据|领取子卡|Select a leaf/);
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '合并子卡' }).disabled).toBe(false);
});

it.each(['running', 'waiting', 'blocked', 'no executor', 'unverified', 'scratch', 'missing', 'stale', 'stale runs'])(
  'avoids outdated advice when there is no available claim or current reading (%s)', async (state) => {
    const { home, split } = await hints(state);
    expect(home).not.toMatch(/领取子卡|Select a leaf|合并子卡|交付完成|接受收据/);
    if (state !== 'stale runs') expect(split).not.toMatch(/领取子卡|Select a leaf|合并子卡|交付完成|接受收据/);
    if (['missing', 'stale', 'stale runs'].includes(state)) expect(home).toBe('打开阶段查看当前状态。');
  },
);
