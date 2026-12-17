// 项目计划: read the plan, revise it (each save makes a new version), walk older versions,
// and claim stages in direct or delegate mode.

import { useEffect, useMemo, useState } from 'react';
import { api, isLockingKind } from '../api/client';
import { jobs } from '../api/jobs';
import { lockBusy, useRead } from '../api/reads';
import type { HandoffChoice, PlanStage, Project, ProjectPlan, Resource, Stage, StageRun, Workspace } from '../api/types';
import { useArchiveMode, useWorkspace } from '../api/workspace';
import { shortId, stageModeLabel, timeText } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { handoffArgs, HandoffPicker } from '../components/HandoffTemplate';
import { Badge } from '../components/Badge';
import { EmptyState } from '../components/EmptyState';
import { EnvironmentHint, RoleModel, requestFrom } from '../components/RoleModel';
import { ReadFrame, ReadWarning } from '../components/ReadNote';
import { scratchAcceptance } from '../stage/evidence';
import { ArtifactLinks, Evidence, Facts, Page, Raw, Section, useLocate, useResource } from './common';
import { tx, joinList } from '../i18n';

type Carried = {
  stage_id: string; plan_id: string; stage_run_id: string;
  scratch?: string; scratch_baseline?: string;
  candidate?: string; test_attempt?: number; review_round_id?: string;
  integration?: {
    integration_id: string; candidate: string; test_attempt: number;
    test_evidence_hash: string; review_round_id: string; review_snapshot_id: string;
  };
};
type LocalSource = StageRun & { goal_id: string };
type StageRuns = {
  plan_id: string; stages: StageRun[]; continued_prerequisites?: Carried[]; local_stage_sources?: LocalSource[];
};
type Source = { local: LocalSource; carried?: never } | { carried: Carried; local?: never };
type PlanVersion = { plan: ProjectPlan; stages: StageRun[] };

// A clone has a different goal and cannot open the source checkout's resources.
// Only accept a single, coherent projection from the current plan's stage list.
function continuedSource(plan: ProjectPlan, runs: StageRuns | null, id: string): Source | null {
  if (!plan.source_plan_id || !runs || runs.stages.some((run) => run.stage_id === id)) return null;
  const matches = runs.continued_prerequisites?.filter((item) => item?.stage_id === id) ?? [];
  const local = runs.local_stage_sources?.filter((item) => item?.stage_id === id) ?? [];
  if (matches.length + local.length !== 1) return null;
  const identifier = (value?: string) => typeof value === 'string' && value.trim().length > 0;
  const reference = local[0] ?? matches[0];
  if (!reference || !identifier(reference.stage_run_id) || !identifier(reference.plan_id) || reference.plan_id === plan.plan_id) return null;
  if (local[0]) {
    const run = local[0];
    return identifier(run.goal_id) && run.goal_id !== plan.goal.goal_id && identifier(run.planning_run_id)
      && identifier(run.execution_baseline) && (run.mode === 'delegate' || run.mode === 'direct') ? { local: run } : null;
  }
  const item = matches[0]!;
  const commit = (value?: string) => typeof value === 'string' && /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(value);
  const digest = (value?: string) => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
  const proof = item.integration;
  if (item.scratch != null || item.scratch_baseline != null) {
    return proof == null && item.candidate == null && item.test_attempt == null && item.review_round_id == null
      && digest(item.scratch) && commit(item.scratch_baseline) ? { carried: item } : null;
  }
  return proof && identifier(proof.integration_id) && commit(item.candidate) && proof.candidate === item.candidate
    && Number.isSafeInteger(proof.test_attempt) && proof.test_attempt > 0 && proof.test_attempt === item.test_attempt
    && digest(proof.test_evidence_hash) && identifier(proof.review_round_id) && proof.review_round_id === item.review_round_id
    && digest(proof.review_snapshot_id) ? { carried: item } : null;
}

function planAt(read: Resource<ProjectPlan> | null, id: string) {
  return read?.kind === 'project-plan' && read.id === id && read.data?.plan_id === id ? read.data : null;
}

const mismatchedRecord = new Error('The plan resource does not match the request');

function usePlanRecord<T>(
  kind: 'project-plan' | 'project-stages', id: string | null,
  validate: (read: Resource<T> | null, id: string) => T | null,
) {
  const locking = isLockingKind(kind);
  const read = useRead(id ? `plan-page/${kind}/${id}` : null, async () => {
    const result = await api.resource<T>(kind, id!);
    if (!lockBusy(result) && !validate(result, id!)) throw mismatchedRecord;
    return result;
  }, { locking, pollWhileJob: !locking });
  const error = read.error === mismatchedRecord
    ? kind === 'project-plan' ? tx('计划记录与请求不符，请重新读取。') : tx('读不到阶段领取记录。')
    : read.error;
  return { ...read, error, current: !read.loading && !read.stale && !error };
}

function runsAt(read: Resource<StageRuns> | null, id: string) {
  const runs = read?.data;
  if (read?.kind !== 'project-stages' || read.id !== id || runs?.plan_id !== id
    || (runs.continued_prerequisites != null && !Array.isArray(runs.continued_prerequisites))
    || (runs.local_stage_sources != null && !Array.isArray(runs.local_stage_sources))
    || !Array.isArray(runs.stages) || !runs.stages.every((run) => run.plan_id === id && run.stage_run_id)
    || new Set(runs.stages.map((run) => run.stage_id)).size !== runs.stages.length) return null;
  return runs;
}

function matchesRun(detail: Resource<Stage>, run: StageRun, goalId: string): boolean {
  const stage = detail.data;
  return detail.kind === 'stage' && detail.id === run.stage_run_id && stage?.stage_run_id === run.stage_run_id
    && stage.plan_id === run.plan_id && stage.goal_id === goalId && stage.stage_id === run.stage_id
    && stage.mode === run.mode && (stage.scratch_workspace_id ?? null) === (run.scratch_workspace_id ?? null)
    && stage.planning_run_id === run.planning_run_id && stage.execution_baseline === run.execution_baseline;
}

async function prerequisiteRun(
  version: PlanVersion, stageId: string, loadVersion: (id: string) => Promise<PlanVersion | null>,
): Promise<StageRun | undefined> {
  const { plan, stages } = version;
  const current = stages.find((stage) => stage.stage_id === stageId);
  if (current || !plan.source_plan_id || !plan.document) return current;

  const document = plan.document;
  const needed = new Set([stageId]);
  for (const stage of [...document.stages].reverse()) {
    if (needed.has(stage.stage_id)) for (const id of stage.depends_on) needed.add(id);
  }
  const definitions = document.stages.filter((stage) => needed.has(stage.stage_id));

  // An unchanged prerequisite can come from an earlier plan revision. As in the CLI,
  // a newly claimed ancestor or a changed handoff breaks that inheritance.
  let newer = version;
  const seen = new Set([plan.plan_id]);
  while (newer.plan.source_plan_id) {
    if (newer.plan.origin === 'continuation') break;
    if (seen.has(newer.plan.source_plan_id)) break;
    seen.add(newer.plan.source_plan_id);
    if (newer.stages.some((stage) => needed.has(stage.stage_id) && stage.stage_id !== stageId)) break;
    const source = await loadVersion(newer.plan.source_plan_id);
    const previous = source?.plan.document;
    if (!source || !previous || source.plan.status !== 'succeeded' || source.plan.goal.goal_id !== plan.goal.goal_id
      || previous.architecture !== document.architecture
      || JSON.stringify(previous.shared_interfaces) !== JSON.stringify(document.shared_interfaces)) break;
    // Plan documents read from the bridge have canonical key order.
    const earlier = new Map(previous.stages.map((stage) => [stage.stage_id, JSON.stringify(stage)]));
    if (definitions.some((stage) => earlier.get(stage.stage_id) !== JSON.stringify(stage))) break;
    const inherited = source.stages.find((stage) => stage.stage_id === stageId);
    if (inherited) return inherited;
    newer = source;
  }
  return undefined;
}

function usePrerequisiteDelivery(plan: ProjectPlan | null, runs: StageRuns | null) {
  const needed = [...new Set((plan?.document?.stages ?? [])
    .filter((stage) => !runs?.stages.some((run) => run.stage_id === stage.stage_id))
    .flatMap((stage) => stage.depends_on))];
  const coordinates = (stage: StageRun) => [
    stage.stage_id, stage.stage_run_id, stage.mode, stage.scratch_workspace_id, stage.planning_run_id, stage.execution_baseline,
  ];
  const key = plan && runs && needed.length
    ? 'stage-delivery/' + JSON.stringify([
      plan.plan_id, runs.stages.map(coordinates), runs.continued_prerequisites,
      runs.local_stage_sources?.map((stage) => stage && [stage.plan_id, stage.goal_id, ...coordinates(stage)]),
    ]) : null;

  const read = useRead(key, async () => {
    const version = { plan: plan!, stages: runs!.stages };
    const cache = new Map<string, PlanVersion>();
    let held = false;
    const loadVersion = async (id: string): Promise<PlanVersion | null> => {
      if (!cache.has(id)) {
        const [planRead, stagesRead] = await Promise.all([
          api.resource<ProjectPlan>('project-plan', id), api.resource<StageRuns>('project-stages', id),
        ]);
        if (lockBusy(planRead) || lockBusy(stagesRead)) {
          held = true;
          return null;
        }
        const source = planAt(planRead, id);
        const claims = runsAt(stagesRead, id);
        if (!source || !claims) throw new Error(tx('计划记录与请求不符，请重新读取。'));
        cache.set(id, { plan: source, stages: claims.stages });
      }
      return cache.get(id)!;
    };

    const delivery = new Map<string, 'verified' | 'scratch' | 'mismatch'>();
    for (const id of needed) {
      const source = continuedSource(version.plan, runs, id);
      if (source?.carried) {
        delivery.set(id, 'verified');
        continue;
      }
      const run = source?.local ?? await prerequisiteRun(version, id, loadVersion);
      if (held) return { lock_busy: true };
      if (!run) continue;
      if (!jobs.idle) return { lock_busy: true };
      const detail = await api.resource<Stage>('stage', run.stage_run_id);
      if (lockBusy(detail)) return { lock_busy: true };
      const stage = detail?.data;
      if (!stage || !matchesRun(detail, run, source?.local?.goal_id ?? version.plan.goal.goal_id)) delivery.set(id, 'mismatch');
      else if (stage.scratch_workspace_id != null) {
        delivery.set(id, stage.mode === 'delegate' && scratchAcceptance(stage) ? 'verified' : 'scratch');
      } else if (stage.review_satisfied === true) delivery.set(id, 'verified');
    }
    return { key, delivery };
  }, { locking: true });
  return { ...read, data: read.data?.key === key ? read.data?.delivery : null };
}

function ClaimForm({ plan, stage, ws, blocker }: { plan: ProjectPlan; stage: PlanStage; ws: Workspace; blocker: string | null }) {
  const [mode, setMode] = useState<'direct' | 'delegate'>(ws.defaults?.stage_mode ?? 'direct');
  const [baseline, setBaseline] = useState('');
  return (
    <div className="claim">
      <div className="seg small" role="radiogroup" aria-label={tx('阶段模式')}>
        <button type="button" role="radio" aria-checked={mode === 'direct'} className={mode === 'direct' ? 'on' : ''} onClick={() => setMode('direct')}>{tx('直接：拟一张卡并实施')}</button>
        <button type="button" role="radio" aria-checked={mode === 'delegate'} className={mode === 'delegate' ? 'on' : ''} onClick={() => setMode('delegate')}>{tx('分派：拆成子卡')}</button>
      </div>
      <ClaimSettings key={mode} {...{ plan, stage, ws, blocker, mode, baseline, setBaseline }} />
    </div>
  );
}

function ClaimSettings({ plan, stage, ws, blocker, mode, baseline, setBaseline }: {
  plan: ProjectPlan; stage: PlanStage; ws: Workspace; blocker: string | null;
  mode: 'direct' | 'delegate'; baseline: string; setBaseline: (value: string) => void;
}) {
  const [handoff, setHandoff] = useState<HandoffChoice>();
  const [stageScratch, setStageScratch] = useState(false);
  const splitter = requestFrom(ws, mode === 'direct' ? 'stage_lead' : 'top_level_splitter');
  const reviewer = requestFrom(ws, 'review');
  return (
    <>
      <RoleModel request={splitter} label={tx('阶段负责人')} />
      <RoleModel request={reviewer} label={tx('卡片复核')} />
      {mode === 'direct' ? <HandoffPicker value={handoff} onChange={setHandoff} /> : null}
      {mode === 'delegate' ? (
        <label><input type="checkbox" checked={stageScratch} onChange={(e) => setStageScratch(e.target.checked)} /> {tx('只读核查：将产物写入阶段专属的仓外目录')}</label>
      ) : null}
      {stage.depends_on.length ? (
        <>
          <div className="form-row">
            <label>{tx('执行基线（可选）')}
              <input className="field mono" value={baseline} onChange={(e) => setBaseline(e.target.value)} placeholder={tx('提交 SHA 或 Git 引用')} />
            </label>
          </div>
          <span className="action-why">{tx('当前置候选分属不同提交时，可以填写包含所有前置交付的合并提交。')}</span>
        </>
      ) : null}
      <ActionButton action="project.stage.start" primary label={tx('领取这个阶段')} disabled={!!blocker || !splitter || !reviewer}
        reason={blocker ?? tx('请检查 Codex 环境。')}
        args={() => splitter && reviewer ? {
          plan_id: plan.plan_id, stage_id: stage.stage_id, mode,
          ...(mode === 'direct' ? { sol: { model: splitter.model, effort: splitter.effort } } : { topology: 'two-tier', splitter }),
          card_review: reviewer,
          ...(mode === 'delegate' && stageScratch ? { stage_scratch: true } : {}),
          ...(mode === 'direct' ? handoffArgs(handoff) : {}),
          ...(baseline.trim() ? { baseline: baseline.trim() } : {}),
        } : null}
        onDone={(job) => { const id = job.resources?.find((r) => r.kind === 'stage')?.id; if (id) navigate(to('stages', id)); }} />
      {mode === 'direct' ? <p className="stamp">{tx('直接模式的一次作业包含拟卡、复核和实施，可能要好几分钟。')}</p> : null}
    </>
  );
}

function Revise({ plan }: { plan: ProjectPlan }) {
  const initial = useMemo(() => JSON.stringify(plan.document, null, 2), [plan.document]);
  const [text, setText] = useState(initial);
  const [open, setOpen] = useState(false);
  useEffect(() => setText(initial), [initial]);
  let parsed: unknown = null;
  let problem: string | null = null;
  try { parsed = JSON.parse(text); } catch (e) { problem = tx('不是合法的 JSON：{0}', String(e)); }
  const changed = text !== initial;
  if (!open) return <button type="button" className="btn" onClick={() => setOpen(true)}>{tx('修订计划')}</button>;
  return (
    <div className="revise">
      <p className="section-note">{tx('直接改计划文档的 JSON。保存会生成一个新版本，持有者记为你；服务会先校验文档，不合法时不保存。')}</p>
      <textarea className="field mono big" rows={18} value={text} onChange={(e) => setText(e.target.value)} aria-label={tx('计划文档')} spellCheck={false} />
      {problem ? <p className="action-why problem">{problem}</p> : null}
      <div className="form-actions">
        <ActionButton action="project.revise" primary label={tx('保存为新版本')} disabled={!changed || !!problem} reason={problem ? tx('先改成合法的 JSON。') : tx('还没有改动。')}
          args={() => ({ plan_id: plan.plan_id, document: parsed })}
          onDone={(job) => { const id = job.resources?.find((r) => r.kind === 'project-plan')?.id; if (id) navigate(to('plans', id)); }} />
        <button type="button" className="btn quiet" onClick={() => { setText(initial); setOpen(false); }}>{tx('放弃')}</button>
      </div>
    </div>
  );
}

/** `stage` comes from a link that points at one stage (?stage=), for example from the inbox. */
export function PlanPage({ id, stage = null }: { id: string; stage?: string | null }) {
  const archive = useArchiveMode();
  const locate = useLocate(stage);
  const read = usePlanRecord('project-plan', id, planAt);
  const plan = read.data?.data ?? null;
  // A cached parent may be displayed during recovery. Only a fresh parent
  // can start the next read, even when the stage identifiers stay the same.
  const stages = usePlanRecord('project-stages', read.current && plan?.status === 'succeeded' ? id : null, runsAt);
  const runs = stages.data?.data ?? null;
  const deliveries = usePrerequisiteDelivery(plan, stages.current ? runs : null);
  const mismatch = deliveries.data && [...deliveries.data.values()].includes('mismatch')
    && !deliveries.error && !deliveries.stale;
  const project = useResource<Project>('project', plan?.goal.project_id);
  const ws = useWorkspace();
  const versions = (project.data?.data?.plans ?? []).filter((p) => p.goal_id === plan?.goal.goal_id);
  const newer = versions.filter((p) => p.source_plan_id === id);
  return (
    <Page kicker={tx('项目计划 · {0}', shortId(id))} title={plan?.document?.title ?? tx('项目计划')}>
      <ReadFrame read={{ ...read, data: plan }} what={tx('项目计划')}>
        {(p) => (
          <>
            <Section title={tx('版本')}>
              <Facts rows={[
                [tx('状态'), p.status === 'running' ? <Badge tone="live">{tx('生成中')}</Badge> : p.status === 'succeeded' ? <Badge tone="ok">{tx('已生成')}</Badge> : <Badge tone="fail">{tx('失败')}</Badge>],
                [tx('持有者'), p.origin === 'pm' ? tx('你（手改的版本）') : p.origin === 'continuation' ? tx('从另一仓库延续的计划') : <Evidence reportedModel={p.evidence?.reported_model} reportedEffort={p.evidence?.reported_effort} request={p.planner_request} />],
                [tx('生成时间'), timeText(p.finished_at ?? p.started_at)],
                [tx('上一版'), !p.source_plan_id ? tx('没有，这是第一版') : p.origin === 'continuation'
                  ? <code className="task-data">{p.source_plan_id}</code>
                  : <Link href={to('plans', p.source_plan_id)}>{tx('计划')} <code>{shortId(p.source_plan_id)}</code></Link>],
                [tx('之后的版本'), newer.length ? newer.map((n) => <Link key={n.plan_id} href={to('plans', n.plan_id)}>{tx('计划')} <code>{shortId(n.plan_id)}</code> </Link>) : tx('没有')],
                [tx('项目'), <Link href={to('projects', p.goal.project_id)}>{tx('打开项目')}</Link>],
              ]} />
            </Section>
            {!archive && <Link className="btn" href={to('goals', p.goal.goal_id)}>{tx('打开整题工作区')}</Link>}
            {p.status === 'failed' ? <EmptyState compact title={tx('这一版计划没有生成')} body={tx('可以回到项目再生成一次；失败的记录保留在这里。')} action={<Link className="btn" href={to('projects', p.goal.project_id)}>{tx('回到项目')}</Link>} /> : null}
            {read.data?.artifacts.length ? (
              <Section title={tx('规划日志')}>
                <ArtifactLinks artifacts={read.data.artifacts} label={(a) => ({ log: 'plan', index: a.coordinates?.log_index ?? a.key })} />
              </Section>
            ) : null}
            {p.document ? (
              <>
                {p.document.architecture ? <Section title={tx('整体架构')}><pre className="goal-text">{p.document.architecture}</pre></Section> : null}
                <Section title={tx('阶段')} note={tx('领取前会核对每项依赖。Git 阶段需要同一候选的有效测试和审核证据。仓外阶段需要整体验收，单张子卡通过核验还不够。')}>
                  {stage !== null && !p.document.stages.some((s) => s.stage_id === stage) ? (
                    <p className="stale-note">{tx('这一版计划里没有阶段 {0}。', stage)}</p>
                  ) : null}
                  <ReadWarning read={stages} what={tx('阶段列表')} />
                  {/* A different tab may have claimed a stage while this tab
                      waited. Refresh the claims before retrying their details. */}
                  <ReadWarning read={{ ...deliveries, reload: stages.reload }} what={tx('前置阶段的交付')} />
                  {mismatch ? <button type="button" className="btn small quiet" onClick={stages.reload} disabled={deliveries.loading}>{tx('重新读取')}</button> : null}
                  <ol className="stage-list">
                    {p.document.stages.map((s) => {
                      const claimed = runs?.stages.find((stage) => stage.stage_id === s.stage_id);
                      const source = stages.current ? continuedSource(p, runs, s.stage_id) : null;
                      const delivery = deliveries.data;
                      const missing = s.depends_on.filter((dep) => delivery?.get(dep) !== 'verified');
                      const scratch = missing.filter((dep) => delivery?.get(dep) === 'scratch');
                      let blocker: string | null = null;
                      if (stages.error || stages.stale) blocker = tx('读不到阶段领取记录。');
                      else if (!runs || stages.loading) blocker = tx('正在读取阶段领取记录…');
                      else if (s.depends_on.length) {
                        if (deliveries.error || deliveries.stale || missing.some((dep) => delivery?.get(dep) === 'mismatch')) blocker = tx('读不到前置阶段的验证结果。');
                        else if (!delivery || deliveries.loading) blocker = tx('正在核对前置阶段的交付…');
                        else if (missing.length) {
                          const git = missing.filter((dep) => !scratch.includes(dep));
                          blocker = [
                            git.length ? tx('等待前置阶段通过测试和审核：{0}。', joinList(git)) : null,
                            scratch.length ? tx('请先在阶段页确认仓外阶段 {0} 的整体验收。', joinList(scratch)) : null,
                          ].filter(Boolean).join(' ');
                        }
                      }
                      return (
                        <li key={s.stage_id} ref={s.stage_id === stage ? locate : undefined} className={s.stage_id === stage ? 'located' : undefined}
                          aria-current={s.stage_id === stage ? 'location' : undefined}>
                          <div className="stage-row-head"><strong>{s.title}</strong> <code className="stamp">{s.stage_id}</code>
                            {s.depends_on.length ? <span className="stamp">{tx('依赖')} {joinList(s.depends_on)}</span> : null}</div>
                          {s.goal ? <p className="muted">{s.goal}</p> : null}
                          {claimed ? (
                            <p className="row"><Badge tone="ok">{tx('已领取 · {0}', stageModeLabel(claimed))}</Badge>
                              <Link className="btn small" href={to('stages', claimed.stage_run_id)}>{tx('打开阶段')}</Link>
                              {claimed.dispatch_error ? <span className="action-why problem">{claimed.dispatch_error}</span> : null}</p>
                          ) : source ? (
                            <>
                              {source.local ? (
                                <p className="row"><Badge tone="plain">{tx('同仓历史阶段')}</Badge>
                                  <Link className="btn small" href={to('stages', source.local.stage_run_id)}>{tx('打开阶段')}</Link></p>
                              ) : (
                                <p className="row"><Badge tone="ok">{tx('已继承验收')}</Badge>
                                  <code className="task-data">{source.carried.candidate ?? source.carried.scratch}</code></p>
                              )}
                              {!archive && p.status === 'succeeded' && ws.data ? (
                                <details>
                                  <summary>{tx('在当前仓库重新领取')}</summary>
                                  <p className="action-why">{source.local
                                    ? tx('重新领取后，后续阶段将等待本次交付，不再沿用之前的结果。')
                                    : tx('重新领取后，后续阶段将等待本次交付，不再沿用这份验收。')}</p>
                                  <ClaimForm key={p.plan_id} plan={p} stage={s} ws={ws.data} blocker={blocker} />
                                </details>
                              ) : null}
                            </>
                          ) : !archive && p.status === 'succeeded' && ws.data ? (
                            <ClaimForm key={p.plan_id} plan={p} stage={s} ws={ws.data} blocker={blocker} />
                          ) : null}
                        </li>
                      );
                    })}
                  </ol>
                  <EnvironmentHint ws={ws.data} />
                </Section>
                {archive ? null : <Section title={tx('修订')}><Revise plan={p} /></Section>}
                <Section title={tx('完整文档')}><Raw value={p.document} label={tx('计划文档（JSON）')} />{p.markdown ? <details className="raw"><summary>{tx('计划书正文')}</summary><pre>{p.markdown}</pre></details> : null}</Section>
              </>
            ) : null}
          </>
        )}
      </ReadFrame>
    </Page>
  );
}
