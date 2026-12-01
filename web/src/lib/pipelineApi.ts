// Client for GET /api/pipeline/*. Every list and trace omits bodies; only
// `content` returns source text, Script, drafts and verdict inputs, so it
// sends the session token and opts out of the HTTP cache like the server does.
// (`thread` also returns the opened Thread's own Fabric record, as the
// existing /api/threads does.)
import type {
  PipelineSummary,
  PromptDetail,
  PromptList,
  SourceContent,
  SourcePage,
  SourceTrace,
  StageKey,
  StageState,
  ThreadDetail,
  VerdictPage,
  VerdictState,
} from "./pipeline";

export class PipelineApiError extends Error {
  constructor(readonly status: number) {
    super(`API ${status}`);
  }
}

async function get<T>(
  path: string,
  signal?: AbortSignal,
  init?: RequestInit,
): Promise<T> {
  const response = await fetch("/api/pipeline" + path, { ...init, signal });
  if (!response.ok) throw new PipelineApiError(response.status);
  return response.json() as Promise<T>;
}

type Param = string | number | null | undefined;

/** A repeated parameter (`state=a&state=b`) matches any of its values. */
function query(params: Record<string, Param | readonly Param[]>) {
  const search = new URLSearchParams();
  for (const [key, given] of Object.entries(params))
    for (const value of Array.isArray(given) ? given : [given])
      if (value !== null && value !== undefined && value !== "")
        search.append(key, String(value));
  const text = search.toString();
  return text ? "?" + text : "";
}

const id = (value: string) => encodeURIComponent(value);

export const pipelineApi = {
  summary: (signal?: AbortSignal) => get<PipelineSummary>("/summary", signal),
  sources: (
    filter: {
      stage?: StageKey;
      state?: StageState | readonly StageState[];
      cursor?: string | null;
      limit?: number;
    },
    signal?: AbortSignal,
  ) => get<SourcePage>("/sources" + query(filter), signal),
  source: (sourceId: string, signal?: AbortSignal) =>
    get<SourceTrace>(`/sources/${id(sourceId)}`, signal),
  async content(sourceId: string, signal?: AbortSignal) {
    const session = await fetch("/api/session", { signal, cache: "no-store" });
    if (!session.ok) throw new PipelineApiError(session.status);
    const { token } = (await session.json()) as { token: string };
    return get<SourceContent>(`/sources/${id(sourceId)}/content`, signal, {
      cache: "no-store",
      headers: { "X-Weaver-Token": token },
    });
  },
  prompts: (signal?: AbortSignal) => get<PromptList>("/prompts", signal),
  prompt: (promptId: string, signal?: AbortSignal) =>
    get<PromptDetail>(`/prompts/${id(promptId)}`, signal),
  thread: (threadId: string, signal?: AbortSignal) =>
    get<ThreadDetail>(`/threads/${id(threadId)}`, signal),
  verdicts: (
    filter: {
      state?: VerdictState | readonly VerdictState[];
      cursor?: string | null;
      limit?: number;
    },
    signal?: AbortSignal,
  ) => get<VerdictPage>("/verdicts" + query(filter), signal),
};

/** Screen text for a failed request; 404 while the server lacks the API. */
export function failureText(
  error: unknown,
  what = "파이프라인 정보를",
): string {
  if (error instanceof PipelineApiError) {
    if (error.status === 404)
      return `${what} 찾을 수 없습니다. 서버가 이 기능을 아직 제공하지 않을 수 있습니다.`;
    if (error.status === 401 || error.status === 403)
      return "세션이 만료되었습니다. 화면을 새로 고치세요.";
    if (error.status === 503)
      return "서버가 바쁩니다. 잠시 후 다시 시도하세요.";
    return `불러오지 못했습니다 (HTTP ${error.status}).`;
  }
  return "서버에 연결할 수 없습니다.";
}
