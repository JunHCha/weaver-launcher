// The dashboard places what it is given without guessing: every lineage edge
// points right (a node sits one column past its furthest parent), siblings
// share a column in response order, links the server could only infer are
// marked, the board asks for each stage's stopped and moving sources and each
// Verdict lane on its own, and a view round-trips through its URL.
import { describe, expect, it } from "vitest";
import {
  summary,
  threadLineage,
  threadLineageHumanEdit,
  threadLineageImported,
} from "../test/fixtures/pipeline";
import {
  LINEAGE_SIZE,
  boardRequests,
  formatDuration,
  layoutLineage,
  stageTotals,
  verdictRequests,
  viewFromParams,
  viewHref,
  type Lineage,
} from "./pipeline";

const columnOf = (layout: ReturnType<typeof layoutLineage>) =>
  Object.fromEntries(layout.nodes.map((p) => [p.node.id, p.column]));

describe("lineage layout", () => {
  it("puts the approval chain in layers from source to the executed Thread", () => {
    const layout = layoutLineage(
      threadLineage.lineage,
      threadLineage.confidence,
    );
    const column = columnOf(layout);
    expect(column["source:src_01JF0000000000000000000001"]).toBe(0);
    expect(column["script:src_01JF0000000000000000000001"]).toBe(1);
    expect(column["llm_call:202"]).toBe(2);
    expect(
      column["package_revision:pkg_00000000000000000000000000000001:1"],
    ).toBe(3);
    expect(column["verdict:pkg_00000000000000000000000000000001:2"]).toBe(7);
    expect(column["llm_call:204"]).toBe(8);
    // Sibling Threads share one column, rows in response order.
    const siblings = layout.nodes.filter((p) => p.column === 9);
    expect(siblings.map((p) => [p.node.label, p.row])).toEqual([
      ["요청", 0],
      ["결정", 1],
      ["일정", 2],
    ]);
    // Wiki page and Action both follow the Threads; the run Thread follows the Action.
    expect(column["wiki_page:Areas/운영/예산.md"]).toBe(10);
    expect(column["action:act_00000000000000000000000000000001"]).toBe(10);
    expect(
      column[
        "thread:thr_0000000000000000000000000000000000000000000000000000000000000004"
      ],
    ).toBe(11);
    expect(layout.columns).toBe(12);
  });

  it("draws every edge left to right between its two nodes", () => {
    const layout = layoutLineage(
      threadLineage.lineage,
      threadLineage.confidence,
    );
    expect(layout.edges).toHaveLength(threadLineage.lineage.edges.length);
    const at = new Map(layout.nodes.map((p) => [p.node.id, p]));
    for (const { edge, path } of layout.edges) {
      const from = at.get(edge.from_id)!;
      const to = at.get(edge.to_id)!;
      expect(to.column).toBeGreaterThan(from.column);
      expect(path.startsWith(`M${from.x + LINEAGE_SIZE.nodeWidth} `)).toBe(
        true,
      );
      expect(
        path.endsWith(` ${to.x} ${to.y + LINEAGE_SIZE.nodeHeight / 2}`),
      ).toBe(true);
    }
  });

  it("centres a short column on the tallest one and sizes the canvas to fit", () => {
    const layout = layoutLineage(
      threadLineage.lineage,
      threadLineage.confidence,
    );
    const step = LINEAGE_SIZE.nodeHeight + LINEAGE_SIZE.rowGap;
    const source = layout.nodes.find((p) => p.node.kind === "source")!;
    const middle = layout.nodes.find((p) => p.column === 9 && p.row === 1)!;
    expect(source.y).toBe(middle.y);
    expect(layout.height).toBe(
      LINEAGE_SIZE.pad * 2 + 3 * step - LINEAGE_SIZE.rowGap,
    );
    const right = Math.max(
      ...layout.nodes.map((p) => p.x + LINEAGE_SIZE.nodeWidth),
    );
    expect(layout.width).toBe(right + LINEAGE_SIZE.pad);
  });

  it("keeps a correction short: the correcting Thread before the one it retracts", () => {
    const layout = layoutLineage(
      threadLineageHumanEdit.lineage,
      threadLineageHumanEdit.confidence,
    );
    expect(layout.nodes.map((p) => [p.node.label, p.column])).toEqual([
      ["결정", 0],
      ["요청", 1],
    ]);
    expect(layout.edges.map((e) => [e.edge.kind, e.inferred])).toEqual([
      ["retracts", false],
    ]);
  });

  it("survives a cycle and drops edges to nodes it was not given", () => {
    const node = (id: string) => ({
      ...threadLineage.lineage.nodes[0],
      id,
      label: id,
    });
    const lineage: Lineage = {
      nodes: [node("a"), node("b")],
      edges: [
        { from_id: "a", to_id: "b", kind: "recorded" },
        { from_id: "b", to_id: "a", kind: "retracts" },
        { from_id: "a", to_id: "missing", kind: "compiled" },
      ],
    };
    const layout = layoutLineage(lineage, { review: null, llm_call: null });
    expect(layout.nodes).toHaveLength(2);
    expect(layout.edges).toHaveLength(2);
  });

  it("lays out nothing for an empty lineage", () => {
    const layout = layoutLineage(
      { nodes: [], edges: [] },
      { review: null, llm_call: null },
    );
    expect([layout.width, layout.height, layout.columns]).toEqual([0, 0, 0]);
  });
});

describe("edge certainty", () => {
  it("marks every edge exact when review and calls are recorded", () => {
    const layout = layoutLineage(
      threadLineage.lineage,
      threadLineage.confidence,
    );
    expect(layout.edges.filter((e) => e.inferred)).toEqual([]);
  });

  it("marks the edges that skip a missing LLM call in imported history", () => {
    const layout = layoutLineage(
      threadLineageImported.lineage,
      threadLineageImported.confidence,
    );
    expect(layout.edges.map((e) => [e.edge.kind, e.inferred, e.label])).toEqual(
      [
        ["summarized", true, "LLM 호출 기록 없음"],
        ["decided", false, null],
        ["recorded", true, "LLM 호출 기록 없음"],
        ["compiled", false, null],
      ],
    );
  });

  it("marks the review-to-Thread link a guess when matched only by source", () => {
    const layout = layoutLineage(threadLineage.lineage, {
      review: "by_source",
      llm_call: "exact",
    });
    const recorded = layout.edges.filter((e) => e.edge.kind === "recorded");
    expect(recorded).toHaveLength(3);
    for (const edge of recorded) {
      expect(edge.inferred).toBe(true);
      expect(edge.label).toBe("원본으로 추정한 연결");
    }
    expect(layout.edges.filter((e) => e.inferred)).toHaveLength(3);
  });
});

describe("overview grouping", () => {
  it("asks for each stage's stopped and moving sources only where it has some", () => {
    const asked = boardRequests(summary.stages).map(
      (r) => `${r.stage}:${r.states.join("+")}`,
    );
    const expected = summary.stages.flatMap((stage) =>
      [
        ["failed", "held"],
        ["waiting", "running"],
      ]
        .filter((states) =>
          states.some((s) => stage.counts[s as keyof typeof stage.counts] > 0),
        )
        .map((states) => `${stage.key}:${states.join("+")}`),
    );
    expect(asked).toEqual(expected);
    expect(asked).toContain("summarize:failed+held");
    expect(asked.some((r) => r.startsWith("collect:"))).toBe(false);
  });

  it("sums the five counts over every stage", () => {
    const totals = stageTotals(summary.stages);
    const expected = { waiting: 0, running: 0, done: 0, failed: 0, held: 0 };
    for (const stage of summary.stages)
      for (const key of Object.keys(expected) as (keyof typeof expected)[])
        expected[key] += stage.counts[key];
    expect(totals).toEqual(expected);
    expect(stageTotals([])).toEqual({
      waiting: 0,
      running: 0,
      done: 0,
      failed: 0,
      held: 0,
    });
  });

  it("asks for each Verdict lane that has any on its own", () => {
    expect(verdictRequests(summary.flows.verdicts)).toEqual([
      "received",
      "applying",
      "held",
      "stopped",
      "applied",
    ]);
    expect(
      verdictRequests({
        received: 0,
        applying: 0,
        held: 2,
        stopped: 0,
        applied: 9,
      }),
    ).toEqual(["held", "applied"]);
  });
});

describe("views", () => {
  it("opens details from the query string and writes the same link back", () => {
    for (const view of [
      { kind: "overview" },
      { kind: "source", id: "src_01JF0000000000000000000001" },
      { kind: "thread", id: "thr_01" },
      { kind: "prompt", id: "loom.summary.call" },
    ] as const) {
      const href = viewHref(view);
      expect(viewFromParams(new URL(href, "http://x").searchParams)).toEqual(
        view,
      );
    }
    expect(viewHref({ kind: "source", id: "a b" })).toBe(
      "/pipeline?source=a%20b",
    );
  });
});

describe("durations", () => {
  it("reads as milliseconds, seconds, minutes or hours", () => {
    expect(formatDuration(null)).toBe("—");
    expect(formatDuration(420)).toBe("420ms");
    expect(formatDuration(1250)).toBe("1.3초");
    expect(formatDuration(70000)).toBe("1분 10초");
    expect(formatDuration(120000)).toBe("2분");
    expect(formatDuration(3_900_000)).toBe("1시간 5분");
  });
});
