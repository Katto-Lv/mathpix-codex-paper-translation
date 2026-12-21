# Vertex service-account translation helper

Use `scripts/vertex_translate.py` only after the user has authorized sending this paper to Vertex AI. Creating or testing the Skill does not require a live API call. A `probe` is a real, potentially billed generation request; it is not a credentials-only check.

## Runtime and model choice

- Python 3.10+ and `cryptography` are required for live authentication. The rest uses the standard library. Prefer an existing trusted runtime; verify the dependency before running the paper job.
- Defaults reproduce the requested workflow: `gemini-3.8-flash`, `HIGH`, `global`. These are configurable identifiers, not a promise that every project or region can access that model.
- Check the current [Google model lifecycle](https://cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions) and [thinking configuration](https://cloud.google.com/vertex-ai/generative-ai/docs/thinking) when the model/settings are uncertain. The latter documents the `thinkingLevel` interface; supported levels vary by model. This helper sends `thinkingLevel`, not `thinkingBudget`.
- The requested ID is used literally in the Vertex endpoint. Responses must have one candidate, `finishReason=STOP`, and a matching `modelVersion`. By default, matching accepts the exact ID or the same ID with a three-digit version suffix, reflecting Google's documented numeric model version convention; it does not accept different model/product suffixes such as `-lite` or `-cyber` merely because they share a prefix. If an official model mapping establishes another legitimate version string, supply it explicitly with `--expected-model-version`. Record the supporting source in the run notes. This setting changes the resume fingerprint.
- A failed model probe must not trigger silent model substitution or IAM/billing/project changes. Preserve the result and report the exact status. Authentication success alone does not establish model availability, translation completion or semantic accuracy.

## CLI

Run paths below are placeholders for the current run. Set the PowerShell variable `$vertexServiceAccountPath` to the user-specified external credential file, outside the repository and paper workspace. Always pass it with `--service-account`; the helper has no implicit credential fallback. `--out` aliases `--output`; `--units` aliases `--input`. Run from the Skill directory or use the absolute script path.

```powershell
python -X utf8 scripts/vertex_translate.py probe --service-account $vertexServiceAccountPath --model gemini-3.8-flash --thinking HIGH --location global --out '.\run\probe'
python -X utf8 scripts/vertex_translate.py translate --units '.\run\translation_units.json' --glossary '.\run\glossary.json' --service-account $vertexServiceAccountPath --model gemini-3.8-flash --thinking HIGH --batch-size 4 --out '.\run\translation'
python -X utf8 scripts/vertex_translate.py translate --help
```

The probe output directory must be empty. Its receipt preserves requested ID, returned version, thinking level and response evidence. Each new probe is deliberate; it is not silently reused as evidence for another paper request.

Translate runs sequential batches of four units by default. Use `--batch-size 1` for large units; tune the plan before spending on the full paper. Units should be complete paragraphs, captions, table cells or coherent reference entries selected with TeX structure in mind. Do not mechanically treat every physical TeX line as a complete sentence. The entire shared glossary accompanies each batch, providing consistent context without a separate model conversation.

## Input and output contract

Minimal input:

```json
{
  "units": [
    {"id": "p0001", "source": "A technical sentence."},
    {
      "id": "p0002",
      "source": "The value is $x$.",
      "protected": "The value is ZXQ0000XQZ.",
      "tokens": ["$x$"]
    }
  ]
}
```

`id` must be a unique nonempty string; `source` and optional `protected` are strings. Optional `tokens` is a list of original fragments indexed by the integer inside each `ZXQ...XQZ` marker. Every fragment must appear exactly once in the protected input, and restoring the protected input with that list must reproduce `source` byte-for-character before any authentication or model request. Thus a map that replaces an original `$x$` with `$y$` fails before transmission. Additional unit metadata is permitted and contributes to the binding hash.

When `protected` exists it is sent to the model. The helper compares all marker occurrences in order, including duplicates, omissions and unknown markers. The `ZXQ` and `XQZ` strings are reserved: after valid numeric markers are removed, any remaining occurrence, including a damaged marker such as `ZXQoopsXQZ`, rejects the input or response. With a valid `tokens` list it restores markers in one pass. Without a token list, it leaves the protected translation intact and sets `restored:false` whenever protected input differs from source. The caller must restore and verify it before assembling TeX. No automatic TeX parser or formula protector is supplied by this helper.

A glossary may be a JSON object or array. A useful object shape is:

```json
{"terms":[{"source":"frequency","target":"频率","aliases":[],"acronym":""}]}
```

The final `translations.json` preserves plan order. Each item includes `id`, `translation`, `protected_translation`, `restored`, source/unit/translation hashes, requested and returned model IDs, thinking level and a link/hash to its visible response evidence. The file reports `translation_structure_complete` and `semantic_review:not_performed`, not “paper finished.” Independently check terminology, numbers, cross-references, prose, first-use acronym expansion and final rendered layout.

## Resume and provenance

`manifest.json` binds the exact input and glossary bytes, prompt/schema, model, expected version, thinking, location and execution settings. A changed binding fails before authentication and does not overwrite old results; choose a fresh output directory for a revised plan or terminology review. Completed, unmodified units are never requested again. A fully completed rerun creates no client and makes no OAuth or model calls.

`units/` contains atomic per-unit receipts. `responses/` contains request-attempt status plus the original visible response text, finish reason, model version, usage metadata, response ID and request-body hash. Each event also binds the plan fingerprint, ordered batch IDs, individual source-unit hashes, prompt hash and execution configuration. Resume reconstructs the exact batch request from the current plan and glossary, checks those bindings, parses the original response and compares every receipt's text to the response's matching ID. Editing both translation fields and recomputing a receipt's own hash therefore does not pass verification.

If a crash occurs after a valid `received` response is saved but before unit receipts are written, resume imports those verified results without another generation request. An incomplete, invalid or unbound `received` record yields `response_recovery_blocked`; it is never silently resent. Inspect that evidence and use a deliberate fresh run when repair is required. These local hashes and comparisons establish content consistency, not a cryptographic signature against an attacker rewriting every evidence file.

Thought parts, signatures, JWTs, access tokens and credential contents are not persisted. `state.json` records accepted count and stopping status. Keep these evidence files with the run, but keep private credentials outside the run and deliverable archive.

Only one process may write one output directory. The atomic `.translation.lock` prevents concurrent duplicate calls. If a process is killed, first verify it is no longer running before removing its stale lock. Inspect any `in_flight` attempt: the request may have reached Google even if no response was saved.

## Transport, failures and stopping

The service-account private key signs a JWT in memory. OAuth goes only to `https://oauth2.googleapis.com/token`; generation goes only to Google's constructed global or regional `aiplatform.googleapis.com` endpoint. A credential file's `token_uri` cannot redirect the request, and HTTP redirects are disabled. Existing system proxy settings may supply transport, but the application destination remains the official endpoint. See [Google's service-account OAuth protocol](https://developers.google.com/identity/protocols/oauth2/service-account#httprest) and [generateContent request/response reference](https://cloud.google.com/vertex-ai/generative-ai/docs/model-reference/inference).

- HTTP 400, 401, 403 and 404 stop immediately; no role, API-enablement or model change is attempted.
- HTTP 429 and 5xx retry with a short bounded backoff, at most three attempts by default (`--max-attempts`, maximum five). Invalid or incomplete model output is not automatically submitted repeatedly.
- A timeout, dropped connection or unreadable response is recorded as an unknown outcome and stops. It is not success and is not automatically retried. Inspect the attempt before an explicit `--retry-uncertain` rerun, which may duplicate a billed request.
- `MAX_TOKENS`, missing/duplicate/out-of-order IDs, altered markers or unexpected model version reject the batch. Use the saved visible response to decide whether to split the plan, fix protection or revise a documented setting in a fresh run.
- The helper logs status codes and safe local diagnostic messages, never remote HTTP error bodies that might echo sensitive values.

Run the included offline checks without credentials or paid APIs:

```powershell
python -X utf8 -m unittest discover -s scripts -p test_vertex_translate.py -v
```

Tests exercise meaningful resume, failure, token-preservation and endpoint restrictions. They use temporary synthetic inputs and a temporary generated RSA key with a mocked transport; they do not prove current project access or translation quality.
