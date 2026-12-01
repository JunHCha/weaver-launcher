import {
  BOARD_GROUPS,
  STAGE_STATES,
  STAGE_STATE_LABEL,
  channelLabel,
  type Board,
  type SourceRow,
  type StageKey,
  type StageSummary,
} from "../../lib/pipeline";
import {
  Badge,
  Mono,
  StageBadge,
  Time,
  ViewLink,
  type Navigate,
} from "./common";
import styles from "./pipeline.module.css";

const TONE = {
  waiting: "wait",
  running: "run",
  done: "ok",
  failed: "fail",
  held: "stop",
} as const;

const GROUP_TEXT = { blocked: "멈춘 원본", moving: "진행 중인 원본" } as const;

/**
 * One pipe: its job kinds, prompts, five counts and the sources inside it now
 * (stopped ones first), each list saying when it shows only the newest part.
 */
export function StageColumn({
  stage,
  shown,
  navigate,
}: {
  stage: StageSummary;
  shown: Board[StageKey];
  navigate: Navigate;
}) {
  const id = `stage-${stage.key}`;
  return (
    <section className={styles.column} aria-labelledby={id}>
      <h3 id={id}>{stage.label}</h3>
      <dl className={styles.facts}>
        <dt>작업</dt>
        <dd>
          {stage.job_kinds.length ? (
            stage.job_kinds.map((kind) => <Mono key={kind}>{kind}</Mono>)
          ) : (
            <span className={styles.muted}>작업 없음</span>
          )}
        </dd>
        <dt>프롬프트</dt>
        <dd className={styles.chips}>
          {stage.prompts.length ? (
            stage.prompts.map((prompt) => (
              <ViewLink
                key={prompt}
                view={{ kind: "prompt", id: prompt }}
                navigate={navigate}
                className={styles.chip}
              >
                {prompt}
              </ViewLink>
            ))
          ) : (
            <span className={styles.muted}>LLM을 쓰지 않음</span>
          )}
        </dd>
      </dl>
      <ul className={styles.counts} aria-label={`${stage.label} 건수`}>
        {STAGE_STATES.map((state) => (
          <li
            key={state}
            data-zero={stage.counts[state] === 0 || undefined}
            aria-label={`${STAGE_STATE_LABEL[state]} ${stage.counts[state]}건`}
          >
            <Badge tone={TONE[state]}>{STAGE_STATE_LABEL[state]}</Badge>
            <b>{stage.counts[state]}</b>
          </li>
        ))}
      </ul>
      {stage.oldest_waiting_at && (
        <p className={styles.small}>
          가장 오래 대기 <Time at={stage.oldest_waiting_at} />
        </p>
      )}
      {BOARD_GROUPS.map(({ name }) => {
        const list = shown?.[name];
        if (!list?.rows.length) return null;
        const label = `${stage.label} 단계의 ${GROUP_TEXT[name]}`;
        return (
          <div key={name}>
            <ul className={styles.flow} aria-label={label}>
              {list.rows.map((row) => (
                <li key={row.source_id}>
                  <SourceItem row={row} navigate={navigate} />
                </li>
              ))}
            </ul>
            {list.total > list.rows.length && (
              <p className={styles.small}>
                {GROUP_TEXT[name]} {list.total}건 중 최근 {list.rows.length}건만
                표시
              </p>
            )}
          </div>
        );
      })}
    </section>
  );
}

export function SourceItem({
  row,
  navigate,
}: {
  row: SourceRow;
  navigate: Navigate;
}) {
  return (
    <ViewLink
      view={{ kind: "source", id: row.source_id }}
      navigate={navigate}
      className={styles.item}
    >
      <span className={styles.itemTitle}>
        {row.title ?? `제목 없는 ${channelLabel(row.channel)}`}
      </span>
      <span className={styles.itemMeta}>
        <StageBadge state={row.current?.state ?? null} />
        {row.attempts > 1 && <span>시도 {row.attempts}회</span>}
        {row.error_code && <Mono>{row.error_code}</Mono>}
        {row.batched && <span>묶음 요약</span>}
        {row.current && <Time at={row.current.since} />}
      </span>
    </ViewLink>
  );
}
