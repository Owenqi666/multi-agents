// One implementation run (a direct stage's card, or a leaf): attempts, tests, reviews, and
// the next step the readback offers. Buttons follow next_action and the gate fields only.

import { useState } from 'react';
import type { ArtifactRef, HandoffChoice, Job, TaskView } from '../api/types';
import { useArchiveMode, useWorkspace } from '../api/workspace';
import { shortId, timeText, VERIFICATION_LABEL } from '../app/labels';
import { Link, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { Badge, endingText, jobEnding } from '../components/Badge';
import { ReadFrame } from '../components/ReadNote';
import { handoffArgs, handoffLabel, HandoffEvidence, HandoffPicker } from '../components/HandoffTemplate';
import { reviewToRestart } from '../stage/evidence';
import { DispatchForm } from './TaskPlanPage';
import { recordedProgress } from './RecordedDemo';
import { TaskAttemptEvidence } from './TaskAttemptEvidence';
import { TaskSessionLogs } from './SessionLogs';
import { currentTaskReview, ReviewRetry, RoundSummary, taskRetryRound, useCommands, useSeats } from './bits';
import { ArtifactLinks, Evidence, Facts, NextNote, Page, Section, useResource } from './common';
import { tx, joinList } from '../i18n';

const PHASE: Record<string, string> = {
  ready: '等待实施', implementing: '实施中', awaiting_delivery: '等待交付', delivered: '已交付', failed: '失败', cancelled: '已取消',
  planning_required: '需要先规划',
};

export function TaskPanel({ task, detail = false, sessionArtifacts, frozenHandoff }: { task: TaskView; frozenHandoff?: HandoffChoice; detail?: boolean; sessionArtifacts?: readonly ArtifactRef[] }) {
  const stageHandoff = frozenHandoff ?? task.implementation_template;
  const [handoff, setHandoff] = useState<HandoffChoice>();
  const ws = useWorkspace();
  const archive = useArchiveMode();
  const lastRound = currentTaskReview(task);
  const hasBlocker = lastRound?.assessment?.groups.some((group) => group.blocking);
  const staleNote = detail && recordedProgress(task);
  const requested = archive || staleNote ? null : task.next_action;
  const next = requested?.kind === 'rework' && (!hasBlocker || requested.review_round_id !== lastRound?.round_id)
    ? null : requested;
  const kind = next?.kind ?? null;
  const card = task.details?.input?.card;
  const available = task.details?.input?.frozen_rules?.rules?.commands?.map((c) => c.name) ?? [];
  const cmd = useCommands(available, card?.test_refs ?? []);
  const seats = useSeats(ws.data);
  const interrupted = !archive && reviewToRestart(task);
  const retryRound = archive ? undefined : taskRetryRound(task);
  // The current decision can point to a round that cannot verify its own receipts.
  const dispute = !lastRound && next?.kind === 'user_decision' && next.review_round_id
    && task.reviews.some((r) => r.metadata.kind === 'review' && r.implementation_attempt === task.implementation_attempt
      && r.candidate === task.candidate && r.execution_incomplete && r.unresolved_confirmation_review_id === next.review_round_id)
    ? next.review_round_id : undefined;
  const attempt = task.implementation_attempt;
  // Retesting the same candidate. The task record carries one test per implementation: its
  // current one. On it the service says whether it would accept a retest (`details.retry_ready`:
  // the current test of the current candidate, finished as failed, cancelled or awaiting
  // evidence, and settled). That alone decides the entry, whatever the next step is and whether
  // or not this test was already reviewed: the earlier review stays on record with the test it
  // looked at, and a review after the retest is about the new test. The commands go out in
  // their order with the declaration of that test. A record without the field (an older
  // service) gets no entry. The test policy (tool directories) is checked by the service when
  // the retest runs.
  const [retested, setRetested] = useState<Job | null>(null);
  const lastTest = attempt === null ? undefined : task.tests.find((t) => t.implementation_attempt === attempt && t.details?.is_current !== false);
  const declared = lastTest?.details?.declaration_source;
  const retest = !archive && attempt !== null && lastTest
    && lastTest.details?.retry_ready === true && typeof declared === 'string' && declared && lastTest.commands.length
    ? { commands: [...lastTest.commands].sort((a, b) => a.sequence - b.sequence).map((c) => c.name), declaration_source: declared }
    : null;
  // A review of this implementation exists already (of the test that is about to be replaced).
  const reviewedBefore = task.reviews.some((round) => round.implementation_attempt === undefined || round.implementation_attempt === attempt);
  const reworked = task.attempts.some((a) => a.request.kind === 'task_rework_started');
  const implementation = (
    <>
      {staleNote}
      <Section title={tx('实施')} note={<NextNote next={next} />}>
        <Facts rows={[
          [tx('阶段'), (PHASE[task.phase] ? tx(PHASE[task.phase]!) : task.phase)],
          [tx('核验'), <Badge tone={task.verification === 'verified' ? 'ok' : 'warn'}>{VERIFICATION_LABEL[task.verification] ?? task.verification}</Badge>],
          [tx('候选'), task.candidate ? <code>{shortId(task.candidate, 10)}</code> : tx('还没有')],
          [tx('改动'), task.candidate ? <span className="row"><Link href={to('diffs', 'task', task.task_run_id)}>{tx('累计 diff')}</Link>{reworked ? <Link href={`${to('diffs', 'task', task.task_run_id)}?against=parent`}>{tx('返工增量')}</Link> : null}</span> : '—'],
          [tx('预算'), task.budget ? tx('还剩 {0} 次', task.budget.remaining) : '—'],
          [tx('返工'), task.rework_used ? tx('已用过一次') : tx('还没用')],
        ]} />
        {task.attempts.length ? (
          <ol className={detail ? 'task-attempts' : 'attempt-list'} aria-label={tx('实施尝试')}>
            {task.attempts.map((a, i) => detail ? (
              <TaskAttemptEvidence key={i} attempt={a} number={a.runtime?.number ?? i + 1} />
            ) : (
              <li key={i}>
                <span>{a.request.kind === 'task_rework_started' ? tx('返工') : tx('第 {0} 次实施', i + 1)}</span>
                <Evidence reportedModel={a.runtime?.reported_model} reportedEffort={a.runtime?.reported_effort} request={a.request.decision.choice} />
                <HandoffEvidence request={a.request} />
                <span className="stamp">{timeText(a.request.started_at)}</span>
                {a.runtime?.status ? <span className="stamp">{a.runtime.status}</span> : null}
              </li>
            ))}
          </ol>
        ) : null}
        <div className="form-actions">
          {detail ? null : <Link className="btn" href={to('tasks', task.task_run_id)}>{tx('实施详情')}</Link>}
          {kind === 'run' && !task.attempts.length && !task.implementation_limits ? (
            <>
              {stageHandoff ? <span className="stamp">{tx('阶段交接选择')} · {handoffLabel(stageHandoff)}</span> : <HandoffPicker value={handoff} onChange={setHandoff} />}
              <ActionButton action="task.run" primary label={tx('开始实施')} args={() => ({ planning_run_id: task.planning_run_id, ...handoffArgs(stageHandoff ? undefined : handoff) })} />
            </>
          ) : null}
          {kind === 'run' && task.attempts.length ? (
            <ActionButton action="task.retry" primary label={tx('重试实施')} args={() => ({ planning_run_id: task.planning_run_id })} />
          ) : null}
          {kind === 'budget_exhausted' || kind === 'reconciliation_required' || (kind === 'user_decision' && !lastRound) ? <p className="action-why"><NextNote next={next} /></p> : null}
        </div>
      </Section>

      {kind === 'run' && !task.attempts.length && task.implementation_limits ? (
        <DispatchForm planId={task.planning_run_id} stale={false} limits={task.implementation_limits} />
      ) : null}

      {sessionArtifacts ? <TaskSessionLogs attempts={task.attempts} artifacts={sessionArtifacts} /> : null}
    </>
  );

  if (staleNote) return implementation;
  return (
    <>
      {implementation}
      <Section title={tx('测试')} note={tx('工作台运行登记过的命令，不用模型。')}>
        {task.tests.length ? (
          <ul className="plain-list">
            {task.tests.map((t) => (
              <li key={`${t.implementation_attempt}-${t.test_attempt}`} className="row">
                <span>{tx('实施 {0} · 测试 {1}', t.implementation_attempt, t.test_attempt)}</span>
                <Badge tone={t.verification === 'verified' && t.commands.every((c) => c.status === 'passed') ? 'ok' : 'warn'}>{joinList(t.commands.map((c) => `${c.name} ${c.status === 'passed' ? tx('通过') : c.status}`), '，')}</Badge>
                <TestLogs taskRunId={task.task_run_id} implementation={t.implementation_attempt} test={t.test_attempt} />
              </li>
            ))}
          </ul>
        ) : <p className="muted">{tx('还没有测试。')}</p>}
        {kind === 'task_test' && attempt !== null ? (
          <div className="form-actions column">
            {cmd.form}
            <ActionButton action="task.test" primary label={tx('运行测试')} disabled={!cmd.commands.length} reason={tx('至少选一条命令。')}
              args={() => ({ task_run_id: task.task_run_id, implementation_attempt: attempt, commands: cmd.commands, declaration_source: 'PM' })} />
          </div>
        ) : null}
        {retest && attempt !== null ? (
          <div className="form-actions column">
            <ActionButton action="task.test" label={tx('按原环境重新测试')}
              args={() => ({ task_run_id: task.task_run_id, implementation_attempt: attempt, commands: retest.commands, declaration_source: retest.declaration_source })}
              onSubmitted={() => setRetested(null)} onDone={setRetested} />
            <p className="action-why">{tx('用上一次测试的命令（{0}）和声明对同一个候选再跑一遍。运行环境没有变化时结果通常相同；服务换过工具目录之后的重测暂不支持，会被拒绝。', joinList(retest.commands))}</p>
            <p className="action-why">{reviewedBefore
              ? tx('之前的审核会保留，它看的是上一次测试。重新测试通过后，要对新的测试结果重新送审。')
              : tx('重新测试会成为这个候选当前的测试：它结束之前不能开始审核，之后的审核看的是这一次的结果。')}</p>
          </div>
        ) : null}
        {retested ? (
          <p className={jobEnding(retested) === 'done' ? 'stale-note' : 'stale-note problem'} role="status">
            {jobEnding(retested) === 'done' ? tx('重新测试通过了，上面是最新一次测试。')
              : jobEnding(retested) === 'unmet' ? tx('重新测试跑完了，结果不是通过。看上面最新一次测试的记录和日志。')
                : jobEnding(retested) === 'refused' ? tx('重新测试被服务拒绝：{0}。上面的测试记录是重新读取的，以它为准。', retested.error?.message ?? tx('退出码 {0}', retested.exit_code ?? '—'))
                  : endingText(tx('重新测试'), retested)}
            {' '}<Link href={to('jobs', retested.job_id)}>{tx('查看那个作业')}</Link>
          </p>
        ) : null}
      </Section>

      <Section title={tx('代码审核')} note={tx('双席盲审时，两席同时开始，互不可见，结论汇总双方意见。')}>
        {task.reviews.length ? task.reviews.map((r) => {
          const current = r.metadata.kind === 'confirmation' ? lastRound?.confirmation_round_id : lastRound?.round_id;
          const historical = current !== r.round_id || r.test_attempt !== lastTest?.test_attempt
            || (r.candidate != null && r.candidate !== task.candidate);
          return <RoundSummary key={r.round_id} round={r} context={historical ? 'historical' : undefined} />;
        }) : <p className="muted">{tx('还没有审核。')}</p>}
        {kind === 'task_review' && attempt !== null && next?.test_attempt != null ? (
          <div className="form-actions column">
            {interrupted ? <p className="stale-note" role="status">{tx('审核已保存，但本轮无法核验。新审核将沿用测试 {0} 的结果。请先核对席位和自动返工设置，刷新后这些选项会恢复默认值。', next.test_attempt)}</p> : null}
            {seats.form}
            <ActionButton action="task.review" primary label={interrupted ? tx('发起新一轮审核') : tx('开始审核')} disabled={!seats.valid} reason={tx('请检查 Codex 环境。')}
              args={() => ({ task_run_id: task.task_run_id, implementation_attempt: attempt, test_attempt: next.test_attempt, seats: seats.seats, ...(seats.autoRework ? {} : { auto_rework: false }) })} />
          </div>
        ) : null}
        <div className="form-actions">
          {dispute ? <Link href={to('reviews', dispute)}>{tx('查看尚未解决的交叉确认')}</Link> : null}
          <ReviewRetry round={retryRound} />
          {lastRound && !archive && hasBlocker && lastRound.seats.length === 2 && !lastRound.confirmation_round_id && lastRound.status === 'ready_for_assessment' ? (
            <ActionButton action="task.confirm" label={tx('请两席交叉确认')} args={() => ({ round_id: lastRound.round_id })} />
          ) : null}
          {!hasBlocker && lastRound?.assessment?.reasons.includes('candidate_tests_failed') ? (
            <p className="action-why">{tx('请先查看失败的测试。审核席位没有提出可供交叉确认或返工的阻塞意见。')}</p>
          ) : null}
          {kind === 'rework' && next?.review_round_id ? (
            <ActionButton action="task.rework" primary label={tx('按阻塞意见返工')} args={() => ({ round_id: next.review_round_id })} />
          ) : null}
          {kind === 'user_decision' && lastRound ? <p className="action-why"><NextNote next={next} /></p> : null}
        </div>
      </Section>
    </>
  );
}

/** Test logs come from the task-test record, which takes the repository lock: read only on
 *  demand and never while a job runs. */
function TestLogs({ taskRunId, implementation, test }: { taskRunId: string; implementation: number; test: number }) {
  const [open, setOpen] = useState(false);
  const read = useResource<unknown>('task-test', taskRunId, { implementation_attempt: implementation, test_attempt: test }, { enabled: open });
  if (!open) return <button type="button" className="link" onClick={() => setOpen(true)}>{tx('日志')}</button>;
  return (
    <ReadFrame read={read} what={tx('测试日志')}>
      {(r) => <ArtifactLinks artifacts={r.artifacts} locking
        label={(a) => a.coordinates ? { log: 'command', command: a.coordinates.sequence, stream: a.stream } : undefined} />}
    </ReadFrame>
  );
}

export function TaskPage({ id }: { id: string }) {
  const read = useResource<TaskView>('task', id, { implementation: 1, session_logs: 1 });
  const task = read.data?.id === id ? read.data.data : null;
  return (
    <Page kicker={tx('实施 · {0}', shortId(id))} title={tx('实施和审核')}>
      <ReadFrame read={{ ...read, data: task }} what={tx('实施记录')}>
        {(t) => <TaskPanel key={id} task={t} detail sessionArtifacts={read.data?.artifacts ?? []} />}
      </ReadFrame>
    </Page>
  );
}
