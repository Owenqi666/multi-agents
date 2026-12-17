// 首页：the weave stage, read from the run state of the most recent stage (or, before any
// stage, the most recent project), and next to it everything in the repository that waits
// for the user. Read-only: nothing here submits a job.

import { useMemo } from 'react';
import { api, demoScenario } from '../api/client';
import { useJobs } from '../api/jobs';
import { useRead } from '../api/reads';
import { UnrecordedRead } from '../api/transport';
import { useSharedWorkspace } from '../api/workspace';
import type { Consultation, Goal, ProjectPlan, RunItem } from '../api/types';
import { actionLabel, KIND_LABEL, timeText } from '../app/labels';
import { Link, to } from '../app/router';
import { EmptyState } from '../components/EmptyState';
import { readTime } from '../components/LogBlock';
import { ReadWarning } from '../components/ReadNote';
import { deriveStory, withRunningJob } from '../stage/derive';
import { useIntegrationHistory } from '../stage/integrationLineage';
import { belongsToProjectTimeline, belongsToStage } from '../stage/jobScope';
import { Stage } from '../stage/Stage';
import { AttentionPanel, useAttention } from './Attention';
import { RecordedSteps } from './RecordedDemo';
import { StageNextNote } from './StageNextNote';
import { RecordLink, useResource, useStageRecord } from './common';
import { tx, pair, useLang } from '../i18n';

const HOME_KINDS = ['stage', 'project-plan', 'goal', 'consultation'];

function latestSubject(items: RunItem[]): RunItem | null {
  return items.filter((i) => HOME_KINDS.includes(i.kind)).sort((a, b) =>
    b.updated_at.localeCompare(a.updated_at) || HOME_KINDS.indexOf(a.kind) - HOME_KINDS.indexOf(b.kind)
  )[0] ?? null;
}

export function HomePage() {
  const { active, ready } = useJobs();
  const runs = useRead<{ items: RunItem[] }>('runs', () => api.runs(), { locking: false, pollWhileJob: true });
  const attention = useAttention();
  const items = runs.data?.items ?? [];
  const subject = latestSubject(items);
  const stageId = subject?.kind === 'stage' ? subject.id : null;

  const ws = useSharedWorkspace();
  const stage = useStageRecord(stageId);
  const stageData = stage.data;
  const lineage = useIntegrationHistory(stageData);
  const integrationHistory = lineage.history;
  const planId = stageData?.plan_id ?? (stageId ? subject?.parent_id : null) ?? (subject?.kind === 'project-plan' ? subject.id : null);
  const plan = useResource<ProjectPlan>('project-plan', planId);
  const planData = plan.data?.id === planId ? plan.data.data : null;
  const planRun = items.find((item) => item.kind === 'project-plan' && item.id === planId);
  const goalId = planData?.goal.goal_id ?? stageData?.goal_id ?? planRun?.parent_id ?? (subject?.kind === 'goal' ? subject.id : null);
  const confirmed = useResource<Goal>('goal', goalId, undefined, { enabled: !planId });
  const goal = planData?.goal ?? (confirmed.data?.id === goalId ? confirmed.data.data : null);
  const consultationId = goal?.consultation?.consultation_id ?? (subject?.kind === 'consultation' ? subject.id : null);
  const consultation = useResource<Consultation>('consultation', consultationId);
  const consultationData = consultation.data?.id === consultationId ? consultation.data.data : null;
  const goalRun = items.find((item) => item.kind === 'goal' && item.id === goalId);
  const projectId = goal?.project_id ?? goalRun?.parent_id ?? consultationData?.project_id
    ?? (subject?.kind === 'consultation' ? subject.parent_id : null);
  const stageAction = active && /^(project\.stage\.|task\.|integration\.)/.test(active.action);
  const firstStage = planId && !stageId && active?.action === 'project.stage.start' && active.args?.plan_id === planId;
  const storyJob = active && (
    stageAction
      ? firstStage || (stageId && belongsToStage(active, stageId, stageData, integrationHistory, items))
      : belongsToProjectTimeline(active, { projectId, goalId, planId, consultationId, empty: runs.data !== null && subject === null })
  ) ? active : null;

  const lang = useLang();
  const story = useMemo(() => withRunningJob(deriveStory({
    consultation: consultationData,
    goal,
    plan: planData,
    stage: stageData,
    integrationHistory,
  }), storyJob), [consultationData, goal, planData, stageData, integrationHistory, storyJob, lang]);

  if (import.meta.env.DEV && demoScenario() && !runs.data && runs.error instanceof UnrecordedRead) {
    return (
      <div className="home">
        <RecordedSteps />
        <AttentionPanel attention={attention} />
      </div>
    );
  }

  if (runs.data && !runs.error && !items.length && !active) {
    const showAttention = attention.rows.length > 0 || attention.partial || Boolean(attention.error);
    // Reopening the page can supply two cached empty lists before either read returns.
    const empty = !runs.loading && !runs.stale && !showAttention && !attention.loading && !attention.unavailable;
    return (
      <div className="home">
        <EmptyState title={empty ? tx('还没有项目') : tx('新建项目')} body={tx('写下想做成的事。顾问会先读它，帮你写成可以确认的目标；之后规划、实施和审核都会画在这里。')} action={<Link className="btn primary" href="/new">{tx('提出目标')}</Link>} />
        {/* Records made from the command line can wait for the user before the workbench lists any run. */}
        {/* A partial or failed reading is said too: an empty screen must not read as "nothing waits". */}
        {showAttention ? <AttentionPanel attention={attention} /> : null}
      </div>
    );
  }

  const current = !runs.loading && !runs.stale && !runs.error && !stage.loading && !stage.stale && !stage.error;
  const loading = (!runs.data && !runs.error) || (!ready && !!stageId)
    || stage.loading || plan.loading || confirmed.loading || consultation.loading;
  return (
    <div className="home">
      <ReadWarning read={runs} what={tx('最近的记录')} />
      <ReadWarning read={stage} what={tx('阶段')} showLoading={!!story.beats.length} />
      <ReadWarning read={lineage} what={tx('集成历史')} showLoading />
      <ReadWarning read={plan} what={tx('项目计划')} />
      <ReadWarning read={confirmed} what={tx('目标')} />
      <ReadWarning read={consultation} what={tx('需求咨询')} />
      {story.beats.length ? (
        <Stage key={subject?.id} story={story} kind="weave" handle="stage" autoplay={false}
          foot={stage.stale && !stage.error && stage.readAt ? (active ? tx('作业运行中，阶段停在 {0} 读到的状态', readTime(stage.readAt)) : tx('这是 {0} 读到的，之后没有读到新的', readTime(stage.readAt))) : tx('泳道和颜色跟着席位；模型名只用运行时报告值')} />
      ) : loading ? (
        <p className="loading">{tx('正在读取运行状态…')}</p>
      ) : null}
      <AttentionPanel attention={attention} />
      <div className="home-below">
        <section className="home-card">
          <h2>{tx('接下来')}</h2>
          {active ? (
            <p>{tx('作业「{0}」正在进行。', actionLabel(active.action))}<Link href={to('jobs', active.job_id)}>{tx('查看作业')}</Link></p>
          ) : stageId ? (
            <>
              <p><StageNextNote home stage={current ? stageData : null} ws={ws} /></p>
              <Link className="btn" href={to('stages', stageId)}>{tx('打开阶段')}</Link>
            </>
          ) : planId ? (
            <Link className="btn" href={to('plans', planId)}>{tx('打开项目计划')}</Link>
          ) : goal ? (
            <>
              <pre className="goal-text">{goal.confirmed_goal}</pre>
              <Link className="btn" href={to('projects', goal.project_id)}>{tx('前往项目生成计划')}</Link>
            </>
          ) : consultationId ? (
            <Link className="btn" href={to('consultations', consultationId)}>{tx('打开需求咨询')}</Link>
          ) : null}
        </section>
        <section className="home-card">
          <h2>{tx('最近的记录')}</h2>
          <ul className="plain-list">
            {items.slice().sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 8).map((i) => (
              <li key={`${i.kind}/${i.id}`}><RecordLink kind={i.kind} id={i.id} label={pair(KIND_LABEL[i.kind] ?? i.kind, i.label)} /> <span className="stamp">{timeText(i.updated_at)}</span></li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}
