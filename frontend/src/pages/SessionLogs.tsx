import type { ArtifactRef, ReviewRound, TaskView } from '../api/types';
import { ArtifactLinks, Section, sessionTitle } from './common';
import { tx } from '../i18n';

function SessionGroup({ attempt, seat, logs, locking }: { attempt: number; seat?: string; logs: ArtifactRef[]; locking?: boolean }) {
  return (
    <li className="session-log-group">
      <h3 className="sub-head">{sessionTitle(attempt, seat)}</h3>
      {logs.length ? (
        <ArtifactLinks artifacts={logs} locking={locking} label={(log) => ({ log: 'session', attempt, seat, stream: log.stream })}
          linkText={(log) => !log.stream || log.stream === 'session' ? tx('打开会话日志') : tx('打开 {0}', log.stream)} />
      ) : <p className="muted">{tx('没有可验证的会话日志。')}</p>}
    </li>
  );
}

export function TaskSessionLogs({ attempts, artifacts }: { attempts: TaskView['attempts']; artifacts: readonly ArtifactRef[] }) {
  const logs = artifacts.filter((log) => log.key?.startsWith('session-task-'));
  return (
    <Section title={tx('模型会话日志')}>
      {attempts.length ? <ul className="session-log-groups">
        {attempts.map((attempt, index) => {
          const number = attempt.runtime?.number ?? index + 1;
          return <SessionGroup key={number} attempt={number} locking
            logs={logs.filter((log) => log.coordinates?.implementation_attempt === number)} />;
        })}
      </ul> : <p className="muted">{tx('还没有实施尝试。')}</p>}
    </Section>
  );
}

export function ReviewSessionLogs({ round, artifacts }: { round: ReviewRound; artifacts: readonly ArtifactRef[] }) {
  const logs = artifacts.filter((log) => log.key?.startsWith('session-review-'));
  const attempts = round.seats.flatMap((seat, index) => seat.attempts.map((attempt) => ({
    seat: seat.key, attempt: attempt.number,
    logs: logs.filter((log) => log.coordinates?.seat === index + 1 && log.coordinates.review_attempt === attempt.number),
  })));
  return (
    <Section title={tx('模型会话日志')}>
      {attempts.length ? <ul className="session-log-groups">
        {attempts.map((group) => <SessionGroup key={`${group.seat}/${group.attempt}`} {...group} />)}
      </ul> : <p className="muted">{tx('还没有审核席位开始运行。')}</p>}
    </Section>
  );
}
