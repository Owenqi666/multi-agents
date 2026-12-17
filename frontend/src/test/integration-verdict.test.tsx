import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { IntegrationRecord, ReviewRound } from '../api/types';
import { WorkspaceProvider } from '../api/workspace';
import { setLangForTest } from '../i18n';
import { IntegrationPage } from '../pages/IntegrationPage';
import { ReworkOutcome } from '../pages/IntegrationExtras';
import { ReviewPage } from '../pages/ReviewPage';
import { fakeTransport } from './fake';

const candidate = { commit: 'a'.repeat(40), tree: 't', ref: 'refs/test' };
const criterion = { task_run_id: 'run1', task_hash: 'hash1', ordinal: 1, text: 'Return ready on success' };
const review: ReviewRound = {
  round_id: 'r1', snapshot_id: 's1', status: 'ready_for_assessment', metadata: { kind: 'review', created_at: 't' },
  seats: [], assessment: { status: 'ready', reasons: [], groups: [] }, test_attempt: 1,
  verification: 'verified', source_current: true, current_eligible: true,
};
const current: IntegrationRecord = {
  integration_id: 'i', status: 'ready', verification: 'verified', target_ref: 'main', target_is_current: true, candidate,
  members: [{ task_run_id: 'run1', attempt: 1, planning_run_id: 'plan', task_input: { card: { id: 'CARD' } } }],
  conflict: null, rebased_from: null, test: { attempt: 1, status: 'succeeded', candidate },
  test_evidence_verification: 'verified', reviews: [review], current_eligible: true, blocking_findings: [],
  acceptance: null, rework: null, superseded_by: null, acceptance_criteria: [criterion],
};
const old = { ...review, verification: 'unverified', source_current: false, current_eligible: false };
const gate = (status: string, measured = status) => ({
  plan: { integration_id: 'i', candidate: candidate.commit }, independently_reviewed: true, passed: status === 'passed',
  rows: [{ ...criterion, status, measured_status: measured }],
});
const packet = (passed: boolean | null) => ({ candidate: candidate.commit, passed });

async function show(record: IntegrationRecord) {
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/workspace': { read_only: false, presets: { roles: [] } },
    '/resources/integration/i': { kind: 'integration', id: 'i', data: record, artifacts: [] },
    '/integrations/i/rework-eligibility': { integration_id: 'i', findings: [], eligible: false },
  });
  setTransport(fake);
  await jobs.init();
  const view = render(<IntegrationPage id="i" />);
  await screen.findByText('main');
  return { ...view, calls: fake.calls };
}

const accept = () => screen.getByRole('button', { name: '接受' }) as HTMLButtonElement;

it.each(['zh', 'en'] as const)('links the unresolved confirmation of a rebuilt integration (%s)', async (lang) => {
  setLangForTest(lang);
  const rebuilt = { ...current, current_eligible: false, reviews: [], rebased_from: 'earlier',
    unresolved_confirmation_round_id: 'previous-confirmation' };
  const { container, calls } = await show(rebuilt);
  expect(screen.queryByRole('button', { name: /开始审核|Start review/i })).toBeNull();
  const link = container.querySelector('a[href="/reviews/previous-confirmation"]');
  expect(link?.textContent).toMatch(lang === 'zh' ? /交叉确认/ : /cross-confirmation/i);
  expect(container.textContent).not.toContain('--historical-confirmation');
  expect(screen.getByRole<HTMLButtonElement>('button', { name: lang === 'zh' ? '重新测试' : 'Test again' }).disabled).toBe(false);
  expect(calls.some((call) => call.startsWith('POST'))).toBe(false);
});

it.each(['zh', 'en'] as const)('explains how to finish a historical confirmation (%s)', async (lang) => {
  setLangForTest(lang);
  const blocked = { ...old, confirmation_round_id: 'missing-seat',
    assessment: { status: 'incomplete' as const, reasons: ['confirmation_round_incomplete'], groups: [] } };
  const { container } = await show({ ...current, current_eligible: false, reviews: [blocked] });
  expect(container.textContent).toContain('--historical-confirmation');
  expect(container.textContent).toMatch(lang === 'zh' ? /重新审核/ : /fresh review/i);
  expect(container.querySelector('a[href="/reviews/missing-seat"]')).not.toBeNull();
  expect(screen.queryByRole('button', { name: /补跑|Retry/i })).toBeNull();
});

it.each(['zh', 'en'] as const)('explains what a matching acceptance receipt can preserve after target movement (%s)', async (lang) => {
  setLangForTest(lang);
  const { container } = await show({ ...current, target_is_current: false });
  expect(container.textContent).toMatch(lang === 'zh' ? /目标分支移动后.*原接受收据/ : /target branch moves.*original acceptance receipt/);
  expect(container.textContent).toMatch(lang === 'zh' ? /另行在 Git 中合并/ : /merge separately in Git/i);
  expect(container.textContent).not.toMatch(/接受不影响|Acceptance does not change which stages unlock/);
  expect((screen.getByRole('button', { name: lang === 'zh' ? '接受' : 'Accept' }) as HTMLButtonElement).disabled).toBe(true);
});

const complete: ReviewRound = { ...review, seats: [{
  key: 'seat-1', provider: 'codex', requested_model: 'gpt-6.3-astra', requested_effort: 'ultra', current_attempt: 1,
  attempts: [{ number: 1, status: 'succeeded', reported_model: null, reported_effort: null }],
}] };

const missed = {
  ...complete, verification: 'unverified', current_eligible: false, unresolved_behavior_round_id: 'red-123',
  source_errors: ['private/archive/path'], behavior_evidence: packet(true), acceptance_evidence: gate('passed'),
};
const conflict: IntegrationRecord = {
  ...current, current_eligible: false, reviews: [{ ...old, round_id: 'red-123', behavior_evidence: packet(false) }, missed],
};

async function openHistory(record: IntegrationRecord, readOnly = false) {
  const submit = vi.fn(({ action }: { action: string }) => ({ job_id: action === 'integration.rebase' ? 'rebase' : 'recheck', state: 'queued' }));
  const candidates = [{ provider: 'codex', model: 'gpt-6.3-astra', efforts: ['ultra'] }];
  const fake = fakeTransport({
    '/jobs': { items: [] }, '/jobs/recheck': { job_id: 'recheck', state: 'finished', action: 'integration.review', exit_code: 1 },
    '/jobs/rebase': { job_id: 'rebase', state: 'finished', action: 'integration.rebase', exit_code: 0,
      resources: [{ kind: 'integration', id: 'i' }, { kind: 'integration', id: 'rebased' }] },
    '/workspace': { read_only: readOnly, presets: { roles: [{ id: 'review', candidates }, { id: 'advisor', candidates }] } },
    '/resources/integration/i': { kind: 'integration', id: 'i', data: record, artifacts: [] },
    '/integrations/i/rework-eligibility': { integration_id: 'i', findings: [], eligible: false },
  }, { '/jobs': submit });
  setTransport(fake);
  await jobs.init();
  const view = render(<WorkspaceProvider><IntegrationPage id="i" /></WorkspaceProvider>);
  await screen.findByText('main');
  return { ...view, submit };
}

it.each(['zh', 'en'] as const)('shows how to require evidence before starting an ordinary review (%s)', async (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const { container, submit } = await openHistory({ ...current, current_eligible: false, reviews: [] });
  const start = screen.getByRole('button', { name: zh ? '开始审核' : 'Start review' });
  const guidance = screen.getByText(/integration register-acceptance/);
  expect(guidance.textContent).toContain('--plan');
  expect(guidance.textContent).toContain('integration review --behavior-evidence');
  expect(guidance.textContent).toMatch(zh ? /可能遗漏需求/ : /can miss requirements/);
  expect(guidance.compareDocumentPosition(start) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  if (!zh) expect(container.textContent).not.toMatch(/[一-鿿]/);
  expect(submit).not.toHaveBeenCalled();
});

it.each(['zh', 'en'] as const)('warns that a registered plan needs fresh observations after retesting (%s)', async (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const plan = { integration_id: 'i', candidate: candidate.commit, rows: [criterion] };
  const { container, submit } = await openHistory({
    ...current, current_eligible: false, test: { ...current.test!, attempt: 2 },
    reviews: [{ ...old, acceptance_evidence: gate('passed'), behavior_evidence: packet(true) }],
    acceptance_evidence: { ...gate('unverified'), plan, independently_reviewed: false },
  });
  const guidance = screen.getByText(/integration review --behavior-evidence/);
  expect(guidance.textContent).toMatch(zh ? /已登记/ : /already registered/i);
  expect(guidance.textContent).toMatch(zh ? /不会提交.*实测/ : /does not submit.*observations/i);
  expect(guidance.textContent).toMatch(zh ? /费用/ : /cost/i);
  expect(container.textContent).not.toMatch(/实测通过|Measurement passed|覆盖已核验|Coverage verified/);
  expect(screen.getByRole<HTMLButtonElement>('button', { name: zh ? '接受' : 'Accept' }).disabled).toBe(true);
  expect(screen.getByRole<HTMLButtonElement>('button', { name: zh ? '开始审核' : 'Start review' }).disabled).toBe(false);
  expect(submit).not.toHaveBeenCalled();
});

it('ignores a registered plan for another candidate', async () => {
  const plan = { integration_id: 'i', candidate: 'b'.repeat(40), rows: [criterion] };
  const { container } = await openHistory({
    ...current, current_eligible: false, reviews: [], acceptance_evidence: { ...gate('passed'), plan },
  });
  expect(screen.getByText(/integration register-acceptance/)).toBeTruthy();
  expect(container.textContent).not.toMatch(/已登记|实测通过|覆盖已核验/);
});

it.each(['zh', 'en'] as const)('explains how to correct an unrelated result on this commit (%s)', async (lang) => {
  setLangForTest(lang);
  const local = { ...missed, unresolved_behavior_integration_id: 'prior-id' };
  const { container, submit } = await openHistory({ ...conflict, reviews: [local] });
  expect(await screen.findByText(/--supersede-behavior-evidence/)).toBeTruthy();
  expect(container.textContent).toContain(lang === 'zh' ? '本轮' : 'this round');
  expect(container.textContent).toContain('--behavior-evidence');
  expect(submit).not.toHaveBeenCalled();
});

it('withholds registration guidance in an archive', async () => {
  const { container } = await openHistory({ ...current, current_eligible: false, reviews: [] }, true);
  expect(container.textContent).not.toContain('integration register-acceptance');
  expect(screen.queryByRole('button', { name: '开始审核' })).toBeNull();
});

it.each(['zh', 'en'] as const)('offers an explicit review to recover an omitted check without automatic rework (%s)', async (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const { container, submit } = await openHistory(conflict);
  expect(screen.getByRole('link', { name: zh ? /查看原审核轮/ : /View original review/ }).getAttribute('href')).toBe('/reviews/red-123');
  expect(container.textContent).toContain('--supersede-behavior-evidence');
  expect(screen.queryByText(/integration register-acceptance/)).toBeNull();
  expect(container.textContent).not.toContain('private/archive/path');
  if (!zh) expect(container.textContent).not.toMatch(/[一-鿿]/);
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(screen.getByRole<HTMLButtonElement>('button', { name: zh ? '接受' : 'Accept' }).disabled).toBe(true);
  expect(submit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('radio', { name: zh ? '单席' : 'One seat' }));
  const restore = screen.getByRole<HTMLButtonElement>('button', { name: zh ? '恢复原检查并复审' : 'Restore checks and review' });
  await waitFor(() => expect(restore.disabled).toBe(false));
  fireEvent.click(restore);
  fireEvent.click(restore);
  await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({
    action: 'integration.review',
    args: { integration_id: 'i', test_attempt: 1, seats: [{ provider: 'codex', model: 'gpt-6.3-astra', effort: 'ultra' }], auto_rework: false },
  }));
});

const interruptedAmendment: ReviewRound = { ...missed, repeat_amendment: true };

it.each(['zh', 'en'] as const)('reviews the saved amendment after a missing execution receipt without restoring old checks (%s)', async (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const { container, submit } = await openHistory({ ...conflict, reviews: [conflict.reviews[0]!, interruptedAmendment] });
  expect(screen.getByRole('link', { name: zh ? /查看原审核轮/ : /View original review/ }).getAttribute('href')).toBe('/reviews/red-123');
  expect(screen.getByRole<HTMLButtonElement>('button', { name: zh ? '接受' : 'Accept' }).disabled).toBe(true);
  expect(container.textContent).toMatch(zh ? /更正审核中断.*执行回执/ : /amendment review.*execution receipt/i);
  expect(container.textContent).not.toMatch(/回执未保存|回执不存在|before the execution receipt was saved|receipt (was not saved|is missing)/i);
  expect(container.textContent).toMatch(zh ? /无法核验执行回执/ : /execution receipt could not be verified/i);
  expect(container.textContent).toMatch(zh ? /同一次测试.*更正快照/ : /same test.*amendment snapshot/i);
  expect(container.textContent).not.toMatch(/恢复原检查|restore.*checks|--supersede-behavior-evidence|private\/archive/i);
  if (!zh) expect(container.textContent).not.toMatch(/[一-鿿]/);
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(submit).not.toHaveBeenCalled();
  const button = screen.getByRole<HTMLButtonElement>('button', { name: zh ? '独立复审更正快照' : 'Review amendment independently' });
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  fireEvent.click(button);
  const seat = { provider: 'codex', model: 'gpt-6.3-astra', effort: 'ultra' };
  await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({
    action: 'integration.review', args: { integration_id: 'i', test_attempt: 1, seats: [seat, seat], auto_rework: false },
  }));
});

it.each(['flag alone', 'passed', 'older flag', 'signed', 'archive', 'moved', 'superseded', 'other test', 'other candidate', 'unverified', 'confirmation'] as const)(
  'does not offer a new amendment review without both current signals and review authority (%s)', async (reason) => {
    const record: IntegrationRecord = { ...conflict, reviews: [interruptedAmendment] };
    const later = { ...complete, round_id: 'later' };
    switch (reason) {
      case 'flag alone': record.reviews = [{ ...later, repeat_amendment: true }]; record.current_eligible = true; break;
      case 'passed': record.reviews.push(later); record.current_eligible = true; break;
      case 'older flag': record.reviews.push({ ...missed, round_id: 'newer' }); break;
      case 'signed':
        record.acceptance = { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' };
        record.test_evidence_verification = 'unverified';
        break;
      case 'moved': record.target_is_current = false; break;
      case 'superseded': record.superseded_by = 'new'; break;
      case 'other test': record.test = { ...current.test!, attempt: 2 }; break;
      case 'other candidate': record.test = { ...current.test!, candidate: 'other' }; break;
      case 'unverified': record.test_evidence_verification = 'unverified'; break;
      case 'confirmation': record.reviews.unshift({ ...old, round_id: 'prior', confirmation_round_id: 'confirm',
        assessment: { ...review.assessment!, reasons: ['confirmation_targets_unanswered'] } }); break;
    }
    const { container, submit } = await openHistory(record, reason === 'archive');
    expect(container.textContent).not.toMatch(/更正审核中断|独立复审更正快照/);
    if (reason === 'flag alone' || reason === 'passed') {
      expect(screen.queryByRole('link', { name: /查看原审核轮/ })).toBeNull();
      await waitFor(() => expect(accept().disabled).toBe(false));
    } else {
      expect(screen.getByRole('link', { name: /查看原审核轮/ }).getAttribute('href')).toBe('/reviews/red-123');
      expect(!!screen.queryByRole('button', { name: '恢复原检查并复审' })).toBe(reason === 'older flag');
      if (reason === 'signed') {
        expect(screen.getByText('原接受收据已保留')).toBeTruthy();
        expect(screen.queryByRole('button', { name: /审核|测试|接受/ })).toBeNull();
      }
    }
    expect(submit).not.toHaveBeenCalled();
  });

it.each([['zh', true], ['zh', false], ['en', true], ['en', false]] as const)(
  'retains the old receipt but explains why the prerequisite is unresolved (%s, current target %s)', async (lang, targetCurrent) => {
    setLangForTest(lang);
    const zh = lang === 'zh';
    const { container, submit } = await openHistory({ ...conflict, target_is_current: targetCurrent,
      reviews: [{ ...missed, source_current: targetCurrent }],
      acceptance: { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' } });
    expect(screen.getByText(zh ? '原接受收据已保留' : 'Original acceptance receipt retained').className).toContain('badge-warn');
    expect(screen.getByRole('link', { name: zh ? /查看原审核轮/ : /View original review/ }).getAttribute('href')).toBe('/reviews/red-123');
    expect(screen.getByRole('link', { name: zh ? /接受依据/ : /Accepted on/ }).getAttribute('href')).toBe('/reviews/r1');
    expect(container.textContent).toMatch(zh ? /不能作为后续阶段的通过依据/ : /cannot satisfy a later stage/);
    if (!zh) expect(container.textContent).not.toMatch(/[一-鿿]/);
    expect(container.querySelectorAll('.round .badge-ok')).toHaveLength(0);
    expect(screen.queryByRole('button', { name: zh ? /审核|复审|补跑|接受|重测|重新测试|交叉确认/ : /Review|Retry|Accept|Retest|Test again|Confirm/i })).toBeNull();
    expect(submit).not.toHaveBeenCalled();
  });

it.each(['current', 'archive', 'moved'] as const)('only rebuilds a separate integration on a new target in a writable workspace (%s)', async (state) => {
  const { submit } = await openHistory({ ...conflict, target_is_current: state === 'current',
    reviews: [{ ...missed, source_current: state === 'current' }],
    acceptance: { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' } }, state === 'archive');
  expect(screen.getByRole('link', { name: /接受依据/ }).getAttribute('href')).toBe('/reviews/r1');
  expect(submit).not.toHaveBeenCalled();
  if (state !== 'moved') {
    expect(screen.queryByRole('button', { name: '在新的目标上重建' })).toBeNull();
    return;
  }
  const rebuild = screen.getByRole<HTMLButtonElement>('button', { name: '在新的目标上重建' });
  await waitFor(() => expect(rebuild.disabled).toBe(false));
  const original = window.location.href;
  try {
    fireEvent.click(rebuild);
    await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({ action: 'integration.rebase', args: { integration_id: 'i' } }));
    await waitFor(() => expect(window.location.pathname).toBe('/integrations/rebased'), { timeout: 4000 });
  } finally { window.history.replaceState(null, '', original); }
});

it.each(['archive', 'moved', 'superseded', 'other test', 'other candidate', 'unverified', 'confirmation'] as const)(
  'keeps the original review readable but does not restore stale or blocked evidence (%s)', async (reason) => {
    const record = { ...conflict };
    switch (reason) {
      case 'moved': record.target_is_current = false; break;
      case 'superseded': record.superseded_by = 'revision'; break;
      case 'other test': record.test = { ...current.test!, attempt: 2 }; break;
      case 'other candidate': record.test = { ...current.test!, candidate: 'other' }; break;
      case 'unverified': record.test_evidence_verification = 'unverified'; break;
      case 'confirmation': record.reviews = [{ ...old, round_id: 'red-123', confirmation_round_id: 'confirm',
        assessment: { ...review.assessment!, reasons: ['confirmation_targets_unanswered'] } }, missed]; break;
    }
    const { submit } = await openHistory(record, reason === 'archive');
    expect(screen.getByRole('link', { name: /查看原审核轮/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /开始审核|恢复原检查并复审/ })).toBeNull();
    expect(submit).not.toHaveBeenCalled();
  });

it('does not revive resolved checks from earlier reviews or override ordinary review settings', async () => {
  await openHistory({ ...current, test: { ...current.test!, attempt: 2 }, reviews: [missed, { ...complete, round_id: 'later' }] });
  expect(screen.queryByRole('link', { name: /查看原审核轮/ })).toBeNull();
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: /自动返工/ }).checked).toBe(true);
  expect(screen.getByRole('button', { name: '开始审核' })).toBeTruthy();
});

it('does not re-read rework eligibility for a verified, complete review without findings', async () => {
  const view = await show({ ...current, reviews: [complete] });
  await waitFor(() => expect(accept().disabled).toBe(false));
  expect(screen.queryByText('返工资格')).toBeNull();
  expect(view.calls.filter((c) => c.includes('rework-eligibility'))).toHaveLength(0);
});

it.each(['unverified', 'blocked', 'group', 'reason', 'moved', 'other candidate', 'missing seat', 'older review', 'rebased'] as const)(
  'keeps the independent rework read when the review cannot rule it out (%s)', async (reason) => {
    const round = { ...complete };
    const record: IntegrationRecord = { ...current, reviews: [round] };
    switch (reason) {
      case 'unverified': round.verification = 'unverified'; break;
      case 'blocked': record.blocking_findings = [{ round_id: round.round_id }]; break;
      case 'group': round.assessment = { ...complete.assessment!, groups: [{ blocking: false, members: [] }] }; break;
      case 'reason': round.assessment = { ...complete.assessment!, reasons: ['confirmation_targets_unanswered'] }; break;
      case 'moved': record.target_is_current = false; break;
      case 'other candidate': record.test = { ...current.test!, candidate: 'other' }; break;
      case 'missing seat': round.seats = [{ ...complete.seats[0]!, current_attempt: 2 }]; break;
      case 'older review': record.reviews.unshift({ ...old, round_id: 'old' }); break;
      case 'rebased': record.rebased_from = 'prior'; break;
    }
    const view = await show(record);
    await waitFor(() => expect(view.calls.filter((c) => c.includes('rework-eligibility'))).toHaveLength(1));
  });

it.each(['candidate', 'test', 'review', 'other candidate'] as const)(
  'withholds acceptance when eligibility outlives a verified binding (%s)', async (reason) => {
    const record: IntegrationRecord = { ...current, reviews: [complete] };
    switch (reason) {
      case 'candidate': record.verification = 'unverified'; break;
      case 'test': record.test_evidence_verification = 'unverified'; break;
      case 'review': record.reviews = [{ ...complete, verification: 'unverified' }]; break;
      case 'other candidate': record.test = { ...current.test!, candidate: 'other' }; break;
    }
    const view = await show(record);
    const retest = screen.getByRole<HTMLButtonElement>('button', { name: '重新测试' });
    await waitFor(() => expect(retest.disabled).toBe(false));
    expect(screen.getByText(/当前测试与审核的绑定未核验/)).toBeTruthy();
    expect(view.calls.filter((c) => c.includes('rework-eligibility'))).toHaveLength(1);
    expect(accept().disabled).toBe(true);
  });

it.each(['zh', 'en'] as const)('retains the execution and verdict without green current badges after a manifest disappears (%s)', async (lang) => {
  setLangForTest(lang);
  const { container } = await show({ ...current, reviews: [old], test_evidence_verification: 'unverified',
    test_source_errors: ['private/file/execution.json'], current_eligible: false });
  const zh = lang === 'zh';
  expect(container.querySelectorAll('.section:nth-of-type(2) .badge-ok, .round .badge-ok')).toHaveLength(0);
  expect(screen.getByText(zh ? /曾运行成功，当前证据未核验/ : /Ran successfully, current evidence unverified/)).toBeTruthy();
  expect(screen.getByText(zh ? /历史意见.*审核通过/ : /Historical verdict.*Review passed/)).toBeTruthy();
  expect(container.textContent).not.toContain('private/file/');
  expect((screen.getByRole('button', { name: zh ? '接受' : 'Accept' }) as HTMLButtonElement).disabled).toBe(true);
  if (!zh) expect(container.textContent).not.toMatch(/[一-鿿]/);
});

it('shows the criteria when a verified test and review allow acceptance without per-criterion measurements', async () => {
  const view = await show(current);
  await waitFor(() => expect(accept().disabled).toBe(false));
  expect(screen.getByText('测试 1：通过').className).toContain('badge-ok');
  expect(screen.getByText('审核通过').className).toContain('badge-ok');
  expect(screen.getByText(criterion.text)).toBeTruthy();
  expect(screen.getByText(/本轮没有逐项验收证据/)).toBeTruthy();
  expect(screen.queryByText(/integration register-acceptance/)).toBeNull();
  expect(screen.getByText(/本轮没有附加行为测量/)).toBeTruthy();
  expect(view.calls.filter((c) => c.includes('rework-eligibility'))).toHaveLength(1);
});

it.each([
  ['passed', 'passed', true, '实测通过', '覆盖已核验', '行为测量通过'],
  ['failed', 'failed', false, '实测失败', '覆盖未核验', '行为测量失败'],
  ['unverified', 'passed', true, '实测通过', '覆盖未核验', '行为测量未核验'],
  ['unverified', 'unverified', null, '实测未核验', '覆盖未核验', '行为测量未核验'],
] as const)('keeps measured %s, independent coverage, behavior and eligibility distinct', async (status, measured, passed, measurement, coverage, behavior) => {
  const ok = status === 'passed';
  const evidence = gate(status, measured);
  const view = await show({ ...current, current_eligible: ok, acceptance_evidence: evidence,
    reviews: [{ ...review, current_eligible: ok, acceptance_evidence: evidence, behavior_evidence: packet(passed) }] });
  await waitFor(() => expect(accept().disabled).toBe(!ok));
  expect(screen.getByText('测试 1：通过').className).toContain('badge-ok');
  const row = screen.getByText(criterion.text).closest('li')!;
  expect(within(row).getByText(measurement)).toBeTruthy();
  expect(within(row).getByText(coverage)).toBeTruthy();
  expect(screen.getByText(behavior)).toBeTruthy();
  if (!ok) {
    expect(view.container.querySelectorAll('.round .badge-ok')).toHaveLength(0);
    expect(screen.getByText('接受条件尚未满足')).toBeTruthy();
  }
});

it.each([
  ['zh', 'ordinary'], ['en', 'ordinary'], ['zh', 'mixed'], ['en', 'stale'],
  ['zh', 'behavior'], ['en', 'legacy'], ['zh', 'complete'], ['en', 'complete'],
] as const)('identifies the candidate and missing coverage before a manual acceptance (%s, %s)', async (lang, state) => {
  setLangForTest(lang);
  const evidence = gate('passed');
  const bound = state === 'complete' || state === 'mixed' || state === 'stale';
  if (state === 'stale') evidence.plan.candidate = 'b'.repeat(40);
  const record = {
    ...current, test: { ...current.test!, attempt: 4 },
    acceptance_criteria: state === 'legacy' ? undefined
      : state === 'mixed' ? [criterion, { ...criterion, ordinal: 2, text: 'Check the empty list' }] : [criterion],
    // The latest top-level row alone is never evidence for the selected round.
    acceptance_evidence: evidence,
    reviews: [{ ...review, test_attempt: 4, acceptance_evidence: bound ? evidence : undefined,
      behavior_evidence: state === 'behavior' || bound ? packet(true) : undefined }],
  };
  const view = await show(record);
  const button = screen.getByRole<HTMLButtonElement>('button', { name: lang === 'zh' ? '接受' : 'Accept' });
  await waitFor(() => expect(button.disabled).toBe(false));
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  try {
    fireEvent.click(button);
    expect(confirm).toHaveBeenCalledOnce();
    const message = String(confirm.mock.calls[0]?.[0]);
    expect(message).toContain(candidate.commit.slice(0, 10));
    expect(message).toContain(lang === 'zh' ? '测试 4' : 'test 4');
    const warning = lang === 'zh' ? '逐项覆盖尚未完全核验' : 'Some requirements may lack verified evidence';
    expect(message.includes(warning)).toBe(state !== 'complete');
    const scope = lang === 'zh'
      ? '逐项核验仅针对列出的任务卡条件。请对照原目标、已确认的范围和适用的阶段要求检查遗漏。'
      : 'This checklist covers only the listed task card criteria. Check the original goal, confirmed scope and any stage requirements for gaps.';
    const checklist = screen.getByRole('group', { name: lang === 'zh' ? '验收条件与证据' : 'Acceptance criteria and evidence' });
    expect.soft(checklist.textContent?.includes(scope)).toBe(state === 'complete');
    expect(message.includes(scope)).toBe(state === 'complete');
    expect(view.calls.filter((c) => c.startsWith('POST'))).toEqual([]);
    expect(button.disabled).toBe(false);
  } finally { confirm.mockRestore(); }
});

it('keeps unmet prerequisite probes visible despite a successful criterion', async () => {
  const evidence = { ...gate('passed'), passed: false, required_probes: [{ probe_sha256: 'f'.repeat(64), status: 'failed' }] };
  await show({ ...current, current_eligible: false,
    reviews: [{ ...review, current_eligible: false, acceptance_evidence: evidence, behavior_evidence: packet(true) }] });
  expect(screen.getByText('实测通过')).toBeTruthy();
  expect(screen.getByText(/必需探针.*失败/)).toBeTruthy();
  expect(accept().disabled).toBe(true);
});

it.each(['zh', 'en'] as const)('distinguishes a retained receipt from a later confirmation dispute (%s)', async (lang) => {
  setLangForTest(lang);
  const record = { ...current, current_eligible: false, target_is_current: false,
    acceptance: { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' },
    unresolved_confirmation_round_id: 'later-dispute', reviews: [old] };
  const { container, calls } = await show(record);
  expect(screen.getByText(lang === 'zh' ? '原接受收据已保留' : 'Original acceptance receipt retained')).toBeTruthy();
  expect(container.querySelector('a[href="/reviews/later-dispute"]')).not.toBeNull();
  expect(container.textContent).toMatch(lang === 'zh' ? /此集成暂不能满足/ : /cannot currently satisfy/i);
  expect(screen.queryByRole('button', { name: /^(接受|Accept|重新测试|Test again)$/ })).toBeNull();
  expect(calls.some((call) => call.startsWith('POST'))).toBe(false);
});

it.each(['zh', 'en'] as const)('separates a positive packet from current eligibility after acceptance (%s)', async (lang) => {
  setLangForTest(lang);
  const view = await show({ ...current, current_eligible: false,
    acceptance: { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' },
    reviews: [{ ...review, current_eligible: false, behavior_evidence: packet(true) }] });
  const zh = lang === 'zh';
  expect(screen.getByText(zh ? '已接受' : 'Accepted')).toBeTruthy();
  expect(screen.getByText(zh ? '行为测量未核验' : 'Behavior check unverified')).toBeTruthy();
  expect(screen.getByText(zh ? /原始记录为通过/ : /Original receipt reported a pass/)).toBeTruthy();
  expect(screen.queryByText(zh ? '行为测量失败' : 'Behavior check failed')).toBeNull();
  if (!zh) expect(view.container.textContent).not.toMatch(/[一-鿿]/);
});

it.each(['superseded', 'retested', 'target moved', 'missing round evidence', 'wrong card', 'wrong candidate'] as const)(
  'does not give credit to measurements with an invalid binding (%s)', async (reason) => {
    const evidence = gate('passed');
    const bound = { ...review, current_eligible: false, acceptance_evidence: evidence, behavior_evidence: packet(true) };
    const record = { ...current, current_eligible: false, acceptance_evidence: evidence, reviews: [bound] };
    switch (reason) {
      case 'superseded': record.superseded_by = 'new'; break;
      case 'retested': record.test = { ...current.test!, attempt: 2 }; break;
      case 'target moved': record.target_is_current = false; break;
      case 'missing round evidence': bound.verification = 'unverified'; break;
      case 'wrong card': evidence.rows[0]!.task_hash = 'another-card'; break;
      case 'wrong candidate': evidence.plan.candidate = 'other'; break;
    }
    await show(record);
    expect(screen.getByText(criterion.text)).toBeTruthy();
    expect(screen.queryByText('实测通过')).toBeNull();
    expect(screen.queryByText('覆盖已核验')).toBeNull();
    expect(screen.queryByText('行为测量通过')).toBeNull();
    expect(accept().disabled).toBe(true);
  });

it('keeps the acceptance receipt after the target moves and reads a legacy card without promising coverage', async () => {
  await show({ ...current, current_eligible: false, target_is_current: false, acceptance_criteria: undefined,
    members: [{ ...current.members[0]!, task_input: { card: { id: 'CARD', acceptance_criteria: ['Legacy requirement'] } } }],
    reviews: [{ ...review, source_current: false, current_eligible: false }],
    acceptance: { acceptance_id: 'acc', accepted_at: '2026-01-01', review_round_id: 'r1' } });
  expect(screen.getByText('已接受')).toBeTruthy();
  expect(screen.getByText('Legacy requirement')).toBeTruthy();
  expect(screen.queryByText('接受条件尚未满足')).toBeNull();
  expect(screen.queryByText('实测通过')).toBeNull();
  expect(screen.queryByRole('button', { name: '接受' })).toBeNull();
});

it('does not turn an older service without source binding fields into a historical or verified round', async () => {
  const view = await show({ ...current, current_eligible: false,
    reviews: [{ ...review, source_current: undefined, verification: undefined, current_eligible: undefined }] });
  expect(view.container.querySelectorAll('.round .badge-ok')).toHaveLength(0);
  expect(screen.getByText('证据未核验 · 审核通过')).toBeTruthy();
  expect(screen.queryByText('历史意见 · 审核通过')).toBeNull();
});

it('keeps the linked review page scoped to its frozen snapshot without attesting to current eligibility', async () => {
  const frozen = { ...review, source_current: undefined, verification: undefined, current_eligible: undefined, independent_review: false };
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': { read_only: false, presets: { roles: [] } },
    '/resources/review/r1': { kind: 'review', id: 'r1', data: frozen, artifacts: [] },
  }));
  await jobs.init();
  const view = render(<ReviewPage id="r1" />);
  await screen.findByRole('heading', { name: '席位' });
  expect(view.container.querySelectorAll('.badge-ok')).toHaveLength(0);
  expect(view.container.textContent).toContain('审核通过');
  expect(view.container.textContent).toContain('冻结的审核意见');
});

it.each(['zh', 'en'] as const)('shows an explicit frozen scope alongside the original opinion and verification (%s)', async (lang) => {
  setLangForTest(lang);
  const frozen = { ...review, source_current: null, verification: 'unverified', current_eligible: false,
    assessment_scope: 'historical_frozen_input', independent_review: false,
    assessment: { status: 'needs_rework', groups: [], reasons: ['blocking_findings_present'] } };
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': { read_only: false, presets: { roles: [] } },
    '/resources/review/r1': { kind: 'review', id: 'r1', data: frozen, artifacts: [] },
  }));
  await jobs.init();
  const view = render(<ReviewPage id="r1" />);
  await screen.findByText('blocking_findings_present');
  const label = lang === 'zh' ? '需要返工' : 'Needs rework';
  const scope = lang === 'zh' ? '冻结的审核意见' : 'Verdict on the frozen snapshot';
  const opinions = screen.getAllByText(label, { exact: true });
  expect(opinions).toHaveLength(2);
  for (const opinion of opinions) expect(opinion.closest('.badge-muted')?.textContent).toBe(scope + ' · ' + label);
  expect(screen.getByText(lang === 'zh' ? '未核验' : 'Unverified')).toBeTruthy();
  expect(view.container.querySelectorAll('.badge-ok')).toHaveLength(0);
});

afterEach(() => window.history.replaceState(null, '', '/'));

it.each([
  ['project.confirm', { rework: { child_id: 'child' } }, false],
  ['integration.rework', { rework: { child_id: 'other' } }, false],
  ['integration.review', { revision: { integration_id: 'child' }, rework: { child_id: 'other' } }, false],
  ['integration.review', { rework: { child_id: 'child', source_id: 'different-parent' } }, false],
  ['integration.rework', { integration_id: 'other', revision: { integration_id: 'child' } }, false],
  ['integration.retry_review', {}, false],
  ['integration.rework', { rework: { child_id: 'child' } }, true],
  ['integration.review', { revision: { integration_id: 'child' } }, true],
  ['integration.confirm', { rework: { child_id: 'child' } }, true],
  ['integration.retry_review', { revision: { integration_id: 'child' } }, true],
] as const)('only attributes a rework to a linked child (%s, %j)', async (action, result, linked) => {
  window.history.replaceState(null, '', '/integrations/child?rework_job=j');
  setTransport(fakeTransport({ '/jobs': { items: [] }, '/jobs/j': {
    job_id: 'j', action, state: 'finished', exit_code: 1, args: { integration_id: 'parent' }, result, error: null,
  } }));
  await jobs.init();
  render(<ReworkOutcome jobId="j" />);
  const link = await screen.findByRole('link', { name: '查看那个作业' });
  expect(link.getAttribute('href')).toBe('/jobs/j');
  expect(!!screen.queryByText(/这个集成是作业/)).toBe(linked);
  if (!linked) expect(screen.getByText(/无法确认这个作业与当前集成的关系/)).toBeTruthy();
});

// Opening B must keep A's parent diff even when B's own reservation is newer.
// Extended response fields stay on the fixture so this also compiles before the API update.
it.each([
  ['zh', 'published'], ['en', 'published'], ['zh', 'pending'], ['en', 'pending'],
  ['zh', 'old response'], ['en', 'old response'], ['zh', 'rebased'], ['en', 'rebased'],
  ['zh', 'stale parent hint'], ['en', 'stale parent hint'],
] as const)('shows incoming and outgoing integration links separately (%s, %s)', async (lang, state) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  // A stale repair hint is synthetic. The explicit rebase remains authoritative.
  const rebased = state === 'rebased' || state === 'stale parent hint';
  const legacy = state === 'old response';
  const next = state === 'published' ? 'next-child' : null;
  const record = {
    ...current, current_eligible: false,
    rebased_from: rebased ? 'rebase-parent' : null,
    ...(!legacy && { rework_parent_id: state === 'rebased' ? null : 'first-parent' }),
    rework: {
      rework_id: 'rw-02', source_id: legacy ? 'first-parent' : rebased ? 'shared-source' : 'i',
      child_id: legacy ? 'i' : rebased ? 'rebase-parent' : next,
      result: state === 'pending' ? null : { status: 'succeeded' },
    },
    superseded_by: next,
  };
  const { calls } = await show(record);
  const source = rebased ? (zh ? /重建自/ : /Rebuilt from/) : (zh ? /返工自/ : /Reworked from/);
  expect(screen.getByRole('link', { name: source }).getAttribute('href'))
    .toBe(rebased ? '/integrations/rebase-parent' : '/integrations/first-parent');
  expect(screen.getByRole('link', { name: zh ? '返工增量' : 'Rework increment' }).getAttribute('href'))
    .toBe('/diffs/integration/i?against=parent');
  const outgoing = screen.queryByRole('link', { name: zh ? '打开返工后的集成' : 'Open the reworked integration' });
  if (next) expect(outgoing?.getAttribute('href')).toBe('/integrations/' + next);
  else expect(outgoing).toBeNull();
  expect(calls.some(c => c.startsWith('POST'))).toBe(false);
});

it.each(['zh', 'en'] as const)('asks for a fresh observation instead of restoring a different submission (%s)', async (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const inherited = { ...missed, unresolved_behavior_integration_id: 'prior-id', behavior_evidence: undefined };
  const { container, submit } = await openHistory({ ...conflict, reviews: [inherited] });
  expect(await screen.findByText(zh ? /在新提交上重测/ : /Rerun the check on the new commit/)).toBeTruthy();
  expect(container.textContent).toContain('--behavior-evidence');
  expect(screen.getByRole('link', { name: zh ? /查看原审核轮/ : /View original review/ }).getAttribute('href')).toBe('/reviews/red-123');
  expect(screen.queryByRole('button', { name: /恢复原检查|Restore checks|开始审核|Start review/ })).toBeNull();
  expect(screen.getByRole<HTMLButtonElement>('button', { name: zh ? '接受' : 'Accept' }).disabled).toBe(true);
  expect(submit).not.toHaveBeenCalled();
});
