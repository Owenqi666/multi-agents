import { api } from '../api/client';
import { jobs } from '../api/jobs';
import { lockBusy, useRead } from '../api/reads';
import { commitOf, type IntegrationRecord, type IntegrationRework, type Stage, type StageIntegration } from '../api/types';
import { tx } from '../i18n';

export type TimelineIntegration = Pick<StageIntegration, 'integration_id' | 'candidate' | 'evidence'>;

export function integrationPredecessor({
  integration_id, rebased_from, rework_parent_id, rework,
}: {
  integration_id: string;
  rebased_from?: string | null;
  rework_parent_id?: string | null;
  rework?: IntegrationRework | null;
}): string | null {
  if (rebased_from && rebased_from !== integration_id) return rebased_from;
  // Only older responses omit the direct parent. An explicit null rules it out.
  if (rework_parent_id !== undefined) return rework_parent_id === integration_id ? null : rework_parent_id;
  return rework?.child_id === integration_id && rework.source_id !== integration_id ? rework.source_id : null;
}

function historyEntry(record: IntegrationRecord): TimelineIntegration {
  const sourceRoundId = record.rework?.source_id === record.integration_id
    ? record.rework.request?.review_round_id : null;
  const sourceRound = sourceRoundId ? record.reviews.find((round) => round.round_id === sourceRoundId) : null;
  const test = sourceRound?.test_attempt != null && sourceRound.test_attempt !== record.test?.attempt
    ? record.test_history?.find((attempt) => attempt.attempt === sourceRound.test_attempt) ?? null
    : record.test;
  return {
    integration_id: record.integration_id,
    candidate: commitOf(record.candidate),
    evidence: {
      test,
      // A review can pin an older attempt. Only the latest test was verified here.
      test_evidence_verification: test && test === record.test && record.verification === 'verified'
        ? record.test_evidence_verification : undefined,
      rebased_from: record.rebased_from,
      rework_parent_id: record.rework_parent_id,
      reviews: record.reviews,
      rework: record.rework,
      acceptance: record.acceptance,
    },
  };
}

const NO_HISTORY: TimelineIntegration[] = [];
const invalidHistory = new Error('Incomplete or mismatched integration history');

/** Stage embeds the current integration only. Follow explicit parents using the same
 * locking-read queue as the stage itself. A rework reservation is shared by the lineage. */
export function useIntegrationHistory(stage: Stage | null) {
  const current = stage?.mode === 'delegate' ? stage.integration : null;
  const parent = current && integrationPredecessor({ ...current.evidence, integration_id: current.integration_id });
  const key = parent ? `integration-lineage/${current.integration_id}/${parent}` : null;
  const read = useRead(key, async () => {
    const history: TimelineIntegration[] = [];
    const visited = new Set([current?.integration_id]);
    let id = parent;
    let child = current?.integration_id;
    let rebase = current?.evidence?.rebased_from;
    while (id) {
      if (visited.has(id)) throw invalidHistory;
      if (!jobs.idle) return { lock_busy: true as const };
      const response = await api.resource<IntegrationRecord>('integration', id, { history: 1 });
      if (lockBusy(response)) return { lock_busy: true as const };
      if (response?.kind !== 'integration' || response.id !== id || response.data?.integration_id !== id) throw invalidHistory;
      // A rebase may share a reservation from elsewhere in the lineage. Only a
      // direct rework edge has to point back to the child we just came from.
      const rework = response.data.rework;
      if (rebase !== id && (rework?.source_id !== id || rework.child_id !== child)) throw invalidHistory;
      history.push(historyEntry(response.data));
      visited.add(id);
      child = id;
      rebase = response.data.rebased_from;
      id = integrationPredecessor(response.data);
    }
    return { key, history: history.reverse() };
  }, { locking: true });
  const data = read.data;
  return {
    ...read,
    error: read.error === invalidHistory ? tx('集成历史不完整或与请求不符。') : read.error,
    history: data && 'history' in data && data.key === key ? data.history : NO_HISTORY,
  };
}
