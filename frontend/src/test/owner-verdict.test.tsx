import { render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { Job, WholeTaskOwner } from '../api/types';
import { endingText, jobBadge, jobEnding } from '../components/Badge';
import { setLangForTest } from '../i18n';
import { WholeTaskOwnerPanel } from '../pages/WholeTaskOwnerPanel';
import { fakeTransport } from './fake';

const candidate = 'a'.repeat(40);
const author = { model: 'gpt-6.3-astra', effort: 'ultra', provider: 'codex' };
const approved = {
  candidate, seat: author, outcome: 'approved' as const, summary: 'No issues.', findings: [],
};
const passed: WholeTaskOwner = {
  goal_id: 'g', status: 'approved', candidate, checkpoint_candidate: candidate, implementation: author,
  attempts: [{ attempt: 1, status: 'delivered' }], review: approved, independently_reviewed: true, delivery_verified: true,
  public_verification: { candidate, status: 'passed' }, workflow_outcome: 'checks_and_review_passed',
};
const panel = (owner: WholeTaskOwner) => <WholeTaskOwnerPanel owner={owner} goalId="g" />;
const selected = (status: string, plan_statuses: Record<string, string>, sha = candidate) => ({
  ...approved, selected_public_tests: { status, plan_statuses, candidate: sha },
});

async function setup() {
  const candidates = [{ ...author, efforts: ['ultra'] }];
  setTransport(fakeTransport({
    '/jobs': { items: [] },
    '/workspace': { read_only: false, presets: { roles: ['implementation', 'review'].map((id) => ({ id, candidates })) } },
  }));
  await jobs.init();
}

it.each(['zh', 'en'] as const)('keeps the real counterexample visible beside the approval (%s)', async (lang) => {
  setLangForTest(lang);
  await setup();
  const zh = lang === 'zh';
  const page = render(panel({
    ...passed, workflow_outcome: 'open', review: selected('failed', { main: 'passed', boundary: 'failed' }),
  }));
  const facts = within(page.container.querySelector('dl')!);
  expect(facts.getByText(zh ? '公开检查通过' : 'Public checks passed')).toBeTruthy();
  expect(facts.getByText(zh ? '独审通过' : 'Approved by the independent reviewer')).toBeTruthy();
  expect(facts.getByText(zh ? '补充检查失败' : 'Additional checks failed').className).toContain('badge-fail');
  expect(facts.getByText(zh ? '整题仍待处理' : 'Whole task still open').className).toContain('badge-warn');
  expect(page.container.textContent).not.toContain(zh ? '检查和独审均通过' : 'Checks and independent review passed');
  if (!zh) expect(page.container.textContent).not.toMatch(/[一-鿿]/);
});

it('requires a current positive readback and treats empty registrations differently from missing measurements', async () => {
  await setup();
  const view = render(panel({ ...passed, review: selected('passed', { plan: 'passed' }) }));
  expect(screen.getByText('补充检查通过')).toBeTruthy();
  expect(screen.getByText('检查和独审均通过').className).toContain('badge-ok');
  for (const review of [approved, selected('unverified', {})]) {
    view.rerender(panel({ ...passed, review }));
    expect(screen.getByText('本轮没有登记补充检查')).toBeTruthy();
    expect(screen.getByText('检查和独审均通过')).toBeTruthy();
  }
  for (const review of [selected('unverified', { plan: 'unverified' }), selected('passed', { plan: 'unverified' }),
    selected('failed', { plan: 'failed' }, 'old')]) {
    view.rerender(panel({ ...passed, review }));
    expect(screen.queryByText('检查和独审均通过')).toBeNull();
    expect(screen.queryByText('补充检查失败')).toBeNull();
    expect(screen.getByText('补充检查未核验')).toBeTruthy();
  }
  view.rerender(panel({ ...passed, review: { ...selected('failed', { plan: 'failed' }), candidate: 'old' } }));
  expect(screen.getByText('尚未独审')).toBeTruthy();
  expect(screen.queryByText('补充检查失败')).toBeNull();
  expect(screen.queryByText('检查和独审均通过')).toBeNull();
  view.rerender(panel({ ...passed, independently_reviewed: false, workflow_outcome: 'open', status: 'candidate_ready' }));
  expect(screen.getByText(/历史意见/).textContent).toContain('独审通过');
  expect(screen.queryByText('独审通过')).toBeNull();
  view.rerender(panel({ ...passed, workflow_outcome: undefined, independently_reviewed: undefined }));
  expect(screen.getByText('整题结果未核验')).toBeTruthy();
  expect(screen.queryByText('检查和独审均通过')).toBeNull();
  view.rerender(panel(passed));
  expect(screen.getByText('检查和独审均通过')).toBeTruthy();
});

it.each(['zh', 'en'] as const)('requires both current flags before crediting the review and additional checks (%s)', async (lang) => {
  setLangForTest(lang);
  await setup();
  const zh = lang === 'zh';
  const review = selected('passed', { plan: 'passed' });
  const page = render(panel({ ...passed, review }));
  const approval = zh ? '独审通过' : 'Approved by the independent reviewer';
  const green = zh ? '补充检查通过' : 'Additional checks passed';
  expect(screen.getByText(approval)).toBeTruthy();
  expect(screen.getByText(green)).toBeTruthy();
  for (const flags of [
    { independently_reviewed: undefined, delivery_verified: undefined },
    { independently_reviewed: undefined }, { delivery_verified: undefined },
    { independently_reviewed: false }, { delivery_verified: false },
  ]) {
    page.rerender(panel({ ...passed, review, ...flags }));
    expect(screen.queryByText(approval)).toBeNull();
    expect(screen.queryByText(green)).toBeNull();
    expect(screen.getByText(zh ? /历史意见/ : /Historical verdict/).textContent).toContain(approval);
    expect(screen.getByText(zh ? '补充检查未核验' : 'Additional checks unverified')).toBeTruthy();
    expect(screen.getByText(zh ? '整题结果未核验' : 'Whole-task outcome unverified')).toBeTruthy();
    page.rerender(panel({ ...passed, review: selected('failed', { plan: 'failed' }), ...flags }));
    expect(screen.getByText(zh ? '历史记录 · 补充检查失败' : 'Historical record · Additional checks failed')).toBeTruthy();
  }
});

it('labels both requests and leaves the unreported runtime model and effort unknown', async () => {
  await setup();
  const view = render(panel(passed));
  const facts = within(view.container.querySelector('dl')!);
  expect(facts.getAllByText('请求')).toHaveLength(2);
  expect(facts.getAllByText('未确认')).toHaveLength(4);
  expect(view.container.querySelectorAll('dl .ev-model')).toHaveLength(0);
  expect(facts.getAllByText(author.model + ' · ultra')).toHaveLength(2);
});

it('distinguishes an unconfirmed stop from an ordinary failed attempt', async () => {
  await setup();
  const page = render(panel({ ...passed, status: 'failed', workflow_outcome: 'open', failure_category: 'cleanup_incomplete' }));
  const run = () => screen.getByRole('button', { name: '继续整题实施' }) as HTMLButtonElement;
  const review = () => screen.getByRole('button', { name: '审核当前整题候选' }) as HTMLButtonElement;
  await screen.findByRole('group', { name: '独立审核' });
  expect(page.container.textContent).toContain('停止或清理尚未确认');
  expect(run().disabled).toBe(true);
  expect(review().disabled).toBe(true);
  page.rerender(panel({ ...passed, status: 'failed', workflow_outcome: 'open', failure_category: 'timeout' }));
  expect(await screen.findByText('整题操作超时')).toBeTruthy();
  expect(run().disabled).toBe(false);
  expect(review().disabled).toBe(false);
});

const work = (extra: Partial<Job> = {}): Job => ({
  job_id: 'work', action: 'project.owner.work', state: 'finished', exit_code: 0,
  result: { workflow_outcome: 'open' }, error: null, ...extra,
});

it('separates a completed work invocation from a successful workflow, including legacy receipts', () => {
  expect(jobBadge(work())).toEqual({ tone: 'warn', label: '已结束，整题仍待处理' });
  expect(endingText('整题', work())).toContain('整题仍待处理');
  expect(jobBadge(work({ result: {} })).tone).not.toBe('ok');
  expect(jobBadge(work({ result: { workflow_outcome: 'checks_and_review_passed' } }))).toEqual({ tone: 'ok', label: '检查和独审均通过' });
  expect(jobEnding(work({ action: 'project.owner.run' }))).toBe('done');
  expect(jobEnding(work({ state: 'interrupted' }))).toBe('interrupted');
  expect(jobEnding(work({ exit_code: 2, error: { code: 'bad', message: 'bad' }, error_kind: 'refused' }))).toBe('refused');
  setLangForTest('en');
  expect(jobBadge(work()).label).toBe('Finished, whole task still open');
});

it('does not claim successful completion without an observed exit or attribute a different action to the owner', () => {
  const noExit = work({ exit_code: null, result: { workflow_outcome: 'checks_and_review_passed' } });
  expect(jobEnding(noExit)).not.toBe('done');
  expect(endingText('整题', noExit)).toContain('整题结果未核验');
  const timeout = work({ exit_code: 1, error_kind: 'timeout', error: { code: 'cli_timeout', message: 'details' } });
  expect(jobBadge(timeout).label).toBe('整题操作超时');
  expect(jobBadge({ ...timeout, action: 'task.test' }).label).not.toContain('整题');
});

it.each([
  ['timeout', 'cli_timeout', '整题操作超时', 'Whole-task operation timed out'],
  ['cleanup_incomplete', 'cli_cleanup_incomplete', '停止或清理尚未确认', 'Stop or cleanup unconfirmed'],
  ['cancelled', 'cli_cancelled', '已取消', 'Cancelled'],
])('reports the confirmed stop diagnosis %s without relying on cancel_requested_at', (failure_category, code, zh, en) => {
  const cancelled = failure_category === 'cancelled';
  const job = work({ exit_code: cancelled ? 130 : 1, error_kind: cancelled ? 'cancelled' : 'failed',
    error: { code, message: 'details' }, result: { failure_category, workflow_outcome: 'open' } });
  expect(jobBadge(job).label).toBe(zh);
  setLangForTest('en');
  expect(jobBadge(job).label).toBe(en);
  expect(jobEnding(work({ cancel_requested_at: 'now', result: { workflow_outcome: 'checks_and_review_passed' } }))).toBe('done');
});

const ownerReceipt = {
  kind: 'project_owner', scope: 'whole_task', status: 'approved', workflow_outcome: 'checks_and_review_passed',
};

it.each([
  ['project.owner.work', 'timeout', 0],
  ['project.owner.work', 'cancelled', 0],
  ['project.owner.run', 'cleanup_incomplete', 0],
  ['project.owner.run', 'timeout', 130],
  ['project.owner.review', 'cleanup_incomplete', 130],
  ['project.owner.review', 'cancelled', 1],
] as const)('leaves a historical %s receipt unverified when %s conflicts with exit %i', (action, failure_category, exit_code) => {
  const result = Object.freeze({ ...ownerReceipt, failure_category });
  const job = Object.freeze(work({ action, exit_code, error_kind: null, result }));
  expect.soft(jobEnding(job)).toBe('open');
  expect.soft(jobBadge(job)).toEqual({ tone: 'warn', label: '整题结果未核验' });
  expect.soft(endingText('整题', job)).toBe('整题结果未核验');
  setLangForTest('en');
  expect(jobBadge(job)).toEqual({ tone: 'warn', label: 'Whole-task outcome unverified' });
  expect(endingText('Owner', job)).toBe('Whole-task outcome unverified');
});

it('does not trust an open workflow label on a contradictory stop receipt', () => {
  const job = work({ result: { ...ownerReceipt, workflow_outcome: 'open', failure_category: 'cancelled' } });
  expect(jobBadge(job)).toEqual({ tone: 'warn', label: '整题结果未核验' });
  expect(endingText('整题', job)).toBe('整题结果未核验');
});

it('shows an output save failure even when the retained owner receipt carries a stale cancellation', () => {
  const error = { code: 'cli_io_failed', message: 'The CLI output could not be saved.' };
  const result = { ...ownerReceipt, failure_category: 'cancelled' };
  const job = work({ exit_code: 0, error, error_kind: 'failed', result });
  expect.soft(jobEnding(job)).toBe('failed');
  expect.soft(jobBadge(job)).toEqual({ tone: 'fail', label: '失败' });
  expect.soft(endingText('整题', job)).toContain(error.message);
  expect(jobEnding({ ...job, exit_code: 130 })).toBe('cancelled');
  expect(jobEnding({ ...job, error_kind: 'cancelled', error: { code: 'cli_cancelled', message: 'Stopped.' } })).toBe('cancelled');
  expect(jobEnding({ ...job, action: 'project.plan', exit_code: 1,
    result: { status: 'failed', error: { failure_category: 'cancelled' } } })).toBe('cancelled');
});

it('keeps matching owner stops, service errors and unfinished jobs distinct from contradictory history', () => {
  const result = { ...ownerReceipt, failure_category: 'timeout' };
  expect(jobEnding(work({ exit_code: 130, result: { ...ownerReceipt, failure_category: 'cancelled' } }))).toBe('cancelled');
  for (const failure_category of ['timeout', 'cleanup_incomplete']) {
    expect(jobEnding(work({ exit_code: 1, result: { ...ownerReceipt, failure_category } }))).toBe('unmet');
  }
  const error = { code: 'cli_timeout', message: 'details' };
  expect(jobBadge(work({ result, error, error_kind: 'timeout' })).label).toBe('整题操作超时');
  expect(jobEnding(work({ result, error }))).toBe('errored');
  expect(jobEnding(work({ result, error_kind: 'cancelled' }))).toBe('cancelled');
  expect(jobEnding(work({ result, state: 'interrupted' }))).toBe('interrupted');
  expect(jobEnding(work({ result, state: 'cancelling' }))).toBe('unfinished');
});

it('limits the conflict check to the whole-task owner action and top-level receipt', () => {
  const result = { ...ownerReceipt, failure_category: 'timeout' };
  expect(jobEnding(work({ action: 'project.owner.show', result }))).toBe('done');
  expect(jobEnding(work({ result: { ...result, kind: 'other' } }))).toBe('done');
  expect(jobEnding(work({ result: { ...result, scope: 'other' } }))).toBe('done');
  expect(jobEnding(work({ result: { ...ownerReceipt, attempts: [{ failure_category: 'cancelled' }] },
    cancel_requested_at: 'earlier' }))).toBe('done');
  expect(jobEnding(work({ action: 'project.plan', exit_code: 1,
    result: { status: 'failed', error: { failure_category: 'cancelled' } } }))).toBe('cancelled');
});
