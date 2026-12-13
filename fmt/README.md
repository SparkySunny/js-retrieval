# js-retrieval/fmt

A hygiene layer for deep-reading big minified JS bundles. It splits a bundle at AST module
boundaries (webpack factories / top-level statements), prettier-formats each unit, verifies the
result deterministically, optionally injects cheap-model semantic annotations, and indexes the
formatted tree into the [js-retrieval](../) FTS/vector index. The original
evidence is never modified — every artifact lands in a separate `-fmt` tree, and both forms stay
retrievable.

**Agent surface lives in the js-retrieval MCP** (`format_bundle` / `verify_tree` /
`annotate_start` / `annotate_status` — subprocess wrappers around this CLI; tree/source paths
are relative to `roots/`, annotate runs detached and resumable). This CLI remains for manual
batches and debugging.

## Requirements

- Python ≥ 3.10 (stdlib only for `format`/`verify`/`annotate`)
- Node.js with the deps in [node/](node/) (`prettier`, `@babel/parser`) — `npm install` there
- The js-retrieval repo this `fmt/` directory lives in (parent of `fmt/`): its extractor does
  the AST splitting and `index` imports `js_retrieval.index_root`. Non-default locations: set
  `JS_FORMAT_JS_RETRIEVAL_DIR=/path/to/js-retrieval`
- `annotate` additionally needs credentials for any Anthropic-compatible endpoint (stdlib
  HTTP, no claude CLI, no Node)

## Model access — bring your own key

`annotate` calls `/v1/messages` directly. Every user supplies their own credentials at run
time; nothing is baked into the repo:

- `ANTHROPIC_API_KEY` — x-api-key auth, or `ANTHROPIC_AUTH_TOKEN` for bearer-token gateways
  (both may be set; both headers are sent)
- `ANTHROPIC_BASE_URL` — endpoint override (default `https://api.anthropic.com`)
- `JS_FORMAT_MODEL` — default model (the `--model` flag overrides; default `haiku`)

## Quickstart

```bash
py=mcp/js-retrieval/.venv/Scripts/python.exe   # index needs js_retrieval; use it for everything

python fmt_cli.py format   --source mcp/js-retrieval/roots/<domain>/<app>/main.js
# tree defaults to roots/<domain>/<app>-fmt/; explicit: --tree <dir>  rebuild: --force

python fmt_cli.py verify   --tree mcp/js-retrieval/roots/<domain>/<app>-fmt   # re-check from disk

python fmt_cli.py annotate --tree ...-fmt --workers 4        # cheap model, resumable
python fmt_cli.py annotate --tree ...-fmt --limit 5 --dry-run   # preview prompts, no calls

python fmt_cli.py index    --tree ...-fmt                     # into the shared js-retrieval index
python fmt_cli.py status   --tree ...-fmt                     # per-bundle overview
```

## Directory contract

```
roots/<domain>/<app>-fmt/<bundle>/
  _manifest.json      version ledger: source path+sha256, per-unit span/fmt/annot state, gaps, stats
  m<module-id>.js    webpack modules (numeric ids zero-padded to 4; string ids → safe names)
  c<seq>.<symbol>.js non-webpack top-level statement units
  _residue/r*.js     verbatim gap chunks (> 32 UTF-16 units; smaller gaps are inlined in the manifest)
  seg*.js            unparseable sources only: overlapping segments, default 256 KB / 4 KB overlap
```

Each module file carries provenance headers:

- `/* @fmt {"src","sha16","span","kind","mid","refs","symbol"} */` — deterministic provenance
  (source file, source sha16, UTF-16 span)
- `/* @doc ... */` — the unit's original leading comment, if any
- `/* @annot {"model","date"} ... */` — four-line model annotation: `summary` / `exports` /
  `apis` / `notes`

## Guarantees (all enforced by `verify`)

- **Nothing lost.** Unit spans + gaps tile [0, source length) exactly; gap chunks are byte-identical
  to the source slices.
- **Nothing changed.** Every formatted unit passes value-level AST equivalence against its original
  slice (positions/comments/raw exempt). Units where prettier output fails equivalence fall back to
  verbatim, with the reason recorded per unit.
- **Nothing half-written.** Prettier failure, equivalence failure, or out-of-bounds/overlapping
  spans abort before any artifact is produced. The manifest binds the tree to the source sha256 —
  if the source changes, the whole tree is stale.
- **Originals are read-only.** `format` never writes into the source tree; `--force` only deletes
  trees that carry a `_manifest.json`.

**Dual-form retrieval.** Structural queries (module_id / refs) hit the original tree; deep reading
hits the formatted tree. The `@fmt` header (src + sha16 + span) is the reconciliation key between
the two — every conclusion stays attributable to a specific source version.

## Design notes

- **AST equivalence judge.** Both sides parse with the same permissive babel config; comparison
  ignores location/comment/`raw` keys. Anonymous factory expressions are wrapped `(expr);` for
  prettier, then normalized (File → Program → single-ExpressionStatement unwrap) so both shapes
  compare structurally.
- **Chain flattening whitelist: `&& || | & ^` only.** Compressors emit right-associated nested
  chains; prettier flattens them. For these operators the rewrite is provably identical (each
  operand evaluated exactly once, order preserved). `+`/`*` are **not** exempt — float and string
  concat semantics can genuinely change — and prettier preserves those parens anyway.
- **U+2028/U+2029 are not line delimiters.** `JSON.stringify` doesn't escape them, and Python's
  `splitlines()` splits on them — frame line-JSON strictly with `split("\n")` / `readline()`.
- **Residue parse errors are by design.** `_residue/*.js` are byte chunks across syntax boundaries;
  the indexer parks them in raw fallback chunks. They stay greppable.
- **Annotations are hints, not evidence.** Model output is a lead for the analyst; cite it with the
  `@fmt` provenance (source sha + span), never as a finding on its own.

## Hardening

- **Header `*/` injection scrubbed.** Module ids are arbitrary strings and the extractor emits
  them verbatim — an id containing `*/` would terminate the `@fmt` comment early and leak garbage
  bytes into the code area. All string values are scrubbed before the header is serialized
  (non-string values like span/refs integers pass through untouched).
- **Destructive-path guards.** `format` refuses a `--tree` that is the source or an ancestor of it,
  and refuses to delete a non-empty directory without a `_manifest.json` — even with `--force`.
- **Worker watchdog.** Each request to the Node worker is capped at 600 s; a hung worker is killed
  instead of hanging the pipeline.
- **Combined fmt+equiv roundtrip.** The worker self-checks equivalence in the same response,
  halving protocol traffic; `verify` still re-judges independently from the files on disk.

## Tests

14 cases: format/verify roundtrip, astral-character (UTF-16) offsets, AST tamper detection, missing
residue + orphan detection, stale source, header-injection scrub, tree/source overlap refusal,
unmanaged-dir deletion refusal, top-level splitting, segment fallback, annotation injection +
refresh, worker equivalence edges (chain flattening, `+` not flattened), U-16 slicing, and index
integration with dual-form hits.

```bash
mcp/js-retrieval/.venv/Scripts/python.exe tests/test_fmt.py
```

## Performance

`annotate --workers 4` covers roughly 1–2 modules per second per worker against a nearby
endpoint — a ~700-unit bundle lands in ~10–15 min. The bottleneck is endpoint latency and rate
limits, not local compute, so `--workers` scales linearly until the endpoint throttles.

Transient failures self-heal: each unit retries in-process with a doubled token budget
(thinking-first models can burn the whole budget on reasoning), HTTP 429/5xx back off and retry,
and a unit that still fails is recorded as `failed` in the manifest — re-running `annotate`
retries only the failed units, never touching the ones already done.
