// 阶段: the stage's own weave, its gates, and the work in it. A direct stage shows the stage lead’s
// card, its review and the implementation; a delegate stage shows the split, the leaves,
// the merge and the integration. The stage record takes the repository lock, so during a
// job it keeps the last reading and the weave marks where the running job is.

import { useMemo, useState } from 'react';
import { api } from '../api/client';
import { useJobs } from '../api/jobs';
import { useRead } from '../api/reads';
import type { DelegateStage, DirectStage, HandoffChoice, Leaf, PlanningView, Stage as StageData, Workspace } from '../api/types';
import { useArchiveMode, useWorkspace } from '../api/workspace';
import { nz } from '../api/types';
import { shortId, stageModeLabel } from '../app/labels';
import { Link, navigate, to } from '../app/router';
import { ActionButton } from '../components/Action';
import { handoffArgs, handoffLabel, HandoffEvidence, HandoffPicker } from '../components/HandoffTemplate';
import { Badge } from '../components/Badge';
import { EnvironmentHint, RoleModel, requestFrom } from '../components/RoleModel';
import { ReadFrame, ReadWarning, usePendingRead } from '../components/ReadNote';
import { readTime } from '../components/LogBlock';
import { deriveStory, withRunningJob } from '../stage/derive';
import { scratchAcceptance, scratchLeavesReady } from '../stage/evidence';
import { useIntegrationHistory } from '../stage/integrationLineage';
import { belongsToStage } from '../stage/jobScope';
import { Stage } from '../stage/Stage';
import { TaskPanel } from './TaskPage';
import { PlanningAttempts } from './PlanningAttempts';
import { StageNextNote } from './StageNextNote';
import { Evidence, Facts, Page, Raw, Section, useLocate, useResource, useStageRecord } from './common';
import { tx, joinList, useLang } from '../i18n';

function Gate({ ok, label }: { ok: boolean; label: string }) {
  return <Badge tone={ok ? 'ok' : 'muted'}>{label}{ok ? '' : tx('：还没有')}</Badge>;
}

function ScratchAcceptance({ stage, writable }: { stage: DelegateStage; writable: boolean }) {
  const pending = usePendingRead();
  const hash = scratchAcceptance(stage);
  if (hash) return (
    <Facts rows={[[tx('仓外阶段已验收'), <span className="goal-text">SHA-256 <code>{hash}</code></span>]]} />
  );
  if (stage.scratch_acceptance_problem || stage.scratch_acceptance_sha256 != null || stage.scratch_workspace_id !== stage.stage_run_id) {
    return (
      <div className="stale-note problem">
        {stage.scratch_acceptance_problem === 'review_started' ? (
          <p className="goal-text">{tx('审核目录已存在，尚未验收。请检查已有审核记录，确认审核是否仍在进行、已退回或中断。')} <code>$DATA/scratch-review-{stage.stage_run_id}/</code></p>
        ) : <p>{tx('整阶段验收记录核验失败。请检查保存的记录和产物副本。')}</p>}
        {writable ? <p>{tx('如需返工，请修订计划并在新版本中重新领取该阶段。')}</p> : null}
      </div>
    );
  }
  if (stage.scratch_acceptance_sha256 === undefined) return <p className="muted">{tx('这份记录没有提供整阶段验收状态。')}</p>;
  if (!scratchLeavesReady(stage)) return null;
  return (
    <>
      <p>{tx('仓外阶段尚未验收。')}</p>
      {writable && !pending ? (
        <>
          <p>{tx('在工作台目录中将 $DATA 设为本工作区的数据目录。以下命令可能调用独立审核模型，通过后自动记录验收。')}</p>
          <pre className="goal-text"><code>uv run python -m multi_agent --data-dir "$DATA" project stage review-scratch {stage.stage_run_id}</code></pre>
        </>
      ) : null}
    </>
  );
}

function PlanningBlock({ stage, ws }: { stage: StageData; ws: Workspace | null }) {
  const pending = usePendingRead();
  const archive = useArchiveMode();
  const p = stage.planning;
  const draft = p.attempts.draft[p.attempts.draft.length - 1];
  const review = p.attempts.review[p.attempts.review.length - 1];
  const decision = (review?.runtime?.result as { decision?: string; reason?: string } | undefined);
  const kind = p.next_action?.kind;
  const awaitingDirectImplementation = stage.mode === 'direct' && !stage.dispatch_error && !stage.implementation && p.phase === 'ready';
  const needsResume = !p.attempts.draft.length || kind === 'plan_retry' || awaitingDirectImplementation;
  return (
    <Section title={stage.mode === 'delegate' ? tx('拆分') : tx('拟卡和复核')}
      note={archive || pending ? undefined : <StageNextNote stage={stage} ws={ws} />}>
      <Facts rows={[
        ...(stage.scratch_workspace_id ? [[tx('阶段产物目录'), <code>{stage.scratch_workspace_id}-scratch</code>] as [string, React.ReactNode]] : []),
        [tx('阶段负责人'), draft ? <Evidence reportedModel={draft.runtime?.reported_model} reportedEffort={draft.runtime?.reported_effort} request={draft.request.request} /> : tx('还没开始')],
        ...(stage.mode === 'direct' ? [[tx('卡片复核'), review ? <Evidence reportedModel={review.runtime?.reported_model} reportedEffort={review.runtime?.reported_effort} request={review.request.request} /> : tx('还没开始')] as [string, React.ReactNode],
          [tx('复核结论'), decision?.decision === 'ready' ? <Badge tone="ok">{tx('可以实施')}</Badge> : decision?.decision === 'needs_revision' ? <Badge tone="warn">{tx('要求修改：')}{decision.reason ?? ''}</Badge> : '—'] as [string, React.ReactNode]] : []),
        ...(stage.mode === 'direct' && stage.implementation_template ? [
          [tx('阶段交接选择'), handoffLabel(stage.implementation_template)] as [string, React.ReactNode],
        ] : []),
        [tx('规划状态'), <code>{p.phase}</code>],
      ]} />
      {needsResume ? (
        <ActionButton action="project.stage.resume" label={tx('恢复阶段')} args={() => ({ stage_run_id: stage.stage_run_id, ...(p.attempts.draft.length ? {} : { prepare: true }) })} />
      ) : null}
    </Section>
  );
}

function IntegrateTarget({ stage, ws }: { stage: DirectStage; ws: Workspace | null }) {
  const archive = useArchiveMode();
  const [target, setTarget] = useState(ws?.target_branch ?? '');
  if (archive || !stage.review_satisfied || !stage.task_run_id || stage.implementation?.implementation_attempt == null) return null;
  return (
    <Section title={tx('准备集成')} note={tx('选择目标分支，创建集成候选，再测试、审核和接受。创建或接受集成都不会更新目标分支，请另行在 Git 中合并。')}>
      <div className="form-actions">
        <label>{tx('目标分支')}<select className="field" value={target} onChange={(e) => setTarget(e.target.value)}>
          <option value="">{tx('选择分支')}</option>
          {(ws?.branches ?? []).map((b) => <option key={b.name} value={b.name}>{b.name}</option>)}
        </select></label>
        <ActionButton action="integration.create" primary label={tx('创建集成')} disabled={!target} reason={tx('先选目标分支。')} confirm={tx('每次都会新建一个集成，确定创建？')}
          args={() => ({ task_run_ids: [stage.task_run_id], target })}
          onDone={(job) => { const id = job.resources?.find((r) => r.kind === 'integration')?.id; if (id) navigate(to('integrations', id)); }} />
      </div>
    </Section>
  );
}

function DirectBody({ stage, ws }: { stage: DirectStage; ws: Workspace | null }) {
  return (
    <>
      <PlanningBlock stage={stage} ws={ws} />
      {stage.implementation ? <TaskPanel task={stage.implementation} frozenHandoff={stage.implementation_template ?? 'v1'} /> : (
        <Section title={tx('实施')}><p className="muted">{tx('直接模式里，拟卡和复核通过后由阶段负责人在同一个作业里实施。')}</p></Section>
      )}
      <IntegrateTarget stage={stage} ws={ws} />
    </>
  );
}

function PriorLeafPlan({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const read = useResource<PlanningView>('plan', id, { history: 1 }, { enabled: open });
  return (
    <details className="raw" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>{tx('原规划')} <code>{shortId(id)}</code></summary>
      {open ? (
        <ReadFrame read={{ ...read, data: read.data?.data ?? null }} what={tx('原规划')}>
          {(plan) => <Raw value={plan} label={tx('完整规划记录')} />}
        </ReadFrame>
      ) : null}
    </details>
  );
}

function upstreamChanged(leaf: Leaf, leaves: Leaf[]): boolean {
  if (leaf.planning?.draft_projection?.scratch_dependencies?.some((frozen) => {
    const current = leaves.find((l) => l.card_id === frozen.card_id);
    return current?.scratch_delivery?.verified && (current.planning_run_id !== frozen.planning_run_id
      || current.scratch_delivery.artifacts_hash !== frozen.artifacts_hash);
  })) return true;
  return (leaf.planning?.draft_projection?.dependencies ?? []).some((frozen) => {
    const current = leaves.find((l) => l.card_id === frozen.card_id);
    return current?.candidate_verified && (
      current.planning_run_id !== frozen.planning_run_id || current.task_run_id !== frozen.task_run_id
      || current.implementation_attempt !== frozen.implementation_attempt || current.candidate !== frozen.candidate
    );
  });
}

function LeafRow({ stage, leaf, ws, locate, handoff, chooseHandoff, canBatch }: {
  stage: DelegateStage; leaf: Leaf; ws: Workspace | null; locate?: (el: HTMLElement | null) => void;
  handoff?: HandoffChoice; chooseHandoff: (value?: HandoffChoice) => void; canBatch: boolean;
}) {
  const archive = useArchiveMode();
  const [stop, setStop] = useState(true);
  const planning = nz(leaf.planning);
  const impl = nz(leaf.implementation);
  const executor = planning?.draft_projection?.executor ?? null;
  const last = impl?.attempts[impl.attempts.length - 1];
  const claimed = planning !== null;
  const waiting = leaf.unmet_dependencies.length > 0;
  const scratch = Boolean(stage.scratch_workspace_id);
  const delivery = leaf.scratch_delivery;
  const canRefreeze = claimed && !leaf.task_run_id && !leaf.review_ready && !waiting && upstreamChanged(leaf, stage.leaves);
  const revision = leaf.leaf_revision;
  const canRevise = !waiting && (revision ? revision.can_resume : planning?.phase === 'revision_required');
  const baseline = planning?.card?.baseline_commit;
  const executorRole = stage.topology === 'two-tier' ? 'middle_executor' : 'leaf_executor';
  const req = requestFrom(ws, executorRole);
  const frozenReview = planning?.details?.input?.review_request;
  const reviewer = requestFrom(ws, 'review');
  const budget = planning?.budget?.review ?? (frozenReview ? planning?.budget?.[frozenReview.provider] : undefined);
  const canRetryReview = !leaf.task_run_id && !waiting && !leaf.review_ready && !impl?.attempts.length && planning?.next_action?.kind === 'plan_retry'
    && ['awaiting_review', 'failed', 'cancelled'].includes(planning.phase) && (budget?.remaining ?? 1) > 0;
  return (
    <li className={locate ? 'leaf located' : 'leaf'} ref={locate} aria-current={locate ? 'location' : undefined}>
      <div className="leaf-head">
        <code>{leaf.card_id}</code>
        {claimed ? <Badge tone={leaf.review_ready ? 'ok' : 'muted'}>{leaf.review_ready ? tx('复核通过') : tx('复核中或未通过')}</Badge> : <Badge tone="muted">{tx('未领取')}</Badge>}
        {leaf.candidate_verified ? <Badge tone="ok">{tx('候选已核验')}</Badge> : null}
        {waiting ? <span className="stamp">{tx('等待')} {joinList(leaf.unmet_dependencies)}</span> : null}
        {typeof baseline === 'string' ? <span className="stamp">{tx('基线')} <code>{shortId(baseline)}</code></span> : null}
        {leaf.task_run_id ? <Link href={to('tasks', leaf.task_run_id)}>{tx('实施详情')}</Link> : null}
      </div>
      {leaf.blocked_reason ? <p className="muted">{leaf.blocked_reason}</p> : null}
      {leaf.scratch_delivery_unavailable ? <p className="stale-note">{tx('原始产物无法重新核验。请查看整阶段验收记录。')}</p> : null}
      {delivery ? <div>
        <p>{delivery.verified ? tx('仓外产物已核验') : tx('仓外产物状态')} · <code>{delivery.status}</code></p>
        <p><code>{delivery.root}</code></p>
        {delivery.artifacts.map((file) => <p key={file.path}><code>{file.path}</code> · {file.bytes} B · <code>{file.sha256}</code></p>)}
      </div> : null}
      {revision ? <p className="muted"><Link href={to('task-plans', revision.split_run_id)}>{tx('查看修订记录')}</Link>{revision.blocked_reason && <> · {revision.blocked_reason}</>}</p> : null}
      {executor ? <p className="row"><span className="stamp">{tx('执行者')}</span>{last ? <Evidence reportedModel={last.runtime?.reported_model} reportedEffort={last.runtime?.reported_effort} request={executor} /> : <span>{tx('请求 {0} · {1}', executor.model, executor.effort)}</span>}</p> : null}
      {last ? <HandoffEvidence request={last.request} /> : null}
      {planning ? <PlanningAttempts label={tx('卡片复核')} attempts={planning.attempts.review} request={frozenReview} /> : null}
      {archive || stage.leaf_dispatch_blocked || leaf.scratch_delivery_unavailable ? null : <div className={claimed ? 'form-actions' : 'leaf-claim-fields'}>
        {!claimed ? (
          <>
            <RoleModel request={req} label={tx('执行者')} />
            <RoleModel request={reviewer} label={tx('子卡复核')} />
            <label className="check"><input type="checkbox" checked={stop} onChange={(e) => setStop(e.target.checked)} /> {tx('复核后先停下，不马上实施')}</label>
            {!stop && !scratch ? <HandoffPicker value={handoff} onChange={chooseHandoff} /> : null}
            <ActionButton action="project.stage.leaf" label={tx('领取子卡')} disabled={!req || waiting || !reviewer}
              reason={waiting ? tx('依赖的子卡还没完成。') : tx('请检查 Codex 环境。')}
              args={() => ({
                stage_run_id: stage.stage_run_id, card_id: leaf.card_id, implementation: req,
                card_review: reviewer, ...(stop ? { review_only: true } : handoffArgs(handoff)),
              })} />
          </>
        ) : canRefreeze ? (
          <ActionButton action="project.stage.leaf" primary label={tx('重新冻结并复核')}
            args={() => ({ stage_run_id: stage.stage_run_id, card_id: leaf.card_id, refreeze: true, review_only: true })} />
        ) : canRevise ? (
          <ActionButton action="project.stage.leaf" label={revision ? tx('继续本次修订') : tx('按审卡意见修订')}
            args={() => ({ stage_run_id: stage.stage_run_id, card_id: leaf.card_id, revise: true, review_only: true })} />
        ) : canRetryReview ? (
          <ActionButton action="project.stage.leaf" label={tx('重试卡片复核')}
            args={() => ({ stage_run_id: stage.stage_run_id, card_id: leaf.card_id, review_only: true })} />
        ) : scratch && leaf.review_ready && !waiting && !delivery ? (
          <ActionButton action="project.stage.leaf" primary label={tx('生成仓外产物')}
            args={() => ({ stage_run_id: stage.stage_run_id, card_id: leaf.card_id })} />
        ) : !scratch && leaf.review_ready && !waiting && planning && !impl?.attempts.length ? (
          <>
            <HandoffPicker value={handoff} onChange={chooseHandoff} inherit={canBatch} />
            <ActionButton action="task.run" primary label={tx('实施')} args={() => ({ planning_run_id: planning.planning_run_id, ...handoffArgs(handoff) })} />
          </>
        ) : leaf.review_ready && !waiting && impl && impl.next_action?.kind === 'run' && impl.attempts.length ? (
          <ActionButton action="task.retry" label={tx('重试实施')} args={() => ({ planning_run_id: impl.planning_run_id })} />
        ) : null}
      </div>}
      {(leaf.prior_planning_run_ids ?? []).map((id) => <PriorLeafPlan key={id} id={id} />)}
    </li>
  );
}

function DelegateBody({ stage, ws, card }: { stage: DelegateStage; ws: Workspace | null; card: string | null }) {
  const locate = useLocate(card);
  const archive = useArchiveMode();
  const [choices, setChoices] = useState<Partial<Record<string, HandoffChoice>>>({});
  const [batchChoice, setBatchChoice] = useState<HandoffChoice>();
  const ready = stage.scratch_workspace_id ? [] : stage.leaves.filter((l) => nz(l.planning) && l.review_ready && !nz(l.implementation)?.attempts.length && !l.unmet_dependencies.length);
  const readyIds = ready.map((leaf) => leaf.planning!.planning_run_id);
  const overrides = Object.fromEntries(readyIds.filter((id) => choices[id]).map((id) => [id, choices[id]]));
  const integration = stage.integration;
  return (
    <>
      <PlanningBlock stage={stage} ws={ws} />
      <Section title={tx('子卡')} note={tx('每张子卡单独复核。互不依赖的子卡可以并行实施。')}>
        {!archive && !stage.leaf_dispatch_blocked && stage.leaves.some((leaf) => !nz(leaf.planning)) ? <EnvironmentHint ws={ws} /> : null}
        {stage.leaf_dispatch_blocked ? <p className="action-why">{tx('原阶段的执行设置不兼容。请重新创建分派阶段。')}</p> : null}
        {card !== null && stage.leaves.length && !stage.leaves.some((l) => l.card_id === card) ? <p className="stale-note">{tx('这个阶段里没有子卡 {0}。', card)}</p> : null}
        {stage.leaves.length ? <ul className="leaf-list">{stage.leaves.map((l) => {
          const key = l.planning_run_id ?? l.card_id;
          return <LeafRow key={key} stage={stage} leaf={l} ws={ws} locate={l.card_id === card ? locate : undefined}
            handoff={choices[key]} chooseHandoff={(value) => setChoices((current) => ({ ...current, [key]: value }))} canBatch={ready.length >= 2} />;
        })}</ul> : <p className="muted">{tx('拆分核验通过后才会列出子卡。')}</p>}
        {ready.length >= 2 && !archive && !stage.leaf_dispatch_blocked ? (
          <div className="form-actions">
            <HandoffPicker value={batchChoice} onChange={setBatchChoice} batch />
            <ActionButton action="task.run_batch" label={tx('并行实施 {0} 张子卡', ready.length)} args={() => ({
              planning_run_ids: readyIds, ...handoffArgs(batchChoice), ...(Object.keys(overrides).length ? { implementation_templates: overrides } : {}),
            })} />
          </div>
        ) : null}
      </Section>
      {!stage.scratch_workspace_id && <Section title={tx('合并')} note={tx('合并子卡会创建集成候选。若 multi-agent/stages/ 下的阶段分支不存在，工作台会从基线创建它。接受后仍需另行在 Git 中合并。')}>
        {integration ? (
          <p className="row"><Link className="btn" href={to('integrations', integration.integration_id)}>{tx('打开集成')}</Link>
            <Gate ok={integration.tests_passed} label={tx('测试通过')} /><Gate ok={integration.review_satisfied} label={tx('审核通过')} />
            {integration.evidence?.acceptance ? <Badge tone="ok">{tx('已接受')}</Badge> : null}</p>
        ) : (
          <ActionButton action="project.stage.integrate" primary label={tx('合并子卡')} disabled={!stage.can_integrate} reason={tx('还有子卡的候选没有核验通过。')}
            args={() => ({ stage_run_id: stage.stage_run_id })}
            onDone={(job) => { const id = job.resources?.find((r) => r.kind === 'integration')?.id; if (id) navigate(to('integrations', id)); }} />
        )}
      </Section>}
    </>
  );
}

/** `card` comes from a link that points at one delegated card (?card=), for example from the inbox. */
export function StagePage({ id, card = null }: { id: string; card?: string | null }) {
  const read = useStageRecord(id);
  const ws = useWorkspace();
  const { active } = useJobs();
  const stage = read.data;
  const lineage = useIntegrationHistory(stage);
  const integrationHistory = lineage.history;
  const runs = useRead('runs', () => api.runs(), { locking: false, pollWhileJob: true, enabled: active !== null });
  const ownJob = active && belongsToStage(active, id, stage, integrationHistory, runs.data?.items ?? []) ? active : null;
  const lang = useLang();
  const story = useMemo(() => withRunningJob(deriveStory({ stage, integrationHistory }), ownJob), [stage, integrationHistory, ownJob, lang]);
  return (
    <Page kicker={tx('阶段 · {0}', shortId(id))} title={stage ? tx('阶段 {0}', stage.stage_id) : tx('阶段')} aside={stage ? <Link className="btn small" href={to('plans', stage.plan_id)}>{tx('项目计划')}</Link> : null}>
      <ReadWarning read={lineage} what={tx('集成历史')} showLoading />
      {story.beats.length ? (
        <div className="stage-weave">
          <Stage key={id} story={story} kind="weave" handle="stage" autoplay={false} keys={false}
            foot={read.stale && !read.error && read.readAt ? (active ? tx('作业运行中，停在 {0} 读到的状态', readTime(read.readAt)) : tx('这是 {0} 读到的，之后没有读到新的', readTime(read.readAt))) : undefined} />
        </div>
      ) : null}
      <ReadFrame read={read} what={tx('阶段')}>
        {(s) => (
          <>
            <Section title={tx('门槛')} note={s.scratch_workspace_id
              ? tx('核查阶段只读冻结源码。子卡核验只确认各自产物。后续阶段依赖的是通过整体验收的仓外副本。')
              : s.mode === 'direct' ? tx('同一候选的测试和审核证据有效时，后续阶段可以使用该候选。')
              : tx('当前集成通过测试和审核后可供后续阶段使用。目标分支移动后，只有与候选、测试和审核一致的原接受收据才可能继续证明已固定的依赖。')}>
              <p className="row">
                <Badge tone="plain">{stageModeLabel(s)}</Badge>
                {s.mode === 'delegate' ? <Gate ok={s.split_verified} label={tx('拆分已核验')} /> : null}
                {s.mode === 'delegate' && s.scratch_workspace_id
                  ? <Gate ok={scratchLeavesReady(s)} label={tx('仓外产物已核验')} />
                  : <><Gate ok={s.candidate_verified} label={tx('候选已核验')} />
                    <Gate ok={s.tests_passed} label={tx('测试通过')} />
                    <Gate ok={s.review_satisfied} label={tx('审核通过')} /></>}
              </p>
              {s.mode === 'delegate' && s.scratch_workspace_id ? (
                <ScratchAcceptance stage={s} writable={ws.data?.read_only === false && !ws.loading && !ws.stale && !ws.error} />
              ) : null}
              {s.dispatch_error ? <p className="action-why problem">{s.dispatch_error}</p> : null}
            </Section>
            {s.mode === 'direct' ? <DirectBody stage={s} ws={ws.data} /> : <DelegateBody key={s.stage_run_id} stage={s} ws={ws.data} card={card} />}
          </>
        )}
      </ReadFrame>
    </Page>
  );
}
