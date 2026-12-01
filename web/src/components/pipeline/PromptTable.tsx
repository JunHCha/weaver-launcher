import {
  formatDuration,
  type PromptRow,
  type StageSummary,
} from "../../lib/pipeline";
import { Mono, Time, ViewLink, type Navigate } from "./common";
import styles from "./pipeline.module.css";

/** Every registered prompt with its stage, code location, inputs and usage. */
export function PromptTable({
  rows,
  stages,
  navigate,
}: {
  rows: PromptRow[];
  stages: StageSummary[];
  navigate: Navigate;
}) {
  const label = new Map(stages.map((s) => [s.key, s.label]));
  return (
    <div className={styles.tableWrap}>
      <table className={styles.table}>
        <caption className={styles.srOnly}>단계별 프롬프트</caption>
        <thead>
          <tr>
            <th scope="col">단계</th>
            <th scope="col">프롬프트</th>
            <th scope="col">코드 위치</th>
            <th scope="col">붙는 입력</th>
            <th scope="col">최근 호출 (실패)</th>
            <th scope="col">평균 시간</th>
            <th scope="col">마지막 호출</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.prompt_id}>
              <td>{label.get(row.stage) ?? row.stage}</td>
              <td>
                <ViewLink
                  view={{ kind: "prompt", id: row.prompt_id }}
                  navigate={navigate}
                >
                  <Mono>{row.prompt_id}</Mono>
                </ViewLink>
                {row.versions.length > 1 && (
                  <span className={styles.muted}>
                    {" "}
                    · 버전 {row.versions.length}개
                  </span>
                )}
              </td>
              <td>
                <Mono>
                  {row.path} · {row.symbol}
                </Mono>
              </td>
              <td>
                {row.inputs.length ? (
                  <Mono>{row.inputs.join(", ")}</Mono>
                ) : (
                  <span className={styles.muted}>없음</span>
                )}
              </td>
              <td className={styles.num}>
                {row.stats.calls} ({row.stats.failures})
                <span className={styles.muted}>
                  {" "}
                  · {row.stats.window_days}일
                </span>
              </td>
              <td className={styles.num}>
                {formatDuration(row.stats.avg_duration_ms)}
              </td>
              <td>
                <Time at={row.stats.last_called_at} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
