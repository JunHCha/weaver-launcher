import { useCallback, useEffect, useRef, useState } from "react";
import { failureText } from "../../lib/pipelineApi";

/**
 * Loads `key` again whenever `version` moves. A refresh keeps the last value on
 * screen (and drops a failure only when a later one succeeds); a new key starts
 * empty so one detail never shows another's data.
 *
 * A request in flight is never cut short by a refresh: versions that move
 * while it runs fold into one more request after it ends (with the latest
 * `load`), so a steady stream of events still lets every request finish. Only
 * a new key or unmounting aborts it.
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
  const latest = useRef(load);
  useEffect(() => {
    latest.current = load;
  });
  const flight = useRef<{
    key: string;
    controller: AbortController;
    again: boolean;
  } | null>(null);

  // A new key (or unmounting) abandons the old key's request.
  useEffect(
    () => () => {
      flight.current?.controller.abort();
      flight.current = null;
    },
    [key],
  );

  useEffect(() => {
    if (flight.current?.key === key) {
      flight.current.again = true;
      return;
    }
    const run = () => {
      const entry = { key, controller: new AbortController(), again: false };
      flight.current = entry;
      const { signal } = entry.controller;
      latest
        .current(signal)
        .then(
          (value) => {
            if (!signal.aborted) setState({ key, value, error: null });
          },
          (error: unknown) => {
            if (signal.aborted) return;
            setState((old) => ({
              key,
              value: old.key === key ? old.value : null,
              error: failureText(error, what),
            }));
          },
        )
        .finally(() => {
          if (flight.current !== entry) return;
          flight.current = null;
          if (entry.again) run();
        });
    };
    run();
    // `load` is read through `latest`; reloading follows key, version and retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, version, retry]);
  const current = state.key === key ? state : { value: null, error: null };
  return {
    value: current.value,
    error: current.error,
    retry: useCallback(() => setRetry((n) => n + 1), []),
  };
}
