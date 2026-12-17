// Pieces shared by the task, stage and integration pages: review seat selection, review
// round summaries, test command selection.

import { useState } from 'react';
import type { IntegrationRecord, Job, ReviewRound, TaskView, Workspace } from '../api/types';
import { shortId, VERIFICATION_LABEL } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { Badge, jobEnding, type BadgeTone } from '../components/Badge';
import { EnvironmentHint, RoleModel, requestFrom } from '../components/RoleModel';
import { verdictLabel, type ReviewContext } from '../stage/evidence';
import { Evidence } from './common';
import { tx, joinList } from '../i18n';

/** One or two blind review sessions, plus the auto-rework switch. */
export function useSeats(ws: Workspace | null, { independent = false } = {}) {
  const [count, setCount] = useState<1 | 2>(2);
  const [autoRework, setAutoRework] = useState(true);
  const seat = requestFrom(ws, 'review');
  const seats = seat ? Array.from({ length: count }, () => ({ ...seat })) : [];
  const valid = seats.length === count;
  const form = (
    <div className="seats">
      <EnvironmentHint ws={ws} />
      <div className="seg small" role="radiogroup" aria-label={tx('审核席位')}>
        <button type="button" role="radio" aria-checked={count === 1} className={count === 1 ? 'on' : ''} onClick={() => setCount(1)}>{tx('单席')}</button>
        <button type="button" role="radio" aria-checked={count === 2} className={count === 2 ? 'on' : ''} onClick={() => setCount(2)}>{tx('双席盲审')}</button>
      </div>
      <RoleModel request={seat} label={tx('审核席位 1')} />
      {count === 2 ? <RoleModel request={seat} label={tx('审核席位 2')} /> : null}
      {independent ? null : <label className="check"><input type="checkbox" checked={autoRework} onChange={(e) => setAutoRework(e.target.checked)} /> {tx('需要返工时自动返工、重测和复审（最多一次）')}</label>}
    </div>
  );
  return { form, seats, valid, autoRework };
}

const ROUND_TONE: Record<string, BadgeTone> = { ready: 'ok', needs_rework: 'warn', user_decision: 'plain', incomplete: 'muted' };

/** Only the round for the current implementation and test may offer task actions. */
export function currentTaskReview(task: TaskView): ReviewRound | undefined {
  const latest = task.reviews.findLast((round) =>
    round.metadata.kind === 'review' && round.implementation_attempt === task.implementation_attempt);
  return latest?.source_current ? latest : undefined;
}

/** An unresolved cross-confirmation can belong to a different review of this test. */
export function taskRetryRound(task: TaskView): ReviewRound | undefined {
  const latest = currentTaskReview(task);
  if (!latest || latest.confirmation_execution_incomplete) return undefined;
  const blocked = latest.unresolved_confirmation_review_id;
  const parent = blocked && blocked !== latest.round_id
    ? task.reviews.find((r) => r.round_id === blocked && r.metadata.kind === 'review' && r.source_current
      && r.implementation_attempt === latest.implementation_attempt && r.test_attempt === latest.test_attempt
      && r.candidate === latest.candidate)
    : latest;
  if (!parent?.confirmation_round_id) return parent === latest ? latest : undefined;
  return task.reviews.find((r) => r.round_id === parent.confirmation_round_id && r.metadata.kind === 'confirmation'
    && r.metadata.parent_round_id === parent.round_id && r.snapshot_id === parent.snapshot_id && r.source_current);
}

export function currentIntegrationReview(integration: IntegrationRecord): ReviewRound | undefined {
  const latest = integration.reviews?.findLast((round) => round.metadata.kind === 'review');
  if (integration.superseded_by || !integration.target_is_current) return undefined;
  return latest?.source_current && latest.test_attempt === integration.test?.attempt ? latest : undefined;
}

/** Integration review, confirmation and retry may all produce a reworked revision. */
export function openIntegrationRevision(job: Job) {
  const revision = job.result?.revision as { integration_id?: string } | undefined;
  if (!revision?.integration_id) return;
  const target = to('integrations', revision.integration_id);
  // A revision that is another integration came out of a rework inside this job. When the
  // job did not end as a success, the page it opens says so (see ReworkOutcome).
  const reworked = revision.integration_id !== (job.args as { integration_id?: string } | null | undefined)?.integration_id;
  navigate(reworked && jobEnding(job) !== 'done' ? `${target}?rework_job=${encodeURIComponent(job.job_id)}` : target);
}

/** Retry the failed or unstarted seats in the frozen round that owns them. */
export function ReviewRetry({ round, integrationId, independent = false, onDone }: {
  round: ReviewRound | null | undefined;
  integrationId?: string;
  independent?: boolean;
  onDone?: (job: Job) => void;
}) {
  if (!round) return null;
  const missing = round.seats.filter((seat) => seat.current_attempt === null ||
    seat.attempts.find((attempt) => attempt.number === seat.current_attempt)?.status === 'failed');
  if (!missing.length) return null;
  const seatKeys = missing.map((seat) => seat.key);
  const expected = Object.fromEntries(missing.map((seat) => [seat.key, seat.current_attempt ?? 0]));
  return (
    <ActionButton action={independent ? 'review.retry' : integrationId ? 'integration.retry_review' : 'task.retry_review'}
      label={tx('补跑失败的席位（{0}）', joinList(seatKeys))}
      args={() => ({ ...(integrationId ? { integration_id: integrationId } : {}), round_id: round.round_id,
        seat_keys: seatKeys, expected_attempts: expected })}
      onDone={onDone} />
  );
}

function roundContext(round: ReviewRound): ReviewContext {
  if (round.source_current === false) return 'historical';
  if (round.source_current == null && round.assessment_scope === 'historical_frozen_input') return 'frozen';
  if (round.verification === 'unverified') return 'unverified';
  // A generic review read returns the snapshot's opinion without reopening
  // the task or integration. A standalone review has no such parent gate.
  if (!round.independent_review && round.source_current == null && !round.verification) return 'frozen';
  return 'current';
}

export function RoundVerdict({ round, context = roundContext(round) }: { round: ReviewRound; context?: ReviewContext }) {
  if (context === 'current' && round.unresolved_confirmation_review_id) {
    return <Badge tone="warn">{tx('交叉确认尚未解决')}</Badge>;
  }
  const status = round.assessment?.status ?? 'incomplete';
  const tone = context === 'current' ? ROUND_TONE[status] ?? 'muted'
    : context === 'historical' || context === 'frozen' ? 'muted' : 'warn';
  const label = verdictLabel(round, context);
  return <Badge tone={tone}>{context === 'frozen'
    ? <>{tx('冻结的审核意见')} · <span>{label}</span></> : label}</Badge>;
}

/** A review round in one block: seats with their evidence, the assessment, a link to it. */
export function RoundSummary({ round, context }: { round: ReviewRound; context?: ReviewContext }) {
  const state = context ?? roundContext(round);
  const current = state === 'current';
  const confirmation = round.metadata.kind === 'confirmation';
  const blocking = round.assessment?.groups.filter((g) => g.blocking).length ?? 0;
  const confirmed = round.status === 'ready_for_assessment';
  const confirmationLabel = !confirmed ? tx('确认未完成')
    : current ? tx('确认完成') : tx('已收齐确认意见');
  return (
    <div className="round">
      <div className="round-head">
        <Link href={to('reviews', round.round_id)}>{confirmation ? tx('交叉确认') : tx('审核轮')} <code>{shortId(round.round_id)}</code></Link>
        {round.implementation_attempt != null && round.test_attempt != null
          ? <span className="stamp">{tx('实施 {0} · 测试 {1}', round.implementation_attempt, round.test_attempt)}</span> : null}
        {round.execution_incomplete ? <Badge tone="warn">{tx('执行回执不完整')}</Badge>
          : confirmation ? <Badge tone={confirmed && current ? 'ok' : 'muted'}>{confirmationLabel}</Badge>
          : <RoundVerdict round={round} context={state} />}
        {!confirmation && blocking ? <Badge tone={current ? 'fail' : 'muted'}>{tx('{0} 条阻塞意见', blocking)}</Badge> : null}
        {round.seats.length > 1 ? <span className="stamp">{confirmation ? tx('双席') : tx('双席，互不可见')}</span> : <span className="stamp">{tx('单席')}</span>}
        {round.verification ? <span className="stamp">{VERIFICATION_LABEL[round.verification] ?? round.verification}</span> : null}
        {round.metadata.rework_from_round_id ? <span className="stamp">{tx('返工后的复审')}</span> : null}
      </div>
      {current && !confirmation && round.unresolved_confirmation_review_id
        ? <Link href={to('reviews', round.unresolved_confirmation_review_id)}>{tx('查看尚未解决的交叉确认')}</Link> : null}
      <ul className="seat-list">
        {round.seats.map((s) => {
          const at = s.attempts[s.attempts.length - 1];
          return (
            <li key={s.key}>
              <code>{s.key}</code>
              <Badge tone={!at || !current ? 'muted' : at.status === 'succeeded' ? 'ok' : at.status === 'running' ? 'live' : 'fail'}>{!at ? tx('未开始') : at.status === 'succeeded' ? tx('完成') : at.status === 'running' ? tx('进行中') : tx('失败')}</Badge>
              <Evidence reportedModel={at?.reported_model} reportedEffort={at?.reported_effort} request={{ model: s.requested_model, effort: s.requested_effort }} />
              {s.attempts.length > 1 ? <span className="stamp">{tx('第 {0} 次', s.attempts.length)}</span> : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Pick the named test commands to run; defaults to the card's required tests. */
export function useCommands(available: string[], required: string[]) {
  const [picked, setPicked] = useState<string[] | null>(null);
  const value = picked ?? required.filter((r) => available.includes(r));
  const form = available.length ? (
    <div className="commands">
      {available.map((name) => (
        <label key={name} className="check">
          <input type="checkbox" checked={value.includes(name)} onChange={(e) => setPicked(e.target.checked ? [...value, name] : value.filter((v) => v !== name))} />
          <code>{name}</code>{required.includes(name) ? <span className="stamp">{tx('卡片要求')}</span> : null}
        </label>
      ))}
    </div>
  ) : <p className="action-why">{tx('任务读回里没有登记测试命令，没法提交测试。')}</p>;
  return { form, commands: value };
}
