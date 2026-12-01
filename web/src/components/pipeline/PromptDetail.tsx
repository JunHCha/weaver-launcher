import { Fragment } from "react";
import { formatDuration, shortHash } from "../../lib/pipeline";
import { pipelineApi } from "../../lib/pipelineApi";
import { LlmCallTable, Mono, Notice, Time, type Navigate } from "./common";
import { useLoad } from "./useLoad";
import styles from "./pipeline.module.css";

/**
 * The template with its named slots (`{{name}}` for a name in `slots`) marked
 * so the inputs stand out; any other `{{...}}` is the template's own text.
 */
export function Template({ text, slots }: { text: string; slots: string[] }) {
  const marks = new Set(slots.map((name) => `{{${name}}}`));
  return (
    <pre className={styles.template}>
      {text.split(/(\{\{[^{}]+\}\})/).map((part, i) =>
        marks.has(part) ? (
          <mark key={i} className={styles.slot}>
            {part}
          </mark>
        ) : (
          <Fragment key={i}>{part}</Fragment>
        ),
      )}
    </pre>
  );
}

export function PromptDetail({
  id,
  version,
  navigate,
}: {
  id: string;
  version: number;
  navigate: Navigate;
}) {
  const detail = useLoad(
    id,
    (signal) => pipelineApi.prompt(id, signal),
    version,
    "이 프롬프트를",
  );
  const prompt = detail.value;
  if (!prompt)
    return detail.error ? (
      <Notice role="alert" onRetry={detail.retry}>
        {detail.error}
      </Notice>
    ) : (
      <p role="status">불러오는 중…</p>
    );
  return (
    <article className={styles.detail} aria-labelledby="detail-title">
      <header className={styles.detailHead}>
        <p className={styles.small}>프롬프트 · {prompt.purpose}</p>
        <h2 id="detail-title">
          <Mono>{prompt.prompt_id}</Mono>
        </h2>
        {detail.error && (
          <Notice role="alert">
            최신 정보를 받지 못했습니다: {detail.error}
          </Notice>
        )}
      </header>
      <section className={styles.section} aria-labelledby="where-title">
        <h3 id="where-title">코드 위치와 입력</h3>
        <dl className={styles.facts}>
          <dt>파일</dt>
          <dd>
            <Mono>{prompt.path}</Mono>
          </dd>
          <dt>심볼</dt>
          <dd>
            <Mono>{prompt.symbol}</Mono>
          </dd>
          <dt>붙는 입력</dt>
          <dd className={styles.chips}>
            {prompt.inputs.length ? (
              prompt.inputs.map((input) => (
                <span key={input} className={styles.chip}>
                  {input}
                </span>
              ))
            ) : (
              <span className={styles.muted}>없음</span>
            )}
          </dd>
          <dt>최근 {prompt.stats.window_days}일</dt>
          <dd>
            호출 {prompt.stats.calls}회 · 실패 {prompt.stats.failures}회 · 평균{" "}
            {formatDuration(prompt.stats.avg_duration_ms)} · 토큰{" "}
            {prompt.stats.input_tokens}/{prompt.stats.output_tokens}
          </dd>
        </dl>
      </section>
      <section className={styles.section} aria-labelledby="template-title">
        <h3 id="template-title">현재 템플릿</h3>
        <p className={styles.small}>
          <mark className={styles.slot}>{"{{…}}"}</mark>는 호출할 때 채워지는
          입력입니다.
        </p>
        <Template text={prompt.template} slots={prompt.slots} />
      </section>
      <section className={styles.section} aria-labelledby="versions-title">
        <h3 id="versions-title">버전 이력</h3>
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">버전</th>
                <th scope="col">처음 쓰인 때</th>
                <th scope="col">호출</th>
              </tr>
            </thead>
            <tbody>
              {prompt.versions.map((v) => (
                <tr key={v.version}>
                  <td>
                    <Mono>{shortHash(v.version)}</Mono>
                    {v.current ? " · 현재" : " · 옛 버전(내용은 남기지 않음)"}
                  </td>
                  <td>
                    <Time at={v.first_seen_at} />
                  </td>
                  <td className={styles.num}>{v.calls}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <section className={styles.section} aria-labelledby="recent-title">
        <h3 id="recent-title">최근 호출</h3>
        <LlmCallTable
          calls={prompt.recent_calls}
          navigate={navigate}
          caption="이 프롬프트의 최근 호출"
          empty="아직 이 프롬프트로 호출한 적이 없습니다."
        />
      </section>
    </article>
  );
}
