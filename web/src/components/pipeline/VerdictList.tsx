import {
  HOLD_REASON_LABEL,
  VERDICT_ACTION_LABEL,
  VERDICT_STATES,
  type VerdictCounts,
  type VerdictLanes,
} from "../../lib/pipeline";
import { Mono, Time, VerdictBadge, ViewLink, type Navigate } from "./common";
import styles from "./pipeline.module.css";

/**
 * Where each Verdict is: received → applying → held / failed → applied. Each
 * lane is its own filtered request, so held and failed ones are never pushed
 * out by the many applied ones.
 */
export function VerdictList({
  lanes,
  counts,
  navigate,
}: {
  lanes: VerdictLanes;
  counts: VerdictCounts;
  navigate: Navigate;
}) {
  return (
    <div className={styles.lanes}>
      {VERDICT_STATES.map((state) => (
        <section
          key={state}
          className={styles.lane}
          aria-labelledby={`verdict-${state}`}
        >
          <h3 id={`verdict-${state}`}>
            <VerdictBadge state={state} /> <b>{counts[state]}건</b>
          </h3>
          {lanes[state]?.rows.length ? (
            <ul className={styles.flow}>
              {lanes[state].rows.map((row) => (
                <li key={`${row.package_id}:${row.revision}`}>
                  <ViewLink
                    view={{ kind: "source", id: row.source_id }}
                    navigate={navigate}
                    className={styles.item}
                  >
                    <span className={styles.itemTitle}>
                      {row.title ?? "제목 없음"}
                    </span>
                    <span className={styles.itemMeta}>
                      <span>
                        {VERDICT_ACTION_LABEL[row.action]} · revision{" "}
                        {row.revision}
                      </span>
                      {row.hold_reason && (
                        <span>{HOLD_REASON_LABEL[row.hold_reason]} 보류</span>
                      )}
                      {row.job?.error_type && <Mono>{row.job.error_type}</Mono>}
                      {row.thread_count > 0 && (
                        <span>Thread {row.thread_count}개</span>
                      )}
                      <Time
                        at={row.applied_at ?? row.received_at}
                        unknown="시각 모름"
                      />
                    </span>
                  </ViewLink>
                </li>
              ))}
            </ul>
          ) : (
            <p className={styles.small}>없음</p>
          )}
          {(lanes[state]?.total ?? 0) > (lanes[state]?.rows.length ?? 0) && (
            <p className={styles.small}>
              {lanes[state]!.total}건 중 최근 {lanes[state]!.rows.length}건만
              표시
            </p>
          )}
        </section>
      ))}
    </div>
  );
}
