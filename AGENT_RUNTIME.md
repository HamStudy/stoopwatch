# Hunch agent runtime

Hunch is Stoopwatch's investigation capability. It gathers evidence, proposes a fix, and produces a complete `hunch.md` handoff for an external agent. It does not edit source, execute verification commands, create branches, or publish merge requests. The optional `refine` stage makes a new complete brief from additional user guidance and the previous findings.

The issue-launched Hunch popup dispatches `root_cause` to `investigate` and
`solution` to `refine` through the same durable worker queue. Reports become
native root-cause/solution artifacts plus a Hunch status/report artifact. Native
run UUIDs identify Sentry's mirror; separate command request IDs and revisions
identify refinements. Completion callbacks are delivered independently of agent
execution, so a callback retry never makes another model call. The popup uses
the Autofix API path through shim-owned handlers and stock Sentry dispatch; it
does not use a parallel generic run HTTP API.

Hunch uses **PydanticAI 2.82.0** for its tool loop, provider adapters, and MCP clients, and the official **PydanticAI Harness 0.82.0 `Skills` capability** for project guidance. Every investigation runs as a Python child process inside the existing Stoopwatch container. Stdio MCP servers are children in that same container. No Docker daemon, VM, executor service, or additional Kubernetes pod is involved.

`AgentRunner.run(AgentRequest, on_checkpoint, on_activity)` returns a validated `InvestigationReport`, summary, usage, and runtime provenance. The model submits findings through the `submit_brief` output tool. Required sections separate observed evidence, diagnosis and confidence, alternative explanations, proposed fix, verification guidance, acceptance criteria, and unknowns. Referenced evidence must have been read during the investigation. The deterministic Markdown renderer adds repository identities, exact commits, submodule pins, source hashes, and collection warnings from runtime state rather than accepting invented provenance from the model. The shared CLI/UI model probe uses plain text output independently of the report contract. It reads a disposable random value through the real source tool and requires the model to return it. UI tests require explicit billing consent and visible diagnostic limits; these do not become investigation defaults.

A single provider registry supplies the UI schema, validation and native PydanticAI model construction. It supports OpenAI Chat/Responses, Anthropic, Google/Vertex, Bedrock, Groq, Mistral, Cohere, Hugging Face, OpenRouter and xAI, Cloudflare, Google Interactions, Bedrock Mantle and the Pydantic AI Gateway, plus compatible endpoint presets. Unsupported interactive subscription authentication is explicitly unavailable. See [model setup](docs/configuration.md) for credentials and limitations. Profile `settings` controls generation settings; `sdk_profile` controls provider wire compatibility. For example, `{"openai_chat_supports_max_completion_tokens": false}` sends compatible endpoints `max_tokens` instead of `max_completion_tokens`. HTTP/transport retries are disabled. `output_validation_retries` defaults to 2 and lets the model correct an invalid report or unsupported citation within the same tool loop; set it to 0 to fail immediately. These model calls count toward `max_iterations` when configured. An exhausted repair allowance fails the request clearly as `invalid_report`.

## Capacity and evidence tools

Model context and output capacity come from the metadata resolver or explicit operator configuration, with no fallback token counts. Optional profile `max_output_tokens` can lower the detected output capacity. Nullable `max_iterations` and `timeout_seconds` impose no request or wall-clock cap when omitted; the SDK's default 50-request cap is explicitly disabled. Native SDK transport deadlines can still apply when no stage timeout is configured; notably Mistral and xAI retain their SDK transport defaults. Those are distinct from an overall application stage deadline. There is no file-count, file-size, source-read, or transcript-size truncation in this adapter. Actual model capacity and deployment resources still apply.

Both Hunch stages expose `list_source` and `read_source`, official skill tools, and the project's authorized read-only MCP tools. Source tools traverse initialized submodules and follow symlinks that resolve within the workspace. They exclude Git metadata and paths outside the workspace. Listings and source reads accept optional `offset`/`length` windows and return `total` and `next_offset`; omitted lengths return the full result. Binary source reads support base64. Repository and nested submodule contents are checked against their pinned commits before durable checkpoints and completion.

`skills-lock.json` is only a restoration contract. A matching installed `.agents/skills/<name>` package is reused after hash verification, without fetching its upstream. Missing or changed packages are restored from their recorded sources. The workflow resolves Git (including GitHub/GitLab), repository-local, npm, download and well-known skill sources, checks the recorded hashes, and places each package in a standard skill library. No `npx`, Node.js runtime, installer scripts or skill scripts are executed. Lock aliases retain the `npx skills` installed-name/hash convention. Official `Skills` parses and validates frontmatter, discovers the installed packages, honors `disable-model-invocation`, lists descriptions, renders instructions, and reads supporting files. Invalid or unavailable lock entries are reported in investigation context without losing the other skills.

Each repository gets a separate official `Skills` capability and PydanticAI `PrefixTools` namespace: `repo_42_list_skills`, `repo_42_load_skill`, and `repo_42_read_skill_file`, for example. Different repositories can use different versions of a skill with the same original name; neither version is silently discarded. The skill workspace is read-only and its authority is `none`, so skill descriptions and instructions arrive as tool results, rather than operator instructions. Skills cannot grant tools or write permissions. No shell, editing or script-execution capability is attached.

Official `read_skill_file` reads supporting UTF-8 text with `offset` continuation. Harness 0.82.0 returns 50,000 characters per read and refuses files larger than 10 MiB. Large or binary resources remain accessible through the existing uncapped source tools using `skill:<namespace>/<skill-name>/<path>`, with the same `offset`/`length` and base64 options as repository files. These paths stay inside that verified skill's directory. A successful official `load_skill` creates the evidence ID `skill:<namespace>/<skill-name>/SKILL.md`; a supporting-file read creates the corresponding file ID. Merely listing a skill does not count as reading its evidence.

Verified bytes are retained in the run checkpoint, so refinement does not depend on the skill's upstream remaining unchanged. The receiving agent can restore the repository at the recorded commit and load the same lock file.

Configured repository `verification_commands` are advisory commands included in the report context and Markdown. Hunch never executes them. The model can also propose verification commands, clearly separated from recorded observations.

Deployment MCP configuration uses the `mcp_servers` list shown in the
[README](README.md#project-context-mcp-and-skills): `transport`, an argv `command`
or `url`, `environment`, secret references, `read_only`, stages and optional
`tools`. The workflow generates the child-runtime `mcpServers` object from those
validated settings; that internal shape is not the deployment schema. Deployment
configuration has no `cwd` option. Optional `tools` restricts unprefixed tool
names; the model sees names prefixed with the server name. Servers must be
explicitly configured as read-only and authorized for the project and stage. The
declaration is an operator trust contract: annotations do not make a write-capable
executable safe. No MCP connection/read timeout is silently imposed. Tool calls
within a reply run in order.

## Checkpoints, interruption, and privacy

Source and agent state occupy separate directory trees. The child writes its private checkpoint, then waits for the service's acknowledgement before its next step. The workflow reauthorizes access before acknowledging. It archives pinned source, verified skills, and collected evidence once per stage as an immutable base; subsequent checkpoints contain only the changing agent state. Both archives stream through PostgreSQL snapshot chunks, so the repository snapshot does not become a single in-memory buffer or a single BYTEA value. Temporary archive files and Git transfer spools use the configurable work root. The SDK still holds the active model conversation in memory; streaming repository archives does not remove the memory needed for model context. These snapshots contain private source/event/tool/conversation data; they must not enter logs.

Completed requests return their stored result without another model call. Failed requests retain their terminal safe failure. Checkpoint identity binds the stage, prompt, endpoint, and model. If a process stopped during an in-flight model or tool operation, that request fails as `agent_interrupted`; a user can explicitly start a new request. Hunch has no publication effect ledger or operator reconciliation requirement. It does not automatically replay possibly billable model calls.

Cancellation stops the process group, including ordinary stdio MCP descendants, using SIGTERM followed by SIGKILL if needed. Executables that deliberately create independent sessions fall outside that process-group lifecycle contract.

The child inherits an allowlisted environment. Its temporary `HOME` and `TMPDIR` live under the configured work root, alongside the run state, and are removed after the request. The immutable base archive is saved before this temporary home is created, and subsequent state archives exclude it. MCP scratch files therefore use the configured storage without entering durable snapshots. The selected model credentials travel through a private pipe to the SDK, without entering the environment inherited by MCP servers. Only explicitly configured MCP credentials are passed to those servers. A process boundary manages environment and lifecycle; it is not an operating-system sandbox. Custom MCP programs are trusted executables in the dedicated deployment container.

Length-framed IPC supports large tool responses without line-reader limits. SDK stdout/stderr and payload logs are suppressed. Only safe classifications and allowlisted activity counters reach service logging. HTTP bodies, prompts, event data, source code, credentials, and private model reasoning do not enter those logs or the public report contract. Truncated, refused, and failed responses are rejected before their proposed tools execute, including GLM's `sensitive`, `network_error`, and `model_context_window_exceeded` reasons.

## Validation

`tests/test_agent.py` exercises the installed SDK against disposable localhost HTTP fixtures. It covers OpenAI Chat/Responses and Anthropic tool output, large source reads, official skills with colliding names across repositories, supporting files and large-resource fallback, untrusted skill authority, symlink containment, submodule paths, a 52-request conversation without a default cap, source citation validation, stdio MCP allowlists/environment isolation, process cancellation, and terminal checkpoint replay.

`tests/test_workflow.py` runs investigate → refine → refine using real PostgreSQL and Git with fixture Sentry/model transports. It recreates service objects between stages, verifies unchanged source and pinned skills, exports complete briefs, and rechecks repository identity and access before exposing saved artifacts. `STOOPWATCH_TEST_DATABASE_URL` must point to a disposable database ending in `_test`; the tests create and drop isolated databases beneath that local server.

`tests/live_hunch.py --config PATH --profile NAME --output hunch.md` makes live, billable calls to the selected provider using disposable source larger than 50 KB. It verifies that Hunch reads the relevant code, produces a supported structured brief with a proposed fix, and leaves the source unchanged. Add `--with-skill` to also restore a locked project skill, require its official tool load and supporting-file read, and verify the supporting reference is cited. It never connects to Sentry/SCM or executes the proposed verification commands. Native Sentry/shim deployment validation is a separate integration check.
