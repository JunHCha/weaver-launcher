import { Fragment, type CSSProperties } from "react";
import {
  EDGE_KIND_LABEL,
  LINEAGE_SIZE,
  NODE_KIND_LABEL,
  ORIGIN_LABEL,
  VERDICT_ACTION_LABEL,
  layoutLineage,
  type LineageEdge,
  type LineageNode,
  type PipelineView,
  type ThreadDetail,
} from "../../lib/pipeline";
import { pipelineApi } from "../../lib/pipelineApi";
import {
  actorLabel,
  fieldLabel,
  kindStyle,
  refLabels,
  refs,
} from "../../lib/presentation";
import {
  Mono,
  Notice,
  Time,
  VerdictBadge,
  ViewLink,
  type Navigate,
} from "./common";
import { useLoad } from "./useLoad";
import styles from "./pipeline.module.css";

export function ThreadLineage({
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
    (signal) => pipelineApi.thread(id, signal),
    version,
    "이 Thread를",
  );
  if (!detail.value)
    return detail.error ? (
      <Notice role="alert" onRetry={detail.retry}>
        {detail.error}
      </Notice>
    ) : (
      <p role="status">불러오는 중…</p>
    );
  const { thread, origin } = detail.value;
  return (
    <article className={styles.detail} aria-labelledby="detail-title">
      <header className={styles.detailHead}>
        <p className={styles.small}>Thread · {ORIGIN_LABEL[origin]}</p>
        <h2 id="detail-title">
          {thread.kind} <Mono>#{thread.seq}</Mono>
        </h2>
        {detail.error && (
          <Notice role="alert">
            최신 정보를 받지 못했습니다: {detail.error}
          </Notice>
        )}
      </header>
      <section className={styles.section} aria-labelledby="thread-title">
        <h3 id="thread-title">내용</h3>
        <div className={styles.threadCard} style={kindStyle(thread.kind)}>
          <p className={styles.threadContent}>
            {thread.content ?? <span className={styles.muted}>내용 없음</span>}
          </p>
          <dl className={styles.facts}>
            <dt>일어난 시각</dt>
            <dd>
              <Time at={thread.occurred_at} />
            </dd>
            <dt>기록</dt>
            <dd>
              <Time at={thread.recorded_at} /> · {actorLabel[thread.actor]}
            </dd>
            <dt>원본</dt>
            <dd>
              <ViewLink
                view={{ kind: "source", id: thread.source_id }}
                navigate={navigate}
              >
                <Mono>{thread.source_id}</Mono>
              </ViewLink>
            </dd>
            {thread.tags.length > 0 && (
              <>
                <dt>태그</dt>
                <dd>{thread.tags.join(", ")}</dd>
              </>
            )}
            {thread.field && (
              <>
                <dt>{fieldLabel[thread.field]}</dt>
                <dd>
                  <Mono>{JSON.stringify(thread.value)}</Mono>
                </dd>
              </>
            )}
            {refs.map((name) => {
              const target = thread[name];
              return target ? (
                <Fragment key={name}>
                  <dt>{refLabels[name]}</dt>
                  <dd>
                    <ViewLink
                      view={{ kind: "thread", id: target }}
                      navigate={navigate}
                    >
                      <Mono>{target}</Mono>
                    </ViewLink>
                  </dd>
                </Fragment>
              ) : null;
            })}
          </dl>
        </div>
      </section>
      <LineageDiagram detail={detail.value} navigate={navigate} />
    </article>
  );
}

/** Two nodes may be joined by edges of different kinds (retracts, recorded). */
const edgeKey = (e: LineageEdge) => `${e.from_id}>${e.to_id}:${e.kind}`;

function nodeView(
  node: LineageNode,
  detail: ThreadDetail,
  sourceId: string,
): PipelineView | null {
  switch (node.kind) {
    case "source":
    case "script":
      return { kind: "source", id: node.ref };
    case "package_revision":
    case "verdict":
      return { kind: "source", id: node.source_id ?? sourceId };
    case "llm_call":
      return node.prompt_id ? { kind: "prompt", id: node.prompt_id } : null;
    case "thread":
      return node.ref === detail.thread.thread_id
        ? null
        : { kind: "thread", id: node.ref };
    default:
      return null;
  }
}

function NodeText({ node }: { node: LineageNode }) {
  return (
    <>
      <span className={styles.nodeKind}>{NODE_KIND_LABEL[node.kind]}</span>
      <span className={styles.nodeLabel}>
        {node.kind === "thread" && node.seq !== null
          ? `${node.thread_kind ?? node.label} #${node.seq}`
          : node.kind === "verdict" && node.action
            ? `${VERDICT_ACTION_LABEL[node.action]} · rev ${node.revision}`
            : node.label}
      </span>
      <span className={styles.nodeMeta}>
        {node.kind === "verdict" && node.state ? (
          <VerdictBadge state={node.state} />
        ) : node.kind === "llm_call" ? (
          <>
            <Mono>#{node.ref}</Mono> {node.outcome}
          </>
        ) : (
          node.at && <Time at={node.at} />
        )}
      </span>
    </>
  );
}

/**
 * Source → Script → revisions → Verdicts → extraction call → sibling Threads →
 * Wiki page and Action, laid out by `layoutLineage` (columns are layers, rows
 * are order); nodes are links, edges SVG curves, inferred edges dashed.
 */
function LineageDiagram({
  detail,
  navigate,
}: {
  detail: ThreadDetail;
  navigate: Navigate;
}) {
  const layout = layoutLineage(detail.lineage, detail.confidence);
  const byId = new Map(detail.lineage.nodes.map((n) => [n.id, n]));
  const sourceId =
    detail.lineage.nodes.find((n) => n.kind === "source")?.ref ??
    detail.thread.source_id;
  const inferred = layout.edges.filter((e) => e.inferred);
  const name = (id: string) => {
    const node = byId.get(id);
    return node ? `${NODE_KIND_LABEL[node.kind]} ${node.label}` : id;
  };
  const short = detail.origin !== "approval" && detail.origin !== "rejection";
  return (
    <section className={styles.section} aria-labelledby="lineage-title">
      <div className={styles.sectionHead}>
        <h3 id="lineage-title">어떻게 이 Thread가 되었나</h3>
        <p className={styles.small}>
          {short
            ? "검토 판정을 거치지 않은 Thread라 계보가 짧습니다."
            : "원본에서 검토·판정을 거쳐 이 Thread가 기록되기까지"}
        </p>
      </div>
      {inferred.length > 0 && (
        <p className={styles.small}>
          점선은 기록이 행 단위로 이어지지 않아 추정한 연결입니다
          {detail.confidence.llm_call === "none" &&
            " (이 기록에는 LLM 호출이 남아 있지 않습니다)"}
          .
        </p>
      )}
      <div className={styles.diagram}>
        <div
          className={styles.canvas}
          style={{ width: layout.width, height: layout.height }}
          data-columns={layout.columns}
        >
          <svg
            width={layout.width}
            height={layout.height}
            aria-hidden="true"
            className={styles.edges}
          >
            <defs>
              <marker
                id="lineage-arrow"
                viewBox="0 0 8 8"
                refX="7"
                refY="4"
                markerWidth="7"
                markerHeight="7"
                orient="auto"
              >
                <path d="M0 0L8 4L0 8z" fill="var(--muted)" />
              </marker>
            </defs>
            {layout.edges.map((e) => (
              <path
                key={edgeKey(e.edge)}
                d={e.path}
                data-edge={e.edge.kind}
                data-inferred={e.inferred || undefined}
                fill="none"
                stroke={
                  e.edge.kind === "retracts" ? "var(--thread)" : "var(--muted)"
                }
                strokeWidth="1.25"
                strokeDasharray={e.inferred ? "5 4" : undefined}
                markerEnd="url(#lineage-arrow)"
              />
            ))}
          </svg>
          {inferred.map((e) => (
            <span
              key={edgeKey(e.edge)}
              className={styles.edgeLabel}
              style={{ left: e.mid.x, top: e.mid.y }}
            >
              {e.label}
            </span>
          ))}
          {layout.nodes.map(({ node, x, y }) => {
            const view = nodeView(node, detail, sourceId);
            const style: CSSProperties = {
              left: x,
              top: y,
              width: LINEAGE_SIZE.nodeWidth,
              height: LINEAGE_SIZE.nodeHeight,
              ...(node.thread_kind ? kindStyle(node.thread_kind) : {}),
            };
            const current =
              node.kind === "thread" && node.ref === detail.thread.thread_id;
            return view ? (
              <ViewLink
                key={node.id}
                view={view}
                navigate={navigate}
                className={styles.node}
                style={style}
              >
                <NodeText node={node} />
              </ViewLink>
            ) : (
              <div
                key={node.id}
                className={styles.node}
                data-current={current || undefined}
                aria-current={current ? "true" : undefined}
                style={style}
              >
                <NodeText node={node} />
              </div>
            );
          })}
        </div>
      </div>
      <details className={styles.edgeList}>
        <summary>연결 목록 ({layout.edges.length})</summary>
        <ol>
          {layout.edges.map((e) => (
            <li key={edgeKey(e.edge)}>
              {name(e.edge.from_id)} → {name(e.edge.to_id)}:{" "}
              {EDGE_KIND_LABEL[e.edge.kind]}
              {e.label && ` (${e.label})`}
            </li>
          ))}
        </ol>
      </details>
    </section>
  );
}
