// The server-generated dashboard examples use only the enum values the
// client types declare (tsc checks their shape; JSON imports widen enums),
// and the topics the dashboard listens for are the server's.
import { describe, expect, it } from "vitest";
import {
  promptDetail,
  prompts,
  sourcePages,
  sourceTraces,
  summaries,
  threadDetails,
  topics,
  verdicts,
} from "../test/fixtures/pipeline";
import {
  CHANNELS,
  EDGE_KINDS,
  GATE_STATES,
  HOLD_REASONS,
  JOB_STATES,
  LLM_CALL_CONFIDENCES,
  NODE_KINDS,
  PIPELINE_TOPICS,
  REVIEW_CONFIDENCES,
  STAGE_GROUPS,
  STAGE_KEYS,
  STAGE_STATES,
  THREAD_ORIGINS,
  VERDICT_ACTIONS,
  VERDICT_STATES,
  type JobRef,
} from "./pipeline";

function within(values: readonly string[], value: string | null): void {
  if (value !== null) expect(values).toContain(value);
}

function job(ref: JobRef): void {
  within(JOB_STATES, ref.state);
  within(HOLD_REASONS, ref.hold_reason);
}

describe("pipeline examples", () => {
  it("summaries name every stage in order with known groups and counts", () => {
    for (const summary of summaries) {
      within(GATE_STATES, summary.gate.state);
      expect(summary.stages.map((s) => s.key)).toEqual([...STAGE_KEYS]);
      for (const stage of summary.stages) {
        within(STAGE_GROUPS, stage.group);
        expect(Object.keys(stage.counts).sort()).toEqual(
          [...STAGE_STATES].sort(),
        );
      }
      expect(Object.keys(summary.flows.verdicts).sort()).toEqual(
        [...VERDICT_STATES].sort(),
      );
      expect(Object.keys(summary.jobs.held_by_reason).sort()).toEqual(
        [...HOLD_REASONS].sort(),
      );
    }
    expect(summaries.map((s) => s.gate.state)).toEqual(["open", "closed"]);
  });

  it("source rows use known channels, stages and states", () => {
    for (const page of sourcePages) {
      for (const row of page.items) {
        within(CHANNELS, row.channel);
        expect(Object.keys(row.stages)).toEqual([...STAGE_KEYS]);
        for (const state of Object.values(row.stages))
          within(STAGE_STATES, state);
        if (row.current) {
          within(STAGE_KEYS, row.current.stage);
          within(STAGE_STATES, row.current.state);
        }
      }
    }
  });

  it("traces use known stages, job states and verdict values", () => {
    for (const trace of sourceTraces) {
      within(CHANNELS, trace.source.channel);
      expect(trace.stages.map((s) => s.key)).toEqual([...STAGE_KEYS]);
      for (const stage of trace.stages) {
        within(STAGE_GROUPS, stage.group);
        within(STAGE_STATES, stage.state);
        for (const attempt of stage.attempts)
          within(STAGE_STATES, attempt.state);
      }
      trace.jobs.forEach(job);
      for (const call of trace.llm_calls) within(STAGE_KEYS, call.stage);
      for (const revision of trace.review?.revisions ?? []) {
        if (revision.verdict) {
          within(VERDICT_ACTIONS, revision.verdict.action);
          within(VERDICT_STATES, revision.verdict.state);
        }
      }
    }
  });

  it("prompts belong to known stages", () => {
    for (const prompt of [...prompts.items, promptDetail])
      within(STAGE_KEYS, prompt.stage);
  });

  it("lineage uses known origins, node and edge kinds and confidences", () => {
    for (const detail of threadDetails) {
      within(THREAD_ORIGINS, detail.origin);
      within(REVIEW_CONFIDENCES, detail.confidence.review);
      within(LLM_CALL_CONFIDENCES, detail.confidence.llm_call);
      for (const node of detail.lineage.nodes) {
        within(NODE_KINDS, node.kind);
        within(VERDICT_ACTIONS, node.action);
        within(VERDICT_STATES, node.state);
      }
      for (const edge of detail.lineage.edges) within(EDGE_KINDS, edge.kind);
    }
  });

  it("listens for exactly the server's topics", () => {
    expect([...PIPELINE_TOPICS]).toEqual(topics.topics);
    for (const topic of topics.not_yet_published)
      expect(PIPELINE_TOPICS).toContain(topic);
  });

  it("verdicts use known actions, states and hold reasons", () => {
    for (const verdict of verdicts.items) {
      within(VERDICT_ACTIONS, verdict.action);
      within(VERDICT_STATES, verdict.state);
      within(HOLD_REASONS, verdict.hold_reason);
      if (verdict.job) job(verdict.job);
    }
  });
});
