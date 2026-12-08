import { useState } from 'react';
import type { WholeTaskOwner } from '../api/types';
import { useWorkspace } from '../api/workspace';
import { ActionButton } from '../components/Action';
import { ModelPicker, requestFrom, type PickerChoice } from '../components/ModelPicker';
import { tx } from '../i18n';
import { Facts, Section } from './common';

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
  const [choice, setChoice] = useState<PickerChoice | null>(ws?.defaults?.sol ?? null);
  const [reviewer, setReviewer] = useState<PickerChoice | null>(ws?.defaults?.card_review ?? null);
  const [askAdvisor, setAskAdvisor] = useState(false);
  const [advisor, setAdvisor] = useState<PickerChoice | null>(null);
  const [minutes, setMinutes] = useState('60');
  const implementation = requestFrom(ws, 'implementation', choice);
  const seat = requestFrom(ws, 'review', reviewer);
  const support = requestFrom(ws, 'advisor', advisor);
  const seconds = Number(minutes) * 60;
  const validBudget = Number.isSafeInteger(Number(minutes)) && Number(minutes) >= 1 && Number.isSafeInteger(seconds);
  const author = owner.implementation;
  const candidate = owner.candidate;
  const checkpoint = owner.checkpoint_candidate ?? candidate;
  const feedback = useCandidateDraft(checkpoint);
  const evidence = useCandidateDraft(candidate);
  const ownerModel = author?.model ?? implementation?.model;
  const review = owner.review?.candidate === candidate ? owner.review : null;
  const publicEvidence = owner.public_evidence?.candidate === candidate ? owner.public_evidence : null;
  const verification = owner.public_verification?.candidate === candidate ? owner.public_verification : null;
  const runArgs = () => ({ goal_id: goalId, ...(!author && implementation ? { implementation } : {}),
    ...(checkpoint ? { candidate: checkpoint } : {}), ...(feedback.text.trim() ? { feedback: feedback.text } : {}) });
  const latest = owner.attempts.at(-1);
  const outcome = review?.outcome === 'approved' ? tx('独审通过') : review?.outcome === 'needs_work' ? tx('需要返工')
    : review ? tx('未核验') : tx('尚未独审');

  return (
    <Section title={tx('整题工作区')} note={tx('负责人从确认的目标开始实施，保存整题候选。独立审核的意见会交回同一负责人。')}>
      <Facts rows={[
        [tx('整题负责人'), author ? <span>{author.model} · {author.effort}</span> : tx('尚未指派')],
        [tx('整题候选提交'), candidate ? <code>{candidate}</code> : tx('尚未交付')],
        [tx('当前候选的公开验证记录'), verification ? <>{verification.status === 'passed' ? tx('公开检查通过') : verification.status === 'failed' ? tx('公开检查失败') : tx('未核验')}
          {verification.commands?.length ? <ul>{verification.commands.map((command) => <li key={command.name}><code>{command.name}</code> · {tx('退出码 {0}', command.exit_code ?? '—')}</li>)}</ul> : null}
          {verification.reason && <p>{verification.reason}</p>}</> : tx('暂无实测记录')],
        [tx('当前候选的独立审核'), outcome],
      ]} />
      {checkpoint && checkpoint !== candidate && <p>{tx('进行中的工作提交')} <code>{checkpoint}</code></p>}
      {publicEvidence && <details className="raw"><summary>{tx('提交给审核者的材料')}</summary><pre>{publicEvidence.text}</pre></details>}
      {latest?.summary && <p>{latest.summary}</p>}
      {!!latest?.support_requests?.length && <><h3 className="sub-head">{tx('负责人请求的支持')}</h3>
        <ul>{latest.support_requests.map((item, index) => <li key={index}>{item}</li>)}</ul></>}
      {review && <>
        <p>{review.seat.model} · {review.summary}</p>
        {!!review.findings.length && <ul aria-label={tx('审核意见')}>{review.findings.map((item, index) => <li key={index}>{item}</li>)}</ul>}
      </>}
      <div className="form-actions">
        {!author && <ModelPicker ws={ws} role="implementation" value={choice} onChange={setChoice} label={tx('整题负责人')} />}
        <ModelPicker ws={ws} role="review" value={reviewer} onChange={setReviewer} exclude={ownerModel} label={tx('独立审核')} />
        <label><input type="checkbox" checked={askAdvisor} onChange={(event) => setAskAdvisor(event.target.checked)} /> {tx('负责人请求协助时调用顾问')}</label>
        {askAdvisor && <ModelPicker ws={ws} role="advisor" value={advisor} onChange={setAdvisor} label={tx('支持顾问')} />}
        <label>{tx('整题限时（分钟）')}<input className="field" type="number" min="1" step="1" value={minutes} onChange={(event) => setMinutes(event.target.value)} /></label>
        {author && <label>{tx('给负责人的补充说明')}
          <textarea className="field" rows={2} value={feedback.text} onChange={(event) => feedback.edit(event.target.value)} />
        </label>}
        <ActionButton action="project.owner.work" primary label={tx('运行整题工作流')}
          disabled={!ownerModel || !seat || seat.model === ownerModel || (askAdvisor && !support) || !validBudget}
          reason={tx('选好负责人、独立审核者和限时。')}
          args={() => ({ ...runArgs(), seat, ...(askAdvisor ? { advisor: support } : {}), timeout: seconds })}
          onDone={(job) => { if (job.exit_code === 0) feedback.clearSubmitted(); }} />
        <ActionButton action="project.owner.run" label={author ? tx('继续整题实施') : tx('开始整题实施')}
          disabled={!author && !implementation} reason={tx('先选好整题负责人。')}
          args={runArgs}
          onDone={(job) => { if (job.exit_code === 0) feedback.clearSubmitted(); }} />
      </div>
      {candidate && <div className="form-actions">
        <label>{tx('提交给审核者的实测记录（可选）')}
          <textarea className="field" rows={2} value={evidence.text} onChange={(event) => evidence.edit(event.target.value)} />
        </label>
        <ActionButton action="project.owner.review" label={tx('审核当前整题候选')}
          disabled={!seat || seat.model === author?.model} reason={tx('选择一位与负责人不同的审核者。')}
          args={() => ({ goal_id: goalId, candidate, seat, ...(evidence.text.trim() ? { feedback: evidence.text } : {}) })}
          onDone={(job) => { if (job.exit_code === 0) evidence.clearSubmitted(); }} />
      </div>}
    </Section>
  );
}
