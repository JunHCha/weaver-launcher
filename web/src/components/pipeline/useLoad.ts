import { useCallback, useEffect, useState } from "react";
import { failureText } from "../../lib/pipelineApi";

/**
 * Loads `key` again whenever `version` moves. A refresh keeps the last value on
 * screen (and drops a failure only when a later one succeeds); a new key starts
 * empty so one detail never shows another's data.
 */
export function useLoad<T>(
  key: string,
  load: (signal: AbortSignal) => Promise<T>,
  version: number | string,
  what?: string,
) {
  const [state, setState] = useState<{
    key: string;
    value: T | null;
    error: string | null;
  }>({ key, value: null, error: null });
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).then(
      (value) => {
        if (!controller.signal.aborted) setState({ key, value, error: null });
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        setState((old) => ({
          key,
          value: old.key === key ? old.value : null,
          error: failureText(error, what),
        }));
      },
    );
    return () => controller.abort();
    // `load` is derived from `key`; reloading follows key, version and retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, version, retry]);
  const current = state.key === key ? state : { value: null, error: null };
  return {
    value: current.value,
    error: current.error,
    retry: useCallback(() => setRetry((n) => n + 1), []),
  };
}
