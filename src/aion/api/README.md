# aion.api

Low-level Aion control-plane API access. It includes a websocket GraphQL client
generated with [gql](https://gql.readthedocs.io/) and
[ariadne-codegen](https://ariadnegraphql.org/docs/ariadne-codegen), plus REST
configuration helpers used by the subpackages above it.

Always installed: it is part of the base `pip install aionto-sdk`, and no extra
adds anything to it.

Settings are managed by
[Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
and read from the process environment.

The client authenticates with the Aion API using a `client_id` and `client_secret`.
A JWT is obtained by POSTing these values to `/auth/tokens`. The returned token is
passed to the websocket endpoint `/ws/graphql` via the `token` query parameter.
These credentials must be supplied via the `AION_CLIENT_ID` and `AION_CLIENT_SECRET`
environment variables. The token is refreshed automatically when it expires.

The JWT manager's `get_token()` and `get_token_sync()` return a usable token or raise
`AionAuthenticationError`. Catch `AionCredentialsNotConfiguredError` for missing credentials,
`AionCredentialsRejectedError` when Aion rejects them, or `AionTokenUnavailableError`
when issuance can be retried. These errors are available from `aion.api`.
A 401 from the token endpoint suppresses further exchanges until the authentication state is reset.

## Usage

To use this client in another project, first set your credentials as environment
variables:

```bash
export AION_CLIENT_ID="your-client-id"
export AION_CLIENT_SECRET="your-secret"
```

Connection settings such as host and port are configured via environment variables.
You can set `AION_API_HOST` to point the client at another host. The `aion` CLI loads a `.env`
from the directory it runs in before any command starts:

```
AION_CLIENT_ID=your-client-id
AION_CLIENT_SECRET=your-secret
AION_API_HOST=https://api.aion.to
```

Code that uses the client without the CLI reads the process environment only; load
such a file yourself first, for example with python-dotenv's `load_dotenv()`.

## REST Endpoints

The REST helpers target these control-plane endpoints:

| Endpoint | Purpose |
|---|---|
| `POST /auth/tokens` | Exchanges Aion client credentials for an API token. |
| `GET /v1/models` | Lists model-service catalog entries available through Aion. |
| `GET /v1/models/{model}` | Retrieves one model-service catalog entry. |
| `POST /alpha/decisions` | Evaluates named questions using the experimental Decisions API. |
| `POST /v1/chat/completions` | Creates a model-service chat completion, including streaming responses when requested. |
| `POST /files?purpose=AgentArtifact` | Creates protected agent output. |
| `POST /files?purpose=OrganizationArtifact` | Creates a workspace-owned artifact. |
| `GET /files?purpose=AgentArtifact` | Lists retained files with scoped pagination and filename search. |
| `PUT /files/{fileId}` | Replaces a File under an exact version/revision fence. |
| `PATCH /files/{fileId}` | Creates a metadata version without changing bytes. |

On artifact creation or replacement, `file_name` accepts a workspace-relative
path such as `reports/sales/stats.csv`. A plain filename creates a file at the
root or preserves the current folder on replacement.

`AionFileClient` accepts any asynchronous bearer-token source, including user
sessions and Connect tokens. It forwards runtime attribution unchanged for
callbacks. `upload_prepared` executes a File MCP upload descriptor with caller-
supplied bytes, checks the configured API origin and File route, and never
follows redirects. Public File contracts and examples are in the
[File Service docs](https://docs.aion.to/docs/resources/file-service).

### Callback headers

Model and MCP clients use the current request's signed carrier. A per-request
carrier must match any carrier supplied by the runtime. A fixed client default
cannot select attribution for a later invocation. Duplicate and empty carriers
and principal selectors raise `AionAuthenticationError`. The retired caller ID
is discarded.

### Model traces

The SDK model clients inject the current OpenTelemetry span's W3C
`traceparent` and its optional `tracestate` at request time. Without an
active span, a valid A2A traceability carrier can supply the parent. An
explicit model request parent takes precedence. The SDK does not copy
baggage from the inbound request. Model client hooks remove trace context
on redirects away from the configured origin.

Managed model and MCP calls return the current request's opaque
`Aion-Usage-Attribution` carrier alongside the W3C parent. Aion checks
the signed stage and trace before associating a callback with a behavior.
The SDK drops HTTP baggage, including explicitly supplied baggage. Each
invocation resolves its own carrier, even on a shared streaming client.

### Decisions

`create_decision` and `create_decision_async` wrap a caller-owned OpenAI client
configured for Aion. They select the alpha endpoint on the configured host,
attach current request attribution, and disable additional SDK retries for the
call. The client retains its credentials, timeout and lifecycle. The async helper
accepts `AsyncOpenAI`; build it with `AsyncOpenAI(**aion_openai_config().async_openai_kwargs())`.
Both configurations install origin-scoped request attribution and callback error handling.
The synchronous OpenAI client resolves a callable bearer on each sending
thread. Explicit API keys and request authorization headers take precedence.
Managed LangChain clients always refresh the configured provider's bearer.
A custom HTTPX client passed via `http_client=…` supplies its own attribution
and response hooks. One bearer hook on the shared pool routes requests to
their live OpenAI configurations. Closing OpenAI closes the supplied client.

Concurrent first responses in OpenAI 2.54.0 with Pydantic 2.13.5 can fail
while building response schemas. If affected, set
`DEFER_PYDANTIC_BUILD=false` before importing `openai` to build them at
import time. Aion leaves that process-wide startup choice to the application.

Import the helpers and their request and answer types from `aion.api.decisions`:

```python
from aion.api.decisions import (
    DecisionRequest,
    DecisionResponse,
    create_decision,
    create_decision_async,
)
```

The helpers preserve the named-question JSON contract. Aion performs runtime
validation.
They do not require a native OpenAI Decisions resource. Install `openai` when
using these helpers; importing the base Aion SDK does not require it.

See [Decisions](https://docs.aion.to/docs/resources/model-service/decisions)
for executable examples, media limits and response pricing.

### Files

`AionFileClient` obtains a current bearer token and, inside an Aion runtime
request, forwards its opaque usage-attribution carrier. The server verifies its
executor and checks current authority. Without a carrier, deployment credentials
let the server resolve the deployment's current daemon and payer.

An outage while obtaining the token for a protected read raises `ConversationFileUnavailableError`.
The model helpers fail the request so it can be retried with the file. A 401 or 403 from the content
endpoint raises `ConversationFileForbiddenError`. Model preparation raises `ModelFileForbiddenError` before sending the request.
HTTP 413 reports the storage service's size limit. A local byte-limit error carries the configured limit.

```python
from aion.api import AionFileClient

async with AionFileClient() as files:
    uploaded = await files.create_agent_artifact(
        b"message attachment",
        organization_id="organization-id",
        file_name="message.txt",
        media_type="text/plain",
    )
    shared = await files.create_read_grant(
        uploaded["id"], uploaded["versionId"], ttl_minutes=60,
    )
```

Use `create_profile_image` for avatar/background uploads, `get_metadata`
for safe current facts, and `renew_retention` with a required absolute
timezone-aware deadline or explicit `None`. A grant does not renew storage.
See [File Service](https://docs.aion.to/docs/resources/file-service) for the
owner, permission, and retention contract.

## Control-plane addressing

Use `CapabilitySubject`, `CapabilityReference`, `PrincipalSelector`, and
`AionControlPlanePaths` when constructing A2A or MCP control-plane requests.
`CapabilityReference` is the SDK-level address shape for capability URLs:
optional subject, capability kind, and capability-key selector. A missing key
selects the primary capability for that subject and kind; it is not encoded as
the literal string `"primary"`. Subjectless system MCP references should be
keyed; `CapabilityReference.global_mcp()` selects the built-in metatools key
and resolves to `/mcp/capabilities/mcp.aion.metatools`.

```python
from aion.api import (
    AionControlPlanePaths,
    CapabilityReference,
    CapabilitySubject,
    CapabilitySubjectSource,
    RuntimeCapabilityReference,
)

subject = CapabilitySubject.environment("agent-environment-id")
paths = AionControlPlanePaths()

primary_mcp_url = paths.capability_url(CapabilityReference.primary_mcp(subject))
twitter_mcp_url = paths.capability_url(
    CapabilityReference.mcp(subject, key="mcp.twitter.distribution")
)
a2a_url = paths.capability_url(CapabilityReference.primary_a2a(subject))

runtime_mcp_reference = RuntimeCapabilityReference.primary_mcp(
    CapabilitySubjectSource.INCOMING_DISTRIBUTION
)
```

Capability subjects select the destination. Callback authority and usage
attribution come from the request carrier or authenticated credentials.

## Development

Install the project from the repository root and run this subpackage's tests:

```bash
poetry install -E langgraph-server -E adk-server --with dev
make tests-unit TEST_PATHS="tests/unit/api"
```

To regenerate the Python classes for the GraphQL API run:

```bash
poetry run ariadne-codegen client
```

SDK callbacks keep the Version bearer and forward `Aion-Usage-Attribution`.
For skill installation and file upload lookups, the authenticated GraphQL
client sends the current request's carrier in the `usageAttribution` argument.
Direct GraphQL callers can supply that argument on HTTP or WebSocket.
On HTTP, supply either the argument or the attribution header.
Use deployment credentials for callbacks; the API resolves their authority.
Capability subjects still address the destination; they do not select authority.

Malformed or conflicting usage carriers fail before the request is sent.

When a request has no usage carrier, callbacks send no attribution header.
This also applies to anonymous sessions and application-authenticated requests.
Aion resolves the deployment's current daemon for all three usage roles and its
organization as payer. The SDK does not infer billing attribution from the incoming
bearer, cache an assignment, or use the caller's bearer for these calls.
Without deployment credentials, a guest session cannot access metered APIs.

`AionDaemonIdentityRequired` (also exported from `aion.core.exceptions`) carries
the stable `daemon_identity_required` code and `retryable = False`. Assign a
daemon in the deployment/agent environment Identity tab before retrying; the
message names the resource Aion reports as missing it, such as the deployment
and its id. Model
and MCP adapters preserve this configuration error; successful response streams
are not buffered for error inspection. Model helpers default to no transport
retry, so missing configuration is not disguised by repeated connection attempts.

File create/replace and GraphQL A2A subscriptions use the same callback scope.
GraphQL carries the exclusive input in `serviceParameters.additional`; it does
not need an independent `principal` argument. File replacement still requires
its normal update permission and revision fence. Artifact uploads may omit
`organization_id`: Aion derives it from verified callback attribution or the
deployment's current payer. An explicit organization must match that payer.
With an agent identity client, omit both `organization_id` and
`agent_identity_id` to upload under that identity in its owning workspace.
Explicit values must match the credential. The usual File permissions apply.

The Aion storage backend obtains an exact-version grant after upload. A stored
part keeps the version's protected content address, which carries no credential
and works only with authorization; the grant is the receipt's `link`, a download
link the server hands out only on behalf of the usage attribution it was issued
to, and asks for again when it has expired. Grant retries do not repeat a
confirmed upload. Receipts retain File/version IDs and separate access/retention
deadlines. No finite retention is added unless the uploader supplies an absolute
deadline. Grant failure is a delivery failure, even if the upload committed.

Use `aion.api.speech.chat_audio_part(data, media_type="audio/wav")` to put a recording beside a question in chat.

Transcription accepts a `ConversationFile`. Stored files select the exact version without a client download.
`AionTranscriptionFileError` carries the requested IDs, service code, message and HTTP status.

Inside the synthesis context, `audio.read()` (async: `await audio.read()`) collects the remaining bytes once.
Use `audio.chunks` for incremental delivery and `audio.content_type` for the provider media type.
Pass `output_delivery="stream"` to request streaming explicitly and receive classified provider errors,
such as HTTP 429 with `speech_provider_429`. Omit the argument for the service's default audio stream.
With `output_delivery="url"`, check for `aion.api.speech.SpeechLinks`. Its `url` is shareable until
`expires_at`. Its `unsigned_url` uses Model Service authentication. A direct audio response uses the same stream.

The `aion.api.videos` helpers accept a caller-owned OpenAI client. Use `list_video_models` for inputs and
credit rates, `submit_video` for one paid attempt, and `get_video_status` with the returned `polling_url`.
Pass the job itself or its URL to `get_video_status` for one read, or `wait_for_video` to poll until terminal.
The wait defaults to a 10-second interval and a 30-minute timeout. Resume from `AionVideoWaitTimeout.polling_url`.
Active jobs can include a `status_detail` and fractional percentage `progress` between 0 and 100.
`VideoPrice` describes each rate and `VideoProviderOptions` types the routing controls.
`is_video_completed(job)` narrows a result to `CompletedVideoJob` with indexed `unsigned_urls`.
Use `video_file_frame(file, frame_type="first_frame")` or `video_file_reference(file)` with an image attachment
or file ID. An ID selects the latest revision unless you pass `version_id`. A stored attachment keeps its exact
revision. Loaded inline images become data URLs. Raw requests still take `fileId` and optional `versionId`.
The corresponding `_async` functions accept AsyncOpenAI. Both framework adapters can use these helpers directly.

For the same streaming interface as speech, use `aion.api.model_media.open_model_media` or
`open_model_media_async`. Read `content_type` and iterate `chunks` inside the context. `read()` collects the
remaining bytes. Both download paths report HTTP failures as `AionMediaDownloadError` with `status_code`,
`code`, `message` and `retry_after`.

For raw HTTP responses, use `aion.api.model_media.download_model_media(url, client=client)` with a protected
link or omit `client` for a signed share link. Iterate over `response.iter_bytes()` inside the context.
`download_model_media_async` yields an async response with `aiter_bytes()`. Context exit releases the response.
Signed downloads redact the share URL from HTTPX request logs and status errors.
Signed downloads allow 30 seconds between reads. Protected downloads use the client's timeout.
Pass `timeout=15.0` to either helper to override it for a single download.
Each download makes one GET. A signed failure exposes the Aion error body through
`httpx.HTTPStatusError.response.json()`; a protected failure exposes the code on `openai.APIStatusError`.
For HTTP 409, resume polling on `job_not_ready`, retry the download on `output_not_ready`, and stop on
`job_has_no_output`.

For a custom OpenAI HTTPX transport with the default callback error semantics, use
`ModelHttpClient` or `AsyncModelHttpClient` from `aion.api.model_service_client` with the matching
request and response hooks. The OpenAI status check surfaces a local attribution conflict or a missing daemon
directly, including on OpenAI versions that retry exceptions raised during HTTPX send. For a missing-daemon
response, the exception retains the original HTTP response, its headers and its decoded body.

### Runtime public addresses

`await client.get_runtime_public_urls()` uses the current Version credential
for the argument-free `RuntimePublicUrls` operation. A registered runtime has
`version_preview_url` and `version_direct_url`, plus `version_proxy_url` when
the runtime has a hosted app origin. The corresponding Stable fields are
`deployment_preview_url`, `deployment_direct_url` and `deployment_proxy_url`.
Remote deployments support previews and pinned direct links. The
operation returns `None` while the Version has no usable runtime
and raises on API errors. No request attribution accompanies discovery.

### Inspect the nearest MCP destination

`await resolve_capabilities(["mcp.example"])` returns a
`CapabilityResolutionBatch`. Its ordered `results` distinguish `resolved`,
`ambiguous` and `unavailable`. Only successes include a direct `reference`
and winning `scope`. Use `resolve_capabilities_sync` in synchronous code.
Pass the same `base_url` to resolution and execution. Use
`CapabilitySubject.deployment(id)` to address deployment controls explicitly.
A nearest reference must be resolved before building a path.
