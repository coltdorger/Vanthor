# ADR-0023: The Amazon Bedrock adapter, on the Converse API with a bearer key

- **Date:** 2026-12-03
- **Status:** Proposed
- **Deciders:** founder (merging the pull request accepts it), claude

## Context

The founder wants to try Amazon's newest models, and Amazon serves them through Amazon Bedrock.
At re:Invent 2026 (1 December 2026) Amazon released **Ergo** (`amazon.ergo-1.0`), an open-weight
mixture-of-experts coding and agent model with a 1M-token context, served only through
cross-region inference profiles (`us.amazon.ergo-1.0`, `global.amazon.ergo-1.0`). Amazon's older
Nova family is also on Bedrock. Bedrock offers several APIs: InvokeModel (a different body per
vendor), **Converse** (one body for every model, with tool use), and an OpenAI-compatible Chat
Completions endpoint.

Bedrock accepts two kinds of credentials: AWS access keys, which sign every request (SigV4), and
**Bedrock API keys**, which are sent as `Authorization: Bearer ...`. A short-term API key lasts up
to 12 hours and is limited to one region. A long-term key is meant for exploration only.

Constraints: providers live in `gateway/` and never import the runtime, model output is untrusted,
adapters classify failures and never retry (ADR-0011), a new runtime dependency needs the founder,
and no AWS account is available while this is written, so everything is tested offline.

## Decision

1. Add `gateway/bedrock.py`, a `BedrockProvider` that calls
   `POST {endpoint}/model/{model-id}/converse`, where the endpoint is
   `https://bedrock-runtime.{region}.amazonaws.com`.
2. Authenticate **only with a Bedrock API key**, read from `AWS_BEARER_TOKEN_BEDROCK` (the name
   AWS's own tools use). No SigV4 and no `boto3`, so VANTHOR gains **no dependency**: the request
   is one JSON POST over the Ollama adapter's standard-library transport.
3. `complete()` only. Converse streaming uses AWS's binary event-stream framing, which is a separate
   piece of work. The runtime already falls back to `complete()` for a provider that cannot stream.
4. Mapping: tool results become `toolResult` blocks in a user turn, adjacent same-role turns are
   merged (Converse wants them to alternate), `reasoningContent` blocks are dropped (VANTHOR has no
   type for reasoning yet, like ADR-0014), and a guardrail or content-filter stop is a
   non-retryable `ProviderError`. Unknown blocks and stop reasons are `InvalidModelResponse`.
5. A new `VANTHOR_MAX_OUTPUT_TOKENS` (default 1024, as before) because Ergo's reasoning is always on
   and Amazon recommends at least 8192 output tokens for it.

## Alternatives considered

| Option | Why not |
|---|---|
| `boto3` with SigV4 | A large new runtime dependency, and it encourages long-lived account-wide access keys on a laptop. Can be added later as an optional extra if a person needs IAM roles |
| The OpenAI-compatible endpoint | Would make sense once VANTHOR has an OpenAI adapter. Converse is Bedrock's own stable API and covers every Bedrock model |
| InvokeModel | A different body for every vendor's model |

## Consequences

- Every Converse model (Ergo, Nova, and the other vendors' models on Bedrock) works with one
  adapter. Model IDs are passed through unchanged, including cross-region prefixes.
- A person with only access keys has to create a Bedrock API key first.
- Short-term keys expire after at most 12 hours: a long run can start failing with HTTP 403.
- The adapter imports two private helpers from `gateway/ollama.py`. Moving the transport into a
  shared module is a follow-up refactor.
- Bedrock is a hosted provider. Forge's rule for code sent to hosted providers (ADR-0022,
  decision 5) applies to it like any other non-local provider.

## Security implications

- The key is a `SecretStr`, is put only in the `Authorization` header, is scrubbed from any text
  Bedrock sends back before it is quoted in an error, and never appears in a `repr`.
- `AWS_BEARER_TOKEN_BEDROCK` is a reserved variable: it can never be mapped to a plugin as a secret.
- The region is validated against the shape of an AWS region name, because it becomes part of a
  host name. An endpoint override must be HTTPS unless it is a loopback host. Like the other
  adapters, it follows no redirects and ignores proxy variables.
