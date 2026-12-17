import { useState } from 'react';
import type { WholeTaskOwner } from '../api/types';
import { useWorkspace } from '../api/workspace';
import { ActionButton } from '../components/Action';
import { Badge } from '../components/Badge';
import { EnvironmentHint, RoleModel, requestFrom } from '../components/RoleModel';
import { tx } from '../i18n';
import { Evidence, Facts, Section } from './common';

// The host only requires registered plans. A rejected proposal can leave an
// unverified receipt with an explicitly empty plan_statuses map.
function additionalChecks(review: WholeTaskOwner['review']) {
  if (!review) return 'unknown';
  const selected = review.selected_public_tests;
  if (!selected) return 'none';
  if (selected.candidate !== review.candidate) return 'unknown';
  const plans = selected.plan_statuses;
  const statuses = Object.values(plans ?? {});
  if (selected.status === 'failed' || statuses.includes('failed')) return 'failed';
  if (!statuses.length) return plans && selected.status === 'unverified' ? 'none' : 'unknown';
  return selected.status === 'passed' && statuses.every((s) => s === 'passed') ? 'passed' : 'unknown';
}

function OwnerEvidence({ owner }: { owner: WholeTaskOwner }) {
  const { implementation: author, candidate } = owner;
  const review = candidate && owner.review?.candidate === candidate ? owner.review : null;
  const verification = candidate && owner.public_verification?.candidate === candidate ? owner.public_verification : null;
  const current = owner.independently_reviewed === true && owner.delivery_verified === true;
  const outcome = review?.outcome === 'approved' ? tx('独审通过') : review?.outcome === 'needs_work' ? tx('需要返工')
    : review ? tx('未核验') : tx('尚未独审');
  const checks = additionalChecks(review);
  const complete = owner.workflow_outcome === 'checks_and_review_passed' && owner.status === 'approved'
    && current && !owner.failure_category
    && review?.outcome === 'approved' && verification?.status === 'passed'
    && (checks === 'none' || checks === 'passed');
  // Owner readbacks contain the requested roles, not the runtime reports.
  return (
    <Facts rows={[
      [tx('整题负责人'), author ? <Evidence request={author} reportedModel={null} reportedEffort={null} /> : tx('尚未指派')],
      [tx('整题候选提交'), candidate ? <code>{candidate}</code> : tx('尚未交付')],
      [tx('当前候选的公开验证记录'), verification ? <>{verification.status === 'passed' ? tx('公开检查通过') : verification.status === 'failed' ? tx('公开检查失败') : tx('未核验')}
        {verification.commands?.length ? <ul>{verification.commands.map((command) => <li key={command.name}><code>{command.name}</code> · {tx('退出码 {0}', command.exit_code ?? '—')}</li>)}</ul> : null}
        {verification.reason && <p>{verification.reason}</p>}</> : tx('暂无实测记录')],
      [tx('当前候选的补充检查'), !review ? tx('暂无实测记录')
        : !current && checks === 'failed' ? tx('历史记录 · 补充检查失败')
        : !current ? tx('补充检查未核验')
        : checks === 'none' ? tx('本轮没有登记补充检查')
        : checks === 'failed' ? <Badge tone="fail">{tx('补充检查失败')}</Badge>
        : checks === 'passed' ? <Badge tone="ok">{tx('补充检查通过')}</Badge>
        : <Badge tone="warn">{tx('补充检查未核验')}</Badge>],
      [tx('当前候选的独立审核'), review ? <>
        <span>{current ? outcome : tx('历史意见 · {0}', outcome)}</span>
        <Evidence request={review.seat} reportedModel={null} reportedEffort={null} />
      </> : outcome],
      [tx('整题工作流'), complete ? <Badge tone="ok">{tx('检查和独审均通过')}</Badge>
        : owner.status === 'not_started' ? tx('未开始')
        : owner.workflow_outcome === 'open' ? <Badge tone="warn">{tx('整题仍待处理')}</Badge>
        : <Badge tone="muted">{tx('整题结果未核验')}</Badge>],
    ]} />
  );
}

function useCandidateDraft(sha: string | null) {
  const [draft, setDraft] = useState<{ sha: string | null; text: string } | null>(null);
  const text = draft?.sha === sha ? draft.text : '';
  return {
    text,
    edit: (value: string) => setDraft({ sha, text: value }),
    clearSubmitted: () => setDraft((current) => current?.sha === sha && current.text === text ? null : current),
  };
}

export function WholeTaskOwnerPanel({ goalId, owner }: { goalId: string; owner: WholeTaskOwner }) {
  const { data: ws } = useWorkspace();
  const [askAdvisor, setAskAdvisor] = useState(false);
  const [minutes, setMinutes] = useState('60');
  const implementation = requestFrom(ws, 'implementation');
  const seat = requestFrom(ws, 'review');
  const support = requestFrom(ws, 'advisor');
  const seconds = Number(minutes) * 60;
  const validBudget = Number.isSafeInteger(Number(minutes)) && Number(minutes) >= 1 && Number.isSafeInteger(seconds);
  const author = owner.implementation;
  const candidate = owner.candidate;
  const checkpoint = owner.checkpoint_candidate ?? candidate;
  const feedback = useCandidateDraft(checkpoint);
  const evidence = useCandidateDraft(candidate);
  const incompatible = author && implementation && (author.provider !== implementation.provider
    || author.model !== implementation.model || author.effort !== implementation.effort);
  const cleanup = owner.failure_category === 'cleanup_incomplete';
  const blocked = cleanup ? tx('请先核对保留的工作区和进程状态。')
    : incompatible ? tx('原负责人使用旧模型配置。请重新提出目标。') : null;
  const review = owner.review?.candidate === candidate ? owner.review : null;
  const publicEvidence = owner.public_evidence?.candidate === candidate ? owner.public_evidence : null;
  const runArgs = () => ({ goal_id: goalId, ...(!author && implementation ? { implementation } : {}),
    ...(checkpoint ? { candidate: checkpoint } : {}), ...(feedback.text.trim() ? { feedback: feedback.text } : {}) });
  const latest = owner.attempts.at(-1);

  return (
    <Section title={tx('整题工作区')} note={tx('负责人从确认的目标开始实施，保存整题候选。独立审核的意见会交回同一负责人。')}>
      <OwnerEvidence owner={owner} />
      {cleanup ? <p className="stale-note problem">{tx('停止或清理尚未确认')}</p>
        : owner.failure_category === 'timeout' ? <p className="stale-note problem">{tx('整题操作超时')}</p>
        : owner.failure_category === 'cancelled' ? <p className="stale-note">{tx('已取消')}</p>
        : owner.workflow_note && <p className="stale-note task-data">{owner.workflow_note}</p>}
      {checkpoint && checkpoint !== candidate && <p>{tx('进行中的工作提交')} <code>{checkpoint}</code></p>}
      {publicEvidence && <details className="raw"><summary>{tx('提交给审核者的材料')}</summary><pre>{publicEvidence.text}</pre></details>}
      {latest?.summary && <p>{latest.summary}</p>}
      {!!latest?.support_requests?.length && <><h3 className="sub-head">{tx('负责人请求的支持')}</h3>
        <ul>{latest.support_requests.map((item, index) => <li key={index}>{item}</li>)}</ul></>}
      {review && <>
        <p>{review.summary}</p>
        {!!review.findings.length && <ul aria-label={tx('审核意见')}>{review.findings.map((item, index) => <li key={index}>{item}</li>)}</ul>}
      </>}
      <EnvironmentHint ws={ws} />
      <div className="form-actions">
        {!author && <RoleModel request={implementation} label={tx('整题负责人')} />}
        <RoleModel request={seat} label={tx('独立审核')} />
        <label><input type="checkbox" checked={askAdvisor} onChange={(event) => setAskAdvisor(event.target.checked)} /> {tx('负责人请求协助时调用顾问')}</label>
        {askAdvisor && <RoleModel request={support} label={tx('支持顾问')} />}
        <label>{tx('整题限时（分钟）')}<input className="field" type="number" min="1" step="1" value={minutes} onChange={(event) => setMinutes(event.target.value)} /></label>
        {author && <label>{tx('给负责人的补充说明')}
          <textarea className="field" rows={2} value={feedback.text} onChange={(event) => feedback.edit(event.target.value)} />
        </label>}
        <ActionButton action="project.owner.work" primary label={tx('运行整题工作流')}
          disabled={!implementation || !!blocked || !seat || (askAdvisor && !support) || !validBudget}
          reason={blocked ?? tx('请检查 Codex 环境，并填写有效的整题限时。')}
          args={() => ({ ...runArgs(), seat, ...(askAdvisor ? { advisor: support } : {}), timeout: seconds })}
          onDone={(job) => { if (job.exit_code === 0) feedback.clearSubmitted(); }} />
        <ActionButton action="project.owner.run" label={author ? tx('继续整题实施') : tx('开始整题实施')}
          disabled={!implementation || !!blocked} reason={blocked ?? tx('请检查 Codex 环境。')}
          args={runArgs}
          onDone={(job) => { if (job.exit_code === 0) feedback.clearSubmitted(); }} />
      </div>
      {candidate && <div className="form-actions">
        <label>{tx('提交给审核者的实测记录（可选）')}
          <textarea className="field" rows={2} value={evidence.text} onChange={(event) => evidence.edit(event.target.value)} />
        </label>
        <ActionButton action="project.owner.review" label={tx('审核当前整题候选')}
          disabled={cleanup || !seat} reason={cleanup ? blocked : tx('请检查 Codex 环境。')}
          args={() => ({ goal_id: goalId, candidate, seat, ...(evidence.text.trim() ? { feedback: evidence.text } : {}) })}
          onDone={(job) => { if (job.exit_code === 0) evidence.clearSubmitted(); }} />
      </div>}
    </Section>
  );
}
