// A ready review can qualify for acceptance even when nobody registered a
// behavioral check. Show the frozen requirements beside the decision either way.
import type { AcceptanceCriterion, AcceptanceEvidence, IntegrationRecord, ReviewRound } from '../api/types';
import { shortId } from '../app/labels';
import { Badge } from '../components/Badge';
import { tx } from '../i18n';

function coverage(gate: AcceptanceEvidence, criterion: AcceptanceCriterion) {
  const rows = gate.rows.filter((r) => r.task_run_id === criterion.task_run_id && r.ordinal === criterion.ordinal);
  const row = rows.length === 1 ? rows[0] : null;
  if (!row || !criterion.task_hash || row.task_hash !== criterion.task_hash || row.text !== criterion.text) return null;
  const measured = row.measured_status ?? row.status;
  const covered = measured === 'passed' && row.status === 'passed' && gate.independently_reviewed === true;
  const badges = <>
    {measured === 'passed' ? <Badge tone="ok">{tx('实测通过')}</Badge>
      : measured === 'failed' ? <Badge tone="fail">{tx('实测失败')}</Badge>
      : <Badge tone="warn">{tx('实测未核验')}</Badge>}
    <Badge tone={covered ? 'ok' : 'warn'}>{covered ? tx('覆盖已核验') : tx('覆盖未核验')}</Badge>
  </>;
  return { covered, badges };
}

export function acceptanceDetails(it: IntegrationRecord, round?: ReviewRound) {
  const criteria = it.acceptance_criteria ?? it.members.flatMap((member) =>
    (member.task_input?.card?.acceptance_criteria ?? []).map((text, index) =>
      ({ text, ordinal: index + 1, task_run_id: member.task_run_id, task_hash: '' })));
  const cards = new Map(it.members.map((member) => [member.task_run_id, member.task_input?.card?.id]));
  // The top-level ledger may describe a newer plan. Only the verified round
  // binds the measurement to this test and to the reviewer who saw it.
  const gate = round?.acceptance_evidence;
  const packet = round?.behavior_evidence;
  const candidate = it.candidate?.commit;
  const current = !!candidate && (!packet || packet.candidate === candidate)
    && (!gate || (gate.plan?.integration_id === it.integration_id && gate.plan.candidate === candidate));
  const bound = current && gate && Array.isArray(gate.rows) ? gate : null;
  // A raw positive packet is not a host verdict. In particular its constituent
  // results can disagree. Do not reimplement the server's validation in React.
  const qualified = it.current_eligible && round?.current_eligible;
  const rows = criteria.map((criterion) => ({ criterion, evidence: bound && coverage(bound, criterion) }));
  // Share the exact row matches with the final prompt. Never infer coverage
  // from eligibility alone or change the server's decision about acceptance.
  const complete = qualified && bound?.passed && rows.length > 0 && rows.every((r) => r.evidence?.covered);
  const question = candidate && it.test
    ? tx('接受候选 {0}（测试 {1}）？', shortId(candidate, 10), it.test.attempt)
    : tx('接受这个集成？');
  const scope = complete ? tx('逐项核验仅针对列出的任务卡条件。请对照原目标、已确认的范围和适用的阶段要求检查遗漏。') : null;
  const confirmation = question + '\n\n' + (scope ?? tx('逐项覆盖尚未完全核验。请先对照原目标检查遗漏。'));
  const checklist = (
    <div role="group" aria-label={tx('验收条件与证据')}>
      <h3 className="sub-head">{tx('验收条件与证据')}</h3>
      {scope && <p className="muted">{scope}</p>}
      {rows.length ? <ul className="plain-list">{rows.map(({ criterion, evidence }) => (
        <li key={`${criterion.task_run_id}/${criterion.ordinal}`} className="row">
          <span className="stamp">{cards.get(criterion.task_run_id) ?? shortId(criterion.task_run_id)} #{criterion.ordinal}</span>
          <span className="task-data">{criterion.text}</span>
          {bound ? evidence?.badges ?? <Badge tone="warn">{tx('覆盖未核验')}</Badge> : null}
        </li>
      ))}</ul> : <p className="muted">{tx('记录中没有逐项验收条件。')}</p>}
      {!round || !current ? <p className="muted">{tx('当前测试与审核的绑定未核验，无法确认逐项覆盖。')}</p>
        : !bound ? <p className="muted">{tx('本轮没有逐项验收证据。请对照原目标检查遗漏。')}</p> : null}
      {bound?.required_probes?.map((probe) => <p key={probe.probe_sha256} className="row">
        <Badge tone={probe.status === 'passed' ? 'ok' : probe.status === 'failed' ? 'fail' : 'warn'}>
          {tx('必需探针 {0} · {1}', shortId(probe.probe_sha256), probe.status === 'passed' ? tx('通过') : probe.status === 'failed' ? tx('失败') : tx('未核验'))}
        </Badge>
      </p>)}
      {round && current ? <p className="row">{!packet ? <span className="muted">{tx('本轮没有附加行为测量。')}</span>
        : packet.passed === false ? <Badge tone="fail">{tx('行为测量失败')}</Badge>
        : packet.passed === true && qualified ? <Badge tone="ok">{tx('行为测量通过')}</Badge>
        : <><Badge tone="warn">{tx('行为测量未核验')}</Badge>
          {packet.passed === true && <span className="muted">{tx('原始记录为通过，当前有效性未确认。')}</span>}</>}</p> : null}
    </div>
  );
  return { checklist, confirmation };
}
