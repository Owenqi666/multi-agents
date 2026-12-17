import { describe, expect, it } from 'vitest';
import type { StageIntegration } from '../api/types';
import { collabHistory, collabStage, delegateStage, directStage, consultation, goal, plan } from '../fixtures/specimen';
import { tiersFor } from './weave';
import { deriveStory, runningBeat, withRunningJob } from './derive';

describe('deriveStory', () => {
  const direct = deriveStory({ consultation, goal, plan, stage: directStage });

  it('draws the direct stage with one rework loop back to testing', () => {
    expect(direct.beats.map((b) => b.title)).toEqual([
      '需求顾问', '需求顾问', '确认目标', '项目计划', '领取阶段', '拟卡', '卡片复核', '实施',
      '测试', '代码审核', '返工', '复测', '复审',
    ]);
    expect(direct.loops).toEqual([{ from: 8, to: 10, label: '返工后回到测试' }]);
  });

  it('splits dual review into two blind branches', () => {
    const review = direct.beats[9]!;
    expect(review.fork).toBe('blind');
    expect(review.holders.map((h) => h.key)).toEqual(['reviewer-1', 'reviewer-2']);
  });

  it('shows only reported models and marks a missing report 未确认', () => {
    const [opus, astra] = direct.beats[9]!.holders;
    expect(opus!.name).toBe('Opus');
    expect(opus!.sub).toBe('high');
    expect(astra!.name).toBe('未确认');
    expect(astra!.reportedModel).toBeNull();
    expect(astra!.requestedModel).toBe('gpt-6.2-astra');
    expect(astra!.sub).toBe('请求 Astra');
  });

  it('keeps a single seat on one line and draws no loop without rework', () => {
    const delegate = deriveStory({ stage: delegateStage });
    expect(delegate.beats.map((b) => b.title)).toEqual(['领取阶段', '拆分', '卡片复核', '实施', '合并', '测试', '代码审核', '接受']);
    expect(delegate.beats[6]!.fork).toBeNull();
    expect(delegate.beats[6]!.holders).toHaveLength(1);
    expect(delegate.beats[3]!.fork).toBe('parallel');
    expect(delegate.beats[3]!.holders.map((h) => h.name)).toEqual(['Terra', 'Sonnet']);
    expect(delegate.loops).toEqual([]);
  });

  it('shows the requested splitter during delegation and the frozen topology on read-back', () => {
    const splitter = { provider: 'claude', model: 'claude-fable-5-2', effort: 'high' };
    const request = { action: 'project.stage.start', args: { mode: 'delegate', topology: 'two-tier', splitter } };
    const job = runningBeat(request);
    const running = withRunningJob(deriveStory({}), request);
    expect(tiersFor(running).map((tier) => tier.label)).toEqual(['顶层拆卡', '中层实施']);
    expect(job?.title).toBe('拆分');
    expect(job?.holders[0]).toMatchObject({ requestedModel: splitter.model, reportedModel: null });
    const two = deriveStory({ stage: { ...delegateStage, topology: 'two-tier' } });
    // The fixture includes Terra and Sonnet evidence. A two-tier chart must keep any observed additional seats.
    expect(tiersFor(two).at(-1)?.lanes.map(([tone]) => tone)).toEqual(['terra', 'sonnet']);
    expect(two.beats[0]!.note).toContain('各子卡分别复核和实施');
    expect(deriveStory({ stage: delegateStage }).beats[0]!.note).toContain('各子卡分别复核和实施');
  });

  it('keeps the frozen two-tier layout when a repeated start specifies only its splitter', () => {
    const frozen = deriveStory({ stage: { ...delegateStage, topology: 'two-tier' } });
    const repeated = withRunningJob(frozen, {
      action: 'project.stage.start',
      args: { mode: 'delegate', splitter: { provider: 'claude', model: 'claude-fable-5-2', effort: 'high' } },
    });
    expect(repeated.delegationTopology).toBe('two-tier');
    expect(tiersFor(repeated)).toEqual(tiersFor(frozen));
  });

  it('keeps both blind review seats on a single Astra lane', () => {
    const request = { provider: 'codex', model: 'gpt-6.3-astra', effort: 'ultra' };
    const story = withRunningJob(deriveStory({}), { action: 'task.review', args: { seats: [request, request] } });
    expect(story.beats[0]!.holders.map((holder) => holder.key)).toEqual(['seat-1', 'seat-2']);
    expect(tiersFor(story)).toEqual([{ label: '模型', lanes: [['astra', 'Astra']] }]);
  });

  it('draws only the steps that have records', () => {
    expect(deriveStory({}).beats).toEqual([]);
    expect(deriveStory({ goal }).beats.map((b) => b.title)).toEqual(['确认目标']);
  });

  it('follows a delegate rework into the child integration', () => {
    const story = deriveStory({ stage: collabStage, integrationHistory: collabHistory });
    expect(story.beats.map((b) => b.title)).toEqual([
      '领取阶段', '拆分', '卡片复核', '实施', '合并', '测试', '代码审核', '返工', '复测', '复审', '接受',
    ]);
    expect(story.loops).toEqual([{ from: 5, to: 7, label: '返工后回到测试' }]);
    const rework = story.beats[7]!.holders[0]!;
    expect(rework.tone).toBe('terra');
    expect(rework.name).toBe('未确认');
    expect(story.beats[6]!.holders.map((h) => h.tone)).toEqual(['opus', 'astra']);
  });

  it('uses the rework source round and does not draw the inherited reservation again in the child', () => {
    const parent = structuredClone(collabHistory[0]!) as StageIntegration;
    const child = structuredClone(collabStage.integration!);
    const rework = parent.evidence!.rework!;
    const blockedReview = parent.evidence!.reviews[0]!;
    rework.request = { ...rework.request, review_round_id: blockedReview.round_id, findings: [{}] };
    rework.result = { status: 'succeeded', evidence: { reported_model: 'gpt-6.2-terra', reported_effort: null } };
    child.evidence!.rework = rework;
    parent.evidence!.reviews.push(child.evidence!.reviews[0]!);

    const story = deriveStory({ stage: { ...collabStage, integration: child }, integrationHistory: [parent] });
    const [, initial, repair, retest, final, accept] = story.beats.slice(5);
    expect(story.beats.slice(5).map((beat) => beat.title)).toEqual(['测试', '代码审核', '返工', '复测', '复审', '接受']);
    expect(initial?.note).toContain('候选 b7c6d5e。结论：需要返工，1 条阻塞意见。');
    expect(repair?.carry).toBe('1 条阻塞意见');
    expect(repair?.holders[0]?.reportedModel).toBe('gpt-6.2-terra');
    expect(repair?.holders[0]?.reportedEffort).toBeNull();
    expect(retest?.carry).toBe('修订候选 d4e5f60');
    expect(final?.note).toContain('候选 d4e5f60。结论：通过。');
    expect(accept?.carry).toBe('候选 d4e5f60');
  });

  it('does not show a previous review as the verdict for a new test attempt', () => {
    const integration = structuredClone(delegateStage.integration!);
    integration.evidence!.test!.attempt = 2;
    integration.evidence!.reviews[0]!.test_attempt = 1;
    integration.evidence!.acceptance = null;
    const story = deriveStory({ stage: { ...delegateStage, integration } });
    expect(story.beats.slice(-2).map((beat) => beat.title)).toEqual(['合并', '测试']);
  });
});
