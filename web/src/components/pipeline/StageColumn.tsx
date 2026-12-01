import {
  CHANNEL_LABEL,
  STAGE_STATES,
  STAGE_STATE_LABEL,
  type SourceRow,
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

/** One pipe: its job kinds, prompts, five counts and the sources inside it now. */
export function StageColumn({
  stage,
  flowing,
  navigate,
}: {
  stage: StageSummary;
  flowing: SourceRow[];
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
      {flowing.length > 0 && (
        <ul className={styles.flow} aria-label={`${stage.label} 중인 원본`}>
          {flowing.map((row) => (
            <li key={row.source_id}>
              <SourceItem row={row} navigate={navigate} />
            </li>
          ))}
        </ul>
      )}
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
        {row.title ?? `제목 없는 ${CHANNEL_LABEL[row.channel]}`}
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
