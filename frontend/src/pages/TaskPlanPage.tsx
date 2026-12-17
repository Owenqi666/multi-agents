import { useState } from 'react';
import { ApiError, errorText } from '../api/transport';
import { api } from '../api/client';
import { useJobs } from '../api/jobs';
import { useRead } from '../api/reads';
import type { HandoffChoice, ImplementationLimits, PlanningView, RunItem } from '../api/types';
import { useArchiveMode, useWorkspace, useWorkspaceWritesAllowed } from '../api/workspace';
import { shortId, timeText, VERIFICATION_LABEL } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { handoffArgs, HandoffPicker } from '../components/HandoffTemplate';
import { Badge } from '../components/Badge';
import { EnvironmentHint, RoleModel, requestFrom } from '../components/RoleModel';
import { ReadFrame } from '../components/ReadNote';
import { Facts, NextNote, Page, Raw, Section, useResource } from './common';
import { PlanningAttempts } from './PlanningAttempts';
import { tx } from '../i18n';

const PHASE: Record<string, string> = {
  pending: '等待规划', drafting: '草拟中', reviewing: '复核中', awaiting_validation: '等待核验',
  awaiting_review: '等待复核', revision_required: '需要修改', reconciliation_required: '待对账',
  failed: '失败', cancelling: '正在取消', cancelled: '已取消', ready: '已复核', bound: '已绑定实施',
};

export function OpenTaskPlanPage() {
  const [id, setId] = useState('');
  const writesAllowed = useWorkspaceWritesAllowed();
  const history = useRead<{ items: RunItem[] }>('runs/plan', () => api.runs('plan'), { locking: false, pollWhileJob: true });
  return (
    <Page title={tx('打开单卡规划')} aside={writesAllowed ? <Link className="btn primary" href="/task-plans/new">{tx('新建单卡规划')}</Link> : undefined}>
      <Section title={tx('已有规划')} note={tx('输入在这个仓库中生成的规划运行 ID。')}>
        <form className="task-plan-open form-actions" onSubmit={(event) => {
          event.preventDefault();
          if (id.trim()) navigate(to('task-plans', id.trim()));
        }}>
          <label>{tx('规划运行 ID')}
            <input className="field mono" value={id} onChange={(event) => setId(event.target.value)} required />
          </label>
          <button className="btn primary" type="submit" disabled={!id.trim()}>{tx('打开规划')}</button>
        </form>
      </Section>
      <Section title={tx('规划历史')}>
        <ReadFrame read={history} what={tx('规划历史')}>
          {({ items }) => {
            const plans = items.filter((item) => item.kind === 'plan');
            return plans.length ? <ul className="plain-list" aria-label={tx('规划历史')}>
              {plans.map((plan) => <li key={plan.id}>
                <Link href={to('task-plans', plan.id)}>{plan.label} <code>{shortId(plan.id)}</code></Link>
                <span className="stamp">{timeText(plan.updated_at)}</span>
              </li>)}
            </ul> : <p className="muted">{tx('工作台还没有登记规划。')}</p>;
          }}
        </ReadFrame>
      </Section>
    </Page>
  );
}

export function DispatchForm({ planId, stale, limits }: { planId: string; stale: boolean; limits?: ImplementationLimits }) {
  const { data: ws } = useWorkspace();
  const { active, settling, submitting } = useJobs();
  const [handoff, setHandoff] = useState<HandoffChoice>();
  const implementation = requestFrom(ws, 'implementation');
  const blocked = implementation && limits?.allowed_models && !limits.allowed_models.includes(implementation.model);
  const busy = stale || active !== null || settling || submitting !== null;

  return (
    <Section title={tx('实施配置')} note={tx('实施遵循当前任务的冻结规则。模型不可用时不会自动切换。')}>
      {ws?.read_only ? <p className="muted">{tx('当前工作区为只读。')}</p> : (
        <>
          <EnvironmentHint ws={ws} />
          <fieldset className="task-dispatch" aria-label={tx('实施配置')} disabled={busy}>
            <RoleModel request={implementation} label={tx('实施模型')} />
            <HandoffPicker value={handoff} onChange={setHandoff} />
            <div className="row">
              <ActionButton action="task.run" primary label={tx('开始实施')} disabled={!implementation || !!blocked}
                reason={blocked ? tx('冻结规则未允许此模型。请在允许该模型的基线上重新规划。') : tx('请检查 Codex 环境。')}
                args={() => implementation && ({ planning_run_id: planId, implementation, ...handoffArgs(handoff) })}
                onDone={(job) => {
                  if (window.location.pathname !== to('task-plans', planId)) return;
                  const task = job.resources?.find((resource) => resource.kind === 'task');
                  navigate(task ? to('tasks', task.id) : to('jobs', job.job_id));
                }} />
            </div>
          </fieldset>
        </>
      )}
    </Section>
  );
}

/** `reused` comes from a correction that was submitted again (?reused=1): the service made no
 *  second planning and sent the page to the one it already had. */
export function TaskPlanPage({ id, reused = false }: { id: string; reused?: boolean }) {
  const read = useResource<PlanningView>('plan', id, { implementation: 1 });
  const plan = read.data?.id === id ? read.data.data : null;
  const archive = useArchiveMode();
  const writesAllowed = useWorkspaceWritesAllowed();
  const [refused, setRefused] = useState<string | null>(null);
  return (
    <Page title={tx('单卡规划')} aside={<Link className="btn small" href="/task-plans">{tx('打开其他规划')}</Link>}>
      {reused ? <p className="stale-note" role="status">{tx('这是之前那次提交已经建好的规划，这一次没有重复创建。它还没开始或没有完成时，可以在本页点「重试规划」继续。规划预算用完时，相同的输入不会重置预算：要改需求、基线或声明再提交，才会建新的一份。')}</p> : null}
      <ReadFrame read={{ ...read, data: plan }} what={tx('单卡规划')}>
        {(record) => {
          const input = record.details?.input;
          const questions = record.questions ?? [];
          const blocked = questions.some((question) => question.blocks_dispatch && !question.resolution);
          const next = record.next_action;
          return <>
            <Section title={tx('卡片')} note={archive ? undefined : blocked ? tx('回答阻塞问题后新建一份规划。')
              : next?.kind === 'budget_exhausted' ? tx('冻结的规划预算已用完。相同的输入不会重置预算：要改需求、基线或声明，新建一份规划。')
                : next?.kind === 'plan_retry' ? next.detail : <NextNote next={next} />}>
              <Facts rows={[
                [tx('规划运行 ID'), <code className="task-data">{record.planning_run_id}</code>],
                [tx('目标'), typeof record.card?.goal === 'string' ? record.card.goal : '—'],
                [tx('状态'), (PHASE[record.phase] ? tx(PHASE[record.phase]!) : record.phase)],
                [tx('核验'), <Badge tone={record.verification === 'verified' ? 'ok' : 'warn'}>{VERIFICATION_LABEL[record.verification] ?? record.verification}</Badge>],
              ]} />
              {record.details?.validation_error ? <p className="goal-text">{record.details.validation_error}</p> : null}
              {record.details?.source_errors?.length ? <ul className="plain-list">{record.details.source_errors.map((error, index) => <li className="task-data" key={index}>{error}</li>)}</ul> : null}
              {record.card ? <Raw value={record.card} label={tx('完整任务卡')} /> : null}
              {record.task_run_id ? <div><Link className="btn" href={to('tasks', record.task_run_id)}>{tx('实施详情')}</Link></div> : null}
              {writesAllowed && record.retry_configurable === true && !record.task_run_id ? (
                <ActionButton action="plan.retry" label={tx('重试规划')} disabled={read.stale} args={() => ({ planning_run_id: record.planning_run_id })}
                  // Refused on submission (the budget ran out meanwhile, say): what the page shows is out
                  // of date. The reason is kept here, because the button may be gone after the reading.
                  onRejected={(error) => { setRefused(error instanceof ApiError ? error.message || errorText(error) : null); read.reload(); }}
                  onSubmitted={() => setRefused(null)}
                  onDone={(job) => {
                    if (window.location.pathname === to('task-plans', id) && job.exit_code !== 0 && !job.resources?.some((resource) => resource.kind === 'plan' && resource.id === id)) {
                      navigate(to('jobs', job.job_id));
                    }
                  }} />
              ) : null}
              {refused ? <p className="stale-note problem" role="alert">{tx('重试没有被接受：{0}', refused)}</p> : null}
            </Section>
            {questions.length ? (
              <Section title={tx('规划问题')}>
                <ul className="plan-question-list">
                  {questions.map((question, index) => (
                    <li key={index}>
                      <p className="row"><Badge tone={question.blocks_dispatch && !question.resolution ? 'warn' : 'muted'}>{question.resolution ? tx('已回答') : question.blocks_dispatch ? tx('阻塞实施') : tx('待回答')}</Badge>
                        <span className="task-data">{question.question}</span></p>
                      {question.resolution ? <p className="goal-text">{question.resolution}</p> : null}
                      {writesAllowed && question.blocks_dispatch && !question.resolution && input && record.standalone ? (
                        <Link className="btn small" href={`/task-plans/new?${new URLSearchParams({ from: id, question: String(index) })}`}>{tx('回答后新建规划')}</Link>
                      ) : null}
                    </li>
                  ))}
                </ul>
              </Section>
            ) : null}
            {writesAllowed && !blocked && record.dispatch_configurable === true && !record.task_run_id ? <DispatchForm key={id} planId={id} stale={read.stale} limits={record.implementation_limits} /> : null}
            <Section title={tx('规划尝试')}>
              <PlanningAttempts label={tx('草拟尝试')} attempts={record.attempts.draft} request={input?.draft_request} />
              <PlanningAttempts label={tx('复核尝试')} attempts={record.attempts.review} request={input?.review_request} />
            </Section>
            {input ? (
              <Section title={tx('冻结输入')}>
                {input.requirements ? <pre className="goal-text">{input.requirements}</pre> : null}
                {input.frozen_rules?.baseline_commit ? <Facts rows={[[ tx('基线提交'), <code className="task-data">{input.frozen_rules.baseline_commit}</code> ]]} /> : null}
                <Raw value={input} label={tx('完整冻结输入')} />
              </Section>
            ) : null}
          </>;
        }}
      </ReadFrame>
    </Page>
  );
}
