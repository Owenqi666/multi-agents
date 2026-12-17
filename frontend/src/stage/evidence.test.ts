import { expect, it } from 'vitest';
import { delegateStage, directStage } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { deriveStory } from './derive';
import { integrationReviewContext, reviewToRestart, verdictLabel } from './evidence';

function directRetry() {
  const stage = structuredClone(directStage);
  const task = stage.implementation!;
  const attempt = task.attempts[1]!;
  task.attempts[0]!.runtime!.status = 'failed';
  attempt.request.kind = 'task_attempt_started';
  delete attempt.request.source;
  attempt.runtime!.reported_model = 'gpt-6.3-astra';
  task.rework_used = false;
  task.tests.shift();
  task.reviews.shift();
  const test = task.tests[0]!;
  const round = task.reviews[0]!;
  test.phase = 'succeeded';
  test.source_current = true;
  round.source_current = true;
  round.verification = 'verified';
  round.candidate = test.candidate;
  return { stage, task, test, round };
}

it('draws the successful ordinary retry with its own model, test and current review', () => {
  const { stage, task, round } = directRetry();
  task.reviews.push({ ...round, round_id: 'confirm', metadata: { kind: 'confirmation', parent_round_id: round.round_id, created_at: 't' } });
  const story = deriveStory({ stage });
  expect(story.beats.slice(-3).map((b) => b.title)).toEqual(['实施', '测试', '代码审核']);
  expect(story.beats.at(-3)?.holders[0]?.reportedModel).toBe('gpt-6.3-astra');
  expect(story.beats.at(-1)?.note).toContain('实施 2 · 测试 2');
  expect(story.beats.at(-1)?.note).toContain('结论：通过');
  expect(story.loops).toEqual([]);
});

it.each(['zh', 'en'] as const)('shows a lost execution receipt in the direct timeline until a fresh round replaces it (%s)', (lang) => {
  setLangForTest(lang);
  const { stage, task, round } = directRetry();
  stage.review_satisfied = false;
  stage.review_round_id = null;
  task.next_action = { kind: 'task_review', test_attempt: 2, detail: 'Choose reviewers.' };
  const lost = { ...round, execution_incomplete: true, verification: 'unverified', source_current: false, current_eligible: false };
  task.reviews = [lost];
  const review = () => deriveStory({ stage }).beats.find((b) => b.step === 10);
  expect(review()?.note).toContain(lang === 'zh' ? '执行回执不完整' : 'Incomplete execution receipt');
  expect(review()?.note).not.toMatch(/审核通过|结论：通过|Review passed|Verdict: pass/);
  stage.review_satisfied = true;
  stage.review_round_id = 'fresh';
  task.next_action = null;
  task.reviews.push({ ...round, round_id: 'fresh' });
  expect(review()?.note).toContain(lang === 'zh' ? '结论：通过' : 'Verdict: pass');
});

it.each(['zh', 'en'] as const)('recovers the interrupted confirmation without attributing its loss to the independent review (%s)', (lang) => {
  setLangForTest(lang);
  const { stage, task, round } = directRetry();
  stage.review_satisfied = false;
  stage.review_round_id = null;
  const parent = { ...round, round_id: 'original', execution_incomplete: true, verification: 'unverified', source_current: false, current_eligible: false };
  const held = { ...round, current_eligible: false, unresolved_confirmation_review_id: parent.round_id, confirmation_execution_incomplete: true };
  task.reviews = [parent, held];
  task.next_action = { kind: 'task_review', test_attempt: 2, detail: 'Start a new review.' };
  expect(reviewToRestart(task)).toBe(parent);
  expect(held.execution_incomplete).toBeUndefined();
  const note = deriveStory({ stage }).beats.find((b) => b.step === 10)?.note;
  expect(note).toContain(lang === 'zh' ? '交叉确认尚未解决' : 'Cross-confirmation is unresolved');
  expect(note).not.toMatch(/审核通过|结论：通过|Review passed|Verdict: pass/);
  parent.test_attempt = 1;
  expect(reviewToRestart(task)).toBeUndefined();
  parent.test_attempt = 2;
  task.reviews.push({ ...round, round_id: 'new' });
  expect(reviewToRestart(task)).toBeUndefined();
});

it.each(['zh', 'en'] as const)('distinguishes an unresolved confirmation from unverified evidence (%s)', (lang) => {
  setLangForTest(lang);
  const { stage, round } = directRetry();
  stage.review_satisfied = false;
  stage.review_round_id = null;
  Object.assign(round, { current_eligible: false, unresolved_confirmation_review_id: 'prior-review' });
  const note = deriveStory({ stage }).beats.find((b) => b.step === 10)?.note;
  expect(note).toContain(lang === 'zh' ? '交叉确认尚未解决' : 'Cross-confirmation is unresolved');
  expect(note).not.toMatch(/审核通过|结论：通过|Review passed|Verdict: pass|未核验|unverified/);
});

it('drops the previous attempt of a retested candidate and waits for the new review', () => {
  const { stage, task, test, round } = directRetry();
  task.attempts.shift();
  task.implementation_attempt = task.attempts[0]!.runtime!.number = test.implementation_attempt = round.implementation_attempt = 1;
  stage.review_satisfied = false;
  stage.review_round_id = null;
  round.test_attempt = 1;
  round.source_current = round.current_eligible = false;
  round.verification = 'unverified';
  round.assessment = { status: 'needs_rework', groups: [], reasons: [] };
  const pending = deriveStory({ stage });
  expect(pending.beats.at(-1)?.title).toBe('测试');
  expect(pending.beats.at(-1)?.note).toContain('实施 1 · 测试 2');
  expect(pending.beats.some((b) => b.step === 10)).toBe(false);
  stage.review_satisfied = true;
  stage.review_round_id = 'latest';
  task.reviews.push({ ...round, round_id: 'latest', test_attempt: 2, source_current: true, verification: 'verified',
    current_eligible: true, assessment: { status: 'ready', groups: [], reasons: [] } });
  expect(deriveStory({ stage }).beats.at(-1)?.note).toContain('结论：通过');
  task.reviews.push({ ...round, round_id: 'other', test_attempt: 2, candidate: 'old' });
  expect(deriveStory({ stage }).beats.at(-1)?.note).toContain('结论：通过');
  stage.review_round_id = 'different';
  expect(deriveStory({ stage }).beats.some((b) => b.step === 10)).toBe(false);
});

it('keeps a failed test and the resulting current rework decision, even without a passing stage round', () => {
  const { stage, test, round } = directRetry();
  stage.test_attempt = stage.review_round_id = null;
  stage.tests_passed = stage.review_satisfied = false;
  test.phase = test.commands[0]!.status = 'failed';
  round.current_eligible = false;
  round.assessment = { status: 'needs_rework', groups: [], reasons: [] };
  const story = deriveStory({ stage });
  expect(story.beats.at(-2)?.note).toContain('有命令没有通过');
  expect(story.beats.at(-1)?.note).toContain('结论：需要返工');
});

it('does not expand a successful subset into a claim that all stage tests passed', () => {
  const { stage, task, test } = directRetry();
  task.reviews = [];
  test.commands = test.commands.slice(0, 1);
  stage.tests_passed = stage.review_satisfied = false;
  stage.test_attempt = stage.review_round_id = null;
  const note = deriveStory({ stage }).beats.at(-1)?.note;
  expect(note).not.toContain('全部通过');
  expect(note).toContain('已执行的命令通过，阶段测试条件尚未满足');
});

it('follows the pinned source of a formal rework after an ordinary retry', () => {
  const stage = structuredClone(directStage);
  const task = stage.implementation!;
  const failed = structuredClone(task.attempts[0]!);
  failed.runtime!.status = 'failed';
  task.attempts[0]!.runtime!.number = task.tests[0]!.implementation_attempt = task.reviews[0]!.implementation_attempt = 2;
  task.attempts[1]!.runtime!.number = task.tests[1]!.implementation_attempt = task.reviews[1]!.implementation_attempt = 3;
  task.attempts.unshift(failed);
  task.implementation_attempt = 3;
  task.reviews[0]!.source_current = false;
  task.reviews.push({ ...task.reviews[0]!, round_id: 'unrelated', test_attempt: 5, assessment: { status: 'ready', groups: [], reasons: [] } });
  const story = deriveStory({ stage });
  expect(story.beats.slice(-6).map((b) => b.title)).toEqual(['实施', '测试', '代码审核', '返工', '复测', '复审']);
  expect(story.beats.at(-4)?.note).toContain('历史');
  expect(story.beats.at(-4)?.note).toContain('需要返工');
  expect(story.beats.at(-3)?.carry).toBe('1 条阻塞意见');
  expect(story.beats.at(-1)?.note).toContain('实施 3 · 测试 2');
  expect(story.loops).toHaveLength(1);
});

it.each(['zh', 'en'] as const)('states unmet acceptance conditions in the current ready verdict without relying on color (%s)', (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const round = structuredClone(delegateStage.integration!.evidence!.reviews[0]!);
  round.source_current = true;
  round.verification = 'verified';
  round.current_eligible = false;
  const label = (historical: boolean, satisfied: boolean) =>
    verdictLabel(round, integrationReviewContext(round, 'passed', historical, satisfied));
  expect(label(false, false)).toBe(zh ? '审核通过 · 接受条件尚未满足' : 'Review passed · Acceptance conditions not met');
  expect(label(false, true)).toBe(zh ? '审核通过' : 'Review passed');
  expect(label(true, false)).toBe(zh ? '历史意见 · 审核通过' : 'Historical verdict · Review passed');
  expect(verdictLabel(round, 'frozen')).toBe(zh ? '审核通过' : 'Review passed');
  round.verification = 'unverified';
  expect(label(false, false)).toBe(zh ? '证据未核验 · 审核通过' : 'Evidence unverified · Review passed');
  round.verification = 'verified';
  round.assessment!.status = 'user_decision';
  expect(label(false, false)).toBe(zh ? '需要你判断' : 'Needs your decision');
});

it.each(['zh', 'en'] as const)('distinguishes missing evidence from the run and preserves a verified acceptance (%s)', (lang) => {
  setLangForTest(lang);
  const zh = lang === 'zh';
  const stage = structuredClone(delegateStage);
  const integration = stage.integration!;
  const evidence = integration.evidence!;
  const round = evidence.reviews[0]!;
  round.test_attempt = 1;
  round.source_current = false;
  round.current_eligible = false;
  round.verification = 'unverified';
  evidence.test_evidence_verification = 'unverified';
  stage.tests_passed = stage.review_satisfied = integration.tests_passed = integration.review_satisfied = false;
  const receipt = evidence.acceptance;
  evidence.acceptance = null;
  const damaged = deriveStory({ stage });
  const test = damaged.beats.at(-2)!;
  const review = damaged.beats.at(-1)!;
  expect(test.note).not.toContain(zh ? '全部通过' : 'All passed');
  expect(test.note).toContain(zh ? '当前证据未核验' : 'current evidence unverified');
  expect(review.note).not.toContain(zh ? '结论：通过' : 'Verdict: pass');
  expect(review.note).toContain(zh ? '历史意见' : 'Historical verdict');
  expect(review.note).toContain(zh ? '审核通过' : 'Review passed');
  evidence.test_evidence_verification = round.verification = 'verified';
  stage.tests_passed = integration.tests_passed = true;
  round.source_current = true;
  const blocked = deriveStory({ stage });
  expect(blocked.beats.at(-2)?.note).toContain(zh ? '全部通过' : 'All passed');
  expect(blocked.beats.at(-1)?.note).toContain(zh ? '接受条件尚未满足' : 'Acceptance conditions not met');
  expect(blocked.beats.at(-1)?.note).toContain(zh ? '审核通过 · 接受条件尚未满足' : 'Review passed · Acceptance conditions not met');
  expect(blocked.beats.at(-1)?.note.split(zh ? '接受条件尚未满足' : 'Acceptance conditions not met')).toHaveLength(2);
  evidence.acceptance = { ...receipt!, review_round_id: round.round_id };
  stage.review_satisfied = integration.review_satisfied = true;
  const accepted = deriveStory({ stage });
  expect(accepted.beats.at(-2)?.note).toContain(zh ? '结论：通过' : 'Verdict: pass');
  expect(accepted.beats.at(-2)?.note).not.toContain(zh ? '接受条件尚未满足' : 'Acceptance conditions not met');
  expect(accepted.beats.at(-1)?.step).toBe(12);
});

it.each(['zh', 'en'] as const)('keeps acceptance separate from the current stage gate (%s)', (lang) => {
  setLangForTest(lang);
  const stage = structuredClone(delegateStage);
  const integration = stage.integration!;
  const evidence = integration.evidence!;
  const review = evidence.reviews[0]!;
  evidence.acceptance!.review_round_id = review.round_id;
  review.current_eligible = false; // An accepted integration cannot be accepted again.
  const caption = () => deriveStory({ stage }).beats.find((b) => b.step === 12)?.note;
  const delivered = lang === 'zh' ? '阶段交付完成' : 'the stage is delivered';
  const receipt = lang === 'zh' ? '你已接受这个集成。' : 'You accepted this integration.';
  expect(caption()).toContain(delivered);

  // Losing the execution manifest invalidates the gate without erasing the receipt.
  evidence.test_evidence_verification = review.verification = 'unverified';
  review.source_current = false;
  stage.tests_passed = stage.review_satisfied = integration.tests_passed = integration.review_satisfied = false;
  expect(caption()).not.toContain(delivered);
  expect(caption()).toContain(receipt);
  expect(caption()).toContain(lang === 'zh' ? '当前证据不足以确认阶段通过' : 'Current evidence does not confirm that the stage passed');

  // The server can verify an accepted delivery even after its target advances.
  evidence.test_evidence_verification = review.verification = 'verified';
  stage.tests_passed = stage.review_satisfied = integration.tests_passed = integration.review_satisfied = true;
  expect(caption()).toContain(delivered);
  Reflect.deleteProperty(integration, 'review_satisfied');
  expect(caption()).toBe(receipt);
});
