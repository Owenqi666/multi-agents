import { useCallback, useMemo, useRef, useState } from 'react';
import { ApiError, errorText } from '../api/transport';
import { api } from '../api/client';
import { useJobs } from '../api/jobs';
import { useRead } from '../api/reads';
import type { HandoffChoice, ImplementationLimits, PlanningView, RunItem, Workspace } from '../api/types';
import { useArchiveMode, useWorkspace, useWorkspaceWritesAllowed } from '../api/workspace';
import { shortId, timeText, VERIFICATION_LABEL } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { handoffArgs, HandoffPicker } from '../components/HandoffTemplate';
import { Badge } from '../components/Badge';
import { candidatesFor, ModelPicker, requestFrom, type PickerChoice } from '../components/ModelPicker';
import { ReadFrame } from '../components/ReadNote';
import { EnvironmentHint } from './GoalPages';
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

interface Backup {
  id: number;
  choice: PickerChoice | null;
}

function BackupPicker({ backup, index, length, ws, choose, move, remove }: {
  backup: Backup;
  index: number;
  length: number;
  ws: Workspace | null;
  choose: (id: number, value: PickerChoice | null) => void;
  move: (index: number, direction: -1 | 1) => void;
  remove: (id: number) => void;
}) {
  const label = tx('备选 {0}', index + 1);
  const onChange = useCallback((value: PickerChoice | null) => choose(backup.id, value), [backup.id, choose]);
  return (
    <li className="task-backup">
      <ModelPicker ws={ws} role="fallback" value={backup.choice} onChange={onChange} label={label} />
      <div className="row">
        <button type="button" className="btn small quiet" aria-label={tx('{0} 上移', label)} disabled={index === 0} onClick={() => move(index, -1)}>{tx('上移')}</button>
        <button type="button" className="btn small quiet" aria-label={tx('{0} 下移', label)} disabled={index === length - 1} onClick={() => move(index, 1)}>{tx('下移')}</button>
        <button type="button" className="btn small quiet" aria-label={tx('删除{0}', label)} onClick={() => remove(backup.id)}>{tx('删除')}</button>
      </div>
    </li>
  );
}

export function DispatchForm({ planId, stale, limits }: { planId: string; stale: boolean; limits?: ImplementationLimits }) {
  const { data: workspace } = useWorkspace();
  const ws = useMemo(() => {
    if (!workspace || !limits) return workspace;
    const roles = workspace.presets.roles.map((role) => role.id === 'implementation' || role.id === 'fallback'
      ? { ...role, candidates: role.candidates.filter((model) => ['Sol', 'Opus'].includes(model.family) && (!limits.allowed_models || limits.allowed_models.includes(model.model))) }
      : role);
    return { ...workspace, presets: { ...workspace.presets, roles } };
  }, [workspace, limits]);
  const { active, settling, submitting } = useJobs();
  const [handoff, setHandoff] = useState<HandoffChoice>();
  const [manuallySelected, setExplicit] = useState(false);
  const explicit = manuallySelected || limits?.default_requires_override === true;
  const [primary, setPrimary] = useState<PickerChoice | null>(null);
  const [backups, setBackups] = useState<Backup[]>([]);
  const nextId = useRef(0);
  const choose = useCallback((id: number, value: PickerChoice | null) => {
    setBackups((items) => items.map((item) => item.id === id ? { ...item, choice: value } : item));
  }, []);
  const remove = (id: number) => setBackups((items) => items.filter((item) => item.id !== id));
  const add = () => {
    const id = nextId.current++;
    setBackups((items) => [...items, { id, choice: null }]);
  };
  const move = (index: number, direction: -1 | 1) => {
    setBackups((items) => {
      const picked = items[index];
      if (!picked) return items;
      return items.toSpliced(index, 1).toSpliced(index + direction, 0, picked);
    });
  };

  const implementation = explicit ? requestFrom(ws, 'implementation', primary) : null;
  const fallbacks = backups.map((backup) => requestFrom(ws, 'fallback', backup.choice));
  const incomplete = (explicit && !implementation) || fallbacks.some((fallback) => fallback === null);
  const busy = stale || active !== null || settling || submitting !== null;

  return (
    <Section title={tx('实施配置')} note={tx('主选默认取冻结规则。备选按列表顺序检查，规则不允许的型号会被跳过。')}>
      {ws?.read_only ? <p className="muted">{tx('当前工作区为只读。')}</p> : (
        <>
          <EnvironmentHint ws={ws} />
          <fieldset className="task-dispatch" aria-label={tx('实施配置')} disabled={busy}>
            {limits ? <p className="muted">{limits.allowed_models?.length === 0
              ? tx('冻结规则未允许这张卡使用中层执行者。请在允许 Sol 或 Opus 的基线上重新规划。')
              : limits.default_requires_override
              ? tx('顶层草拟者无法使用冻结规则的默认执行者。请选择规则允许的 Sol 或 Opus。')
              : tx('顶层草拟者的实施和备选模型可选 Sol 或 Opus。')}</p> : null}
            {limits?.default_requires_override ? null : <label className="check">
              <input type="checkbox" checked={explicit} onChange={(event) => setExplicit(event.target.checked)} /> {tx('指定实施模型')}
            </label>}
            {explicit && limits?.allowed_models?.length !== 0 ? <ModelPicker ws={ws} role="implementation" value={primary} onChange={setPrimary} label={tx('实施模型')} /> : null}
            {backups.length ? (
              <ol className="task-backups" aria-label={tx('备选模型链')}>
                {backups.map((backup, index) => (
                  <BackupPicker key={backup.id} backup={backup} index={index} length={backups.length} ws={ws} choose={choose} move={move} remove={remove} />
                ))}
              </ol>
            ) : null}
            <HandoffPicker value={handoff} onChange={setHandoff} />
            <div className="row">
              <button className="btn" type="button" onClick={add} disabled={!candidatesFor(ws, 'fallback').length}>{tx('添加备选')}</button>
              <ActionButton action="task.run" primary label={tx('开始实施')} disabled={incomplete} reason={tx('先选好各项模型和档位。')}
                args={() => ({
                  planning_run_id: planId, ...handoffArgs(handoff),
                  ...(implementation ? { implementation } : {}),
                  ...(fallbacks.length ? { fallbacks } : {}),
                })}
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
      {reused ? <p className="stale-note" role="status">{tx('这是之前那次提交已经建好的规划，这一次没有重复创建。它还没开始或没有完成时，可以在本页点「重试规划」继续。规划预算用完时，相同的输入不会重置预算：要改需求、基线、指定的模型或声明再提交，才会建新的一份。')}</p> : null}
      <ReadFrame read={{ ...read, data: plan }} what={tx('单卡规划')}>
        {(record) => {
          const input = record.details?.input;
          const questions = record.questions ?? [];
          const blocked = questions.some((question) => question.blocks_dispatch && !question.resolution);
          const next = record.next_action;
          return <>
            <Section title={tx('卡片')} note={archive ? undefined : blocked ? tx('回答阻塞问题后新建一份规划。')
              : next?.kind === 'budget_exhausted' ? tx('冻结的规划预算已用完。相同的输入不会重置预算：要改需求、基线、指定的模型或声明，新建一份规划。')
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
