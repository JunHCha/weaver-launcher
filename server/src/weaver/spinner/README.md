# Spinner

`Spinner.spin(source, reprocess=False)` is the one-shot Source → Script API.
It reads payloads only through `SourceLocator.locate`, checks the archived Source
and SHA-256, and decodes UTF-8 without newline conversion.

- `text/kakao`: existing `parse_kakao` adapter, no revision.
- `text/share_text`: original complete text and one Segment, no revision.
- `text/webex`: versioned internal JSON bundle, deterministic message ordering and
  one Segment per message, no LLM/revision. See [Webex bundle contract](webex.md).
- `text/call`: uses the built-in `GalaxyCallParser` for Galaxy scripts (#56), then, only when the text is longer than
  `revision_threshold` (default 0 = always; runtime: Loom's 30000), an
  injected `Reviser` (production: `LlmReviser(client)`). The manifest's
  `hints.counterpart` becomes `ReviseHints.counterpart`. Only speech Segments
  (speaker present, nonblank text) are sent to the LLM; headers, notice, title,
  blank/unknown lines and the separators between Segments pass through verbatim.
  Revision wire format 2 (`spinner.revise.v2`) allows `start` with a null `end`
  like Segment; `revision_to_thread` restores original separators instead of
  joining with `\n` and rejects changed structural Segments.
- `fleece` and unused channels fail explicitly. Audio capture is not supported.
  Calls at or below the threshold stay parsed: Loom corrects their segments in
  the same call as the summary and stores the result with `Spinner.save_revised`.
  `TextSpinner` likewise refuses call scripts rather than treating them as prose.

```python
spinner = Spinner.from_config(
    archive,
    settings,
    configuration_version="galaxy-parser1:model-id:spinner.revise.v2",
    reviser=LlmReviser(client),
)
thread = spinner.spin(source)
```

`TextParser.parse(source, text) -> Script` is the replacement boundary for each
channel; `parsers={"call": custom_parser}` overrides the built-in Galaxy parser.
No live LLM client is constructed implicitly. Callers
supply `configuration_version` for engine settings not advertised by adapters.
The stored key appends a SHA-256 fingerprint of that caller version, timezone key,
built-in `PARSER_VERSION`, revision `PROMPT_VERSION` and `FORMAT_VERSION`, and the
`(channel, version)` of every installed parser plus the reviser `version` (absent
means unversioned). Installing the default `call` parser therefore changed the key
for every channel, including `kakao` and `share_text`, once: their existing
checkpoints are recomputed on first use (intended; results are deterministic and
no LLM is involved for those channels). `LlmReviser.version` includes the
prompt content and production model identifier; custom clients can advertise their
own `version`. Bump the built-in parser constant when parsing rules change and an
adapter's version when its behavior changes. Unversioned adapters remain supported
and require a caller version bump. Versions retain independent results in PostgreSQL (`spinner_result`, attempts in `spinner_attempt`); a Source identity mismatch is an error.

PostgreSQL stores original Source metadata, parsed Script checkpoints, complete
Scripts and stage attempts. Completed results become visible in one
transaction with the successful revision attempt. A crash after that commit reuses the
result without another LLM request; a crash before commit leaves neither success
nor a complete result. A response lost before commit can still require another
request. Parsing commits with its successful attempt before revision, so failed
revisions and process restarts reuse that checkpoint. `reprocess=True` clears only the current version's parsed
and complete values before starting; attempt history and other versions remain.
Spins run only in the single worker process (ADR-054), one job per Source at
a time, with LLM calls serialized by the worker's LLM mutex; no file lock is
taken and no database transaction stays open while the reviser runs. Attempts
a dead worker left `running` are marked `interrupted` by `recover()` at the next
worker start. Readers may inspect attempts while
a stage commits. A missing state root is created with mode 0700. Archived payloads are opened with `O_NOFOLLOW`.

`[spinner]` has `max_attempts=3`, `backoff_seconds=0.25`, and
`max_backoff_seconds=4`. Only `SpinnerTransientError` requests bounded exponential
retries. All `LlmError` exceptions propagate immediately: LlmClient owns its own
retry policy. Invalid inputs, adapter results and other exceptions fail once.
No synchronous parser timeout is forced. A subsequent `spin` starts a new bounded
retry sequence and reuses a successful parsing checkpoint.

The `attempts` table records `parse`, `revise`, per-attempt `total`, and the entire
`spin` duration (including backoff) using an injectable
monotonic clock. `spin` uses attempt zero; stage attempts use one-based numbers.
Durations are nested observations, not additive LLM cost or latency records.
Control-flow exceptions such as KeyboardInterrupt/SystemExit are interrupted,
not permanent failures. Orphaned running entries are marked when a worker
starts (`recover()`, before any job is claimed); elapsed time after a process death is unknown (`NULL`). Adapter ValidationErrors
are replaced by the content-free `SpinnerError("invalid_adapter_thread")`.
Logs carry identifiers, stage, status and timings, never payloads, counterpart hints or exception messages.
The worker's `source.interpret` job calls `spin` (`weaver.work.sources`).
