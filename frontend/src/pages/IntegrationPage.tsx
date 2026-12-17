// 集成: the merged candidate of a delegate stage (or a direct stage taken to a branch), its
// test, review, one rework per lineage, rebase when the target moved, acceptance, and the
// delivery summary of the accepted candidate.

import type { ArtifactRef, IntegrationRecord, ReviewRound } from '../api/types';
import { commitOf } from '../api/types';
import { useArchiveMode, useWorkspace } from '../api/workspace';
import { shortId, timeText, VERIFICATION_LABEL } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { Badge } from '../components/Badge';
import { ReadFrame } from '../components/ReadNote';
import { integrationReviewContext, integrationTestResult, testLabel } from '../stage/evidence';
import { integrationPredecessor } from '../stage/integrationLineage';
import { acceptanceDetails } from './AcceptanceEvidence';
import { currentIntegrationReview, openIntegrationRevision, ReviewRetry, RoundSummary, useSeats } from './bits';
import { ArtifactLinks, Facts, Page, Raw, Section, useResource } from './common';
import { DeliverySummary, ReworkBlock, ReworkOutcome } from './IntegrationExtras';
import { tx, pair } from '../i18n';

// Retesting takes the old round out of play. Resolve an existing confirmation before
// retesting, because the bridge requires both its original test and a resolved assessment.
const UNRESOLVED_CONFIRMATION = new Set(['confirmation_round_incomplete', 'confirmation_targets_unanswered', 'blocking_confirmation_unresolved']);

function Body({ it, artifacts }: { it: IntegrationRecord; artifacts: ArtifactRef[] }) {
  const ws = useWorkspace();
  const archive = useArchiveMode();
  const test = it.test;
  const tested = test?.status === 'succeeded';
  const acceptance = it.acceptance;
  const conflicted = it.status === 'conflicted';
  const actionable = !archive && !conflicted && !acceptance && !it.superseded_by && it.target_is_current;
  const reviews = it.reviews ?? [];
  const latestReview = reviews.findLast((r) => r.metadata.kind === 'review');
  const unresolved = latestReview?.unresolved_behavior_round_id;
  const inherited = unresolved && latestReview?.unresolved_behavior_integration_id;
  // Restoring a check uses reviewer seats alone. Do not offer or request auto-rework.
  const seats = useSeats(ws.data, { independent: !!unresolved });
  const parent = integrationPredecessor(it);
  const sourceReview = currentIntegrationReview(it);
  const testResult = test && integrationTestResult(test, commitOf(it.candidate),
    it.verification === 'verified' && it.test_evidence_verification === 'verified',
    !!it.superseded_by || !it.target_is_current);
  const verifiedRound = !unresolved && testResult === 'passed' && sourceReview?.verification === 'verified' ? sourceReview : undefined;
  const details = acceptanceDetails(it, verifiedRound);
  const context = (r: ReviewRound) => integrationReviewContext(r, r === verifiedRound ? testResult : null,
    r !== reviews.at(-1) || !!it.superseded_by || it.target_is_current === false || (r.test_attempt != null && r.test_attempt !== test?.attempt),
    !!acceptance || (it.current_eligible && r.current_eligible === true));
  const current = actionable ? sourceReview : undefined;
  const confirmationId = sourceReview?.confirmation_round_id;
  const historicalConfirmation = !archive && !acceptance && !it.superseded_by && latestReview?.source_current === false
    && latestReview.assessment?.reasons.includes('confirmation_round_incomplete') && latestReview.confirmation_round_id;
  const confirmationRead = useResource<ReviewRound>('review', confirmationId);
  const readRound = confirmationRead.data?.data;
  const confirmation = readRound?.round_id === confirmationId ? readRound ?? null : null;
  const retryRound = current && confirmationId ? confirmation : current;
  const pending = it.unresolved_confirmation_round_id;
  // Retesting this integration cannot retire a seat on another integration.
  const confirmationBlocked = reviews.some((round) =>
    round.confirmation_round_id && round.assessment?.reasons.some((reason) => UNRESOLVED_CONFIRMATION.has(reason)));
  const canReview = actionable && !inherited && !pending && test && tested && it.test_evidence_verification === 'verified' && !confirmationBlocked
    && (unresolved ? !!current && testResult === 'passed' : !current);
  const plan = it.acceptance_evidence?.plan;
  const registered = !!plan?.rows?.length && plan.integration_id === it.integration_id && plan.candidate === it.candidate?.commit;
  const repeatAmendment = canReview && !!unresolved && current?.repeat_amendment === true;
  const reviewLabel = repeatAmendment ? tx('独立复审更正快照') : unresolved ? tx('恢复原检查并复审') : tx('开始审核');
  const acceptRound = actionable && it.current_eligible && verifiedRound?.current_eligible ? verifiedRound : null;
  // Only this complete, finding-free review rules out both rework and an
  // ownership explanation. A resolved group can still contain P0/P1 findings.
  const noRework = !!acceptRound && reviews.length === 1 &&
    !parent && !it.rework && !confirmationId && it.blocking_findings?.length === 0 &&
    acceptRound.assessment?.status === 'ready' && acceptRound.assessment.groups?.length === 0 &&
    acceptRound.assessment.reasons?.length === 0 && acceptRound.seats.length > 0 &&
    acceptRound.seats.every((s) => s.current_attempt != null &&
      s.attempts.some((a) => a.number === s.current_attempt && a.status === 'succeeded'));
  return (
    <>
      <Section title={tx('候选')}>
        <Facts rows={[
          [tx('状态'), conflicted ? <Badge tone="fail">{tx('合并冲突')}</Badge> : <Badge tone="ok">{tx('已合成')}</Badge>],
          [tx('核验'), <Badge tone={it.verification === 'verified' ? 'ok' : 'warn'}>{VERIFICATION_LABEL[it.verification] ?? it.verification}</Badge>],
          [tx('目标'), <code>{it.target_ref}</code>],
          [tx('目标分支'), it.target_is_current ? tx('没有移动') : <Badge tone="warn">{tx('目标分支移动过，需要重建')}</Badge>],
          [tx('候选'), it.candidate ? <code>{shortId(it.candidate.commit, 10)}</code> : tx('没有')],
          [tx('改动'), it.candidate ? <span className="row"><Link href={to('diffs', 'integration', it.integration_id)}>{tx('累计 diff')}</Link>{parent ? <Link href={`${to('diffs', 'integration', it.integration_id)}?against=parent`}>{tx('返工增量')}</Link> : null}</span> : '—'],
          [tx('成员'), it.members.map((m) => <Link key={m.task_run_id} href={to('tasks', m.task_run_id)}>{m.task_input?.card?.id ?? shortId(m.task_run_id)} </Link>)],
          [tx('来源'), parent ? <Link href={to('integrations', parent)}>{it.rebased_from ? tx('重建自') : tx('返工自')} <code>{shortId(parent)}</code></Link> : '—'],
          [tx('之后'), it.superseded_by ? <Link href={to('integrations', it.superseded_by)}>{tx('已被 {0} 取代', shortId(it.superseded_by))}</Link> : '—'],
        ]} />
        {conflicted ? <Raw value={it.conflict} label={tx('冲突详情')} /> : null}
        {!it.target_is_current ? (
          <ActionButton action="integration.rebase" label={tx('在新的目标上重建')} args={() => ({ integration_id: it.integration_id })}
            onDone={(job) => { const id = job.resources?.find((r) => r.kind === 'integration' && r.id !== it.integration_id)?.id; if (id) navigate(to('integrations', id)); }} />
        ) : null}
      </Section>

      <Section title={tx('测试')} note={tx('跑全部登记的命令。')}>
        {test && testResult ? <p className="row">
          <Badge tone={testResult === 'passed' ? 'ok' : testResult === 'running' ? 'live' : testResult === 'historical' ? 'muted' : 'warn'}>
            {pair(`${tx('测试')} ${test.attempt}`, testLabel(testResult))}
          </Badge>
          <span className="stamp">{tx('候选')} {shortId(commitOf(test.candidate), 7)}</span>
        </p> : <p className="muted">{tx('还没有测试。')}</p>}
        {it.test_source_errors?.length ? <p className="stale-note problem">{tx('无法核对测试记录或关联证据，请检查执行清单和日志。')}</p> : null}
        <ArtifactLinks artifacts={artifacts} locking
          label={(a) => ({ log: 'test', attempt: a.coordinates?.test_attempt, command: a.coordinates?.sequence, stream: a.stream ?? a.key })} />
        {actionable ? <ActionButton action="integration.test" label={test ? tx('重新测试') : tx('运行测试')} disabled={confirmationBlocked}
          reason={tx('请先解决交叉确认。')} args={() => ({ integration_id: it.integration_id })} /> : null}
      </Section>

      <Section title={tx('审核')} note={tx('集成审核的席位键是 seat-1、seat-2。')}>
        {actionable && pending && pending !== confirmationId && pending !== historicalConfirmation ? (
          <p className="stale-note problem">
            <Link href={to('reviews', pending)}>{tx('查看尚未解决的交叉确认')} <code>{shortId(pending)}</code></Link>
          </p>
        ) : null}
        {historicalConfirmation ? <p className="stale-note problem">
          <Link href={to('reviews', historicalConfirmation)}>{tx('查看未完成的交叉确认')} <code>{shortId(historicalConfirmation)}</code></Link>{' '}
          {tx('若已重测、变更计划或移动目标分支，请核对原确认轮的席位和尝试号，再用 CLI 补席。')} <code>integration retry-review --historical-confirmation --review CHILD --seat KEY --expected-attempt N</code>{' '}
          {tx('补席可能产生费用。处理异议后，当前证据仍须重新审核。')}
        </p> : null}
        {unresolved ? <p className="stale-note problem">
          {inherited ? <>{tx('重建后的文件内容未变，原审核仍有未解决的行为检查。登记计划时请保留未完成的场景。请在新提交上重测，用 CLI 的 integration review --behavior-evidence 提交结果。')}{latestReview?.behavior_evidence && <> {tx('如果本轮已有其他证据，请为新结果附上更正理由和依据，用 --supersede-behavior-evidence 引用本轮审核和相应的快照。')}</>}</>
            : repeatAmendment ? tx('无法核验执行回执。可能是更正审核中断，也可能是执行回执与记录不符。审核通过前不能接受此集成，也不能用它满足后续阶段的前置条件。')
            : tx('早期审核仍有未解决的行为检查。这个集成不能作为后续阶段的通过依据。')}{' '}
          <Link href={to('reviews', unresolved)}>{tx('查看原审核轮')} <code>{shortId(unresolved)}</code></Link>
        </p> : null}
        {reviews.length ? reviews.map((r) => (
          <div key={r.round_id}>
            <p className="stamp">{tx('测试')} {r.test_attempt}{r.source_current === false ? tx(' · 历史审核') : ''}</p>
            <RoundSummary round={r} context={context(r)} />
          </div>
        )) : <p className="muted">{tx('还没有审核。')}</p>}
        {confirmationId ? (
          <ReadFrame read={{ ...confirmationRead, data: confirmation }} what={tx('交叉确认')}>
            {(round) => <RoundSummary round={round} context={sourceReview && context(sourceReview)} />}
          </ReadFrame>
        ) : null}
        {canReview ? (
          <div className="form-actions column">
            {unresolved ? <p className="section-note wide task-data">
              {repeatAmendment ? tx('新审核沿用同一次测试，独立复审已保存的更正快照。不提交新测量，也不自动返工。')
                : tx('复审会恢复原检查，不提交新测量，也不自动返工。若需更正，请在 CLI 中用 --supersede-behavior-evidence 指定本次复审的轮次，在新测量中注明对应快照、理由和依据。')}
            </p> : <p className="section-note wide task-data">
              {registered ? tx('这份候选已登记验收条件。下方的审核可能产生费用，不会提交本次测试的实测结果。请用 CLI 的 integration review --behavior-evidence 提交这些结果。')
                : tx('普通审核可能遗漏需求。如需逐项核验，请在 CLI 用 integration register-acceptance --plan 登记检查，再用 integration review --behavior-evidence 提交实测结果。')}
            </p>}
            {seats.form}
            <ActionButton action="integration.review" primary label={reviewLabel} disabled={!seats.valid} reason={tx('请检查 Codex 环境。')}
              args={() => ({ integration_id: it.integration_id, test_attempt: test.attempt, seats: seats.seats, ...(unresolved || !seats.autoRework ? { auto_rework: false } : {}) })} onDone={openIntegrationRevision} />
          </div>
        ) : null}
        <div className="form-actions">
          <ReviewRetry round={retryRound} integrationId={it.integration_id} onDone={openIntegrationRevision} />
          {current && current.seats.length === 2 && !confirmationId && current.status === 'ready_for_assessment' && current.assessment?.status !== 'ready' ? (
            <ActionButton action="integration.confirm" label={tx('请两席交叉确认')} args={() => ({ integration_id: it.integration_id, round_id: current.round_id })} onDone={openIntegrationRevision} />
          ) : null}
          {it.rework?.source_id === it.integration_id && it.rework.child_id && it.rework.child_id !== it.integration_id ? <Link className="btn" href={to('integrations', it.rework.child_id)}>{tx('打开返工后的集成')}</Link> : null}
        </div>
        {/* Who owns the blocking findings and whether the rework can run, read before it is offered. */}
        <ReworkBlock it={it} enabled={!archive && !acceptance && reviews.length > 0 && !noRework} />
      </Section>

      <Section title={tx('接受')} note={<>
        {tx('接受会记录交付，不会更新目标分支。请另行在 Git 中合并。')}{' '}
        {tx('当前集成通过测试和审核后可供后续阶段使用。目标分支移动后，只有与候选、测试和审核一致的原接受收据才可能继续证明已固定的依赖。')}
      </>}>
        {details.checklist}
        {acceptance && pending ? (
          <p className="stale-note problem">
            {tx('此集成暂不能满足后续阶段的前置条件。')}{' '}
            <Link href={to('reviews', pending)}>{tx('查看尚未解决的交叉确认')} <code>{shortId(pending)}</code></Link>
          </p>
        ) : null}
        {acceptance ? (
          <p className="row">
            {unresolved || pending ? <Badge tone="warn">{tx('原接受收据已保留')}</Badge> : <Badge tone="ok">{tx('已接受')}</Badge>}
            <span className="stamp">{timeText(acceptance.accepted_at)}</span>
            {acceptance.review_round_id ? <Link href={to('reviews', acceptance.review_round_id)}>{tx('接受依据')} <code>{shortId(acceptance.review_round_id)}</code></Link> : null}
          </p>
        ) : (
          <>
            <ActionButton action="integration.accept" primary label={tx('接受')} disabled={!acceptRound} reason={tx('接受条件尚未满足')}
              confirm={details.confirmation} args={() => acceptRound && ({ integration_id: it.integration_id, round_id: acceptRound.round_id })} />
            {archive ? null : <p className="muted">{tx('交付摘要：待验收。接受后可以在这里预览和复制。')}</p>}
          </>
        )}
        {acceptance ? <DeliverySummary id={it.integration_id} /> : null}
      </Section>
    </>
  );
}

/** `reworkJob` comes from the link a rework follows to the integration it produced (?rework_job=). */
export function IntegrationPage({ id, reworkJob = null }: { id: string; reworkJob?: string | null }) {
  const read = useResource<IntegrationRecord>('integration', id);
  const resource = read.data?.id === id ? read.data : null;
  const data = resource?.data ? { integration: resource.data, artifacts: resource.artifacts } : null;
  return (
    <Page kicker={tx('集成 · {0}', shortId(id))} title={tx('集成')}>
      {reworkJob ? <ReworkOutcome jobId={reworkJob} /> : null}
      <ReadFrame read={{ ...read, data }} what={tx('集成')}>
        {({ integration, artifacts }) => <Body key={id} it={integration} artifacts={artifacts} />}
      </ReadFrame>
    </Page>
  );
}
