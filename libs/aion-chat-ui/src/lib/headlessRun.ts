import type {
	Artifact,
	AgentCard,
	Message,
	SendMessageRequest,
	Task,
	TaskArtifactUpdateEvent,
	TaskStatusUpdateEvent
} from "@a2a-js/sdk";

import type { HeadlessRunOptions } from "../args.js";
import { ASSISTANT_ANSWER_ARTIFACT_ID, STREAM_DELTA_ARTIFACT_ID } from "./a2aMetadata.js";
import {
	isMessage,
	isTaskContinuationState,
	isTask,
	isTaskArtifactUpdateEvent,
	isTaskStatusUpdateEvent,
	unwrapStreamResponse,
	type StreamEvent
} from "./a2aProtocol.js";
import {
	markShownMessage,
	shouldRenderLiveResponseMessage,
	shouldRenderLiveStatusMessage,
	shouldShowNoAgentMessageNotice
} from "./chatSession.js";
import { ResponseAnswer } from "./responseAnswer.js";
import { toSendMessageResponseJson, toStreamResponseJson } from "./protocolOutput.js";
import { runExitCode, runOutcomeNotice, type RunOutcome } from "./exitCodes.js";
import { loadChatSettings } from "./chatSettings.js";
import {
	buildMessageParams,
	connectClient,
	createPushNotificationConfig,
	type ConnectedClient
} from "./connection.js";
import {
	discoverAgentSources,
	selectDiscoveredAgent,
	type AgentDiscoveryResult
} from "./agents/discovery.js";
import { hintSummary } from "./hints.js";
import {
	createExplicitAgentSource,
	mergeAgentSources,
	type DiscoveredAgentRecord
} from "./agents/model.js";
import { buildMessageParts } from "./input/index.js";
import {
	type AionEnvironmentId
} from "./environment.js";
import { formatMessageParts } from "./messageDisplay.js";
import {
	createChatSessionLogger,
	type CreateChatSessionLoggerResult
} from "./sessionLogger.js";
import type { ResponseMode } from "./slashCommands.js";
import { isTerminalTaskState } from "./taskState.js";
import type { AccessTokenProvider } from "./accountRequests.js";
import { getStoredAccessToken } from "./workosAuth.js";
import { SourceCredentials } from "./sourceCredentials.js";
import type { AnonymousSessionStore } from "./anonymousSession.js";
import { GUEST_HISTORY_WARNING } from "./anonymousSession.js";

const NO_AGENT_MESSAGE_NOTICE = "Task completed with no agent message.";

interface WritableStreamLike {
	write(chunk: string): unknown;
}

export interface HeadlessRunDependencies {
	sessionStore?: AnonymousSessionStore;
	stdout?: WritableStreamLike;
	stderr?: WritableStreamLike;
	fetchImpl?: typeof fetch;
	loadChatSettingsImpl?: typeof loadChatSettings;
	discoverAgentSourcesImpl?: typeof discoverAgentSources;
	connectClientImpl?: typeof connectClient;
	buildMessagePartsImpl?: typeof buildMessageParts;
	getStoredAccessTokenImpl?: typeof getStoredAccessToken;
	createChatSessionLoggerImpl?: typeof createChatSessionLogger;
}

interface OutputEntry {
	key: string;
	body: string;
}

interface MessageOutputState {
	answer: ResponseAnswer;
	entries: OutputEntry[];
	shownMessageKeys: Set<string>;
	shownArtifactKeys: Set<string>;
	streamedTaskIds: Set<string>;
	reachedTerminal: boolean;
}

function writeLine(stream: WritableStreamLike, line: string): void {
	stream.write(`${line}\n`);
}

function writeDiscoveryErrors(
	discovery: AgentDiscoveryResult,
	stderr: WritableStreamLike
): void {
	for (const error of discovery.errors) {
		if (!shouldWriteDiscoveryError(error, discovery)) {
			continue;
		}
		writeLine(
			stderr,
			`Failed to discover agents from ${error.source.description}: ${error.error ?? error.source.lastError ?? "unknown error"}`
		);
	}
}

function shouldWriteDiscoveryError(
	error: AgentDiscoveryResult["errors"][number],
	discovery: AgentDiscoveryResult
): boolean {
	if (error.source.type === "registry") {
		return true;
	}
	if (!error.source.isDefault) {
		return true;
	}
	return discovery.agents.length === 0;
}

function normalizeSelector(value: string): string {
	return value.trim().toLowerCase();
}

function withoutAtPrefix(value: string): string {
	return value.startsWith("@") ? value.slice(1) : value;
}

function getAgentSelectorValues(agent: DiscoveredAgentRecord): string[] {
	return [
		agent.agentHandle,
		agent.agentHandle ? withoutAtPrefix(agent.agentHandle) : undefined,
		agent.id,
		agent.agentId,
		agent.agentKey,
		agent.agentCardName
	]
		.filter((value): value is string => Boolean(value?.trim()))
		.map(normalizeSelector);
}

function formatAgentCandidate(agent: DiscoveredAgentRecord): string {
	const label = agent.agentHandle ?? agent.id;
	return `${label} (${agent.source.description})`;
}

function formatAgentCandidates(agents: DiscoveredAgentRecord[]): string {
	if (agents.length === 0) {
		return "none";
	}
	return agents.slice(0, 10).map(formatAgentCandidate).join(", ");
}

function pluralizeAgents(count: number): string {
	return count === 1 ? "1 agent" : `${count} agents`;
}

function formatSourceStatuses(discovery: AgentDiscoveryResult): string {
	if (discovery.sources.length === 0) {
		return "none";
	}

	const errorsBySourceKey = new Map(
		discovery.errors.map((error) => [error.source.sourceKey, error])
	);
	const agentCountsBySourceKey = new Map<string, number>();
	for (const agent of discovery.agents) {
		agentCountsBySourceKey.set(
			agent.sourceKey,
			(agentCountsBySourceKey.get(agent.sourceKey) ?? 0) + 1
		);
	}

	return discovery.sources
		.map((source) => {
			const error = errorsBySourceKey.get(source.sourceKey);
			if (error) {
				return `${source.description}: unavailable (${hintSummary(error.error ?? source.lastError ?? "unknown error")})`;
			}
			const agentCount = agentCountsBySourceKey.get(source.sourceKey) ?? 0;
			const status =
				source.status === "unchecked" && agentCount > 0
					? "available"
					: source.status ?? "unknown";
			return `${source.description}: ${status} (${pluralizeAgents(agentCount)})`;
		})
		.join("; ");
}

function selectAgentBySelector(
	agents: DiscoveredAgentRecord[],
	selector: string,
	explicitSourceKey: string | undefined,
	discovery: AgentDiscoveryResult,
	environmentId: AionEnvironmentId
): DiscoveredAgentRecord {
	const normalizedSelector = normalizeSelector(selector);
	const normalizedWithoutAt = withoutAtPrefix(normalizedSelector);
	let matches = agents.filter((agent) => {
		const values = getAgentSelectorValues(agent);
		return (
			values.includes(normalizedSelector) ||
			values.includes(normalizedWithoutAt)
		);
	});

	if (explicitSourceKey) {
		const explicitMatches = matches.filter(
			(agent) => agent.sourceKey === explicitSourceKey
		);
		if (explicitMatches.length > 0) {
			matches = explicitMatches;
		}
	}

	if (matches.length === 0) {
		throw new Error(
			`No discovered agent matched '${selector}' in ${environmentId}. Available agents: ${formatAgentCandidates(agents)}. Sources checked: ${formatSourceStatuses(discovery)}`
		);
	}
	if (matches.length > 1) {
		throw new Error(
			`Agent selector '${selector}' matched multiple agents: ${formatAgentCandidates(matches)}`
		);
	}
	return matches[0];
}

function selectHeadlessAgent(
	discovery: AgentDiscoveryResult,
	options: HeadlessRunOptions,
	selectedAgentKey: string | undefined,
	selectedAgentId: string | undefined,
	explicitSourceKey: string | undefined,
	environmentId: AionEnvironmentId
): DiscoveredAgentRecord {
	const agents = discovery.agents;
	if (options.agentSelector) {
		return selectAgentBySelector(
			agents,
			options.agentSelector,
			explicitSourceKey,
			discovery,
			environmentId
		);
	}

	const shouldIgnoreSavedSelection = Boolean(explicitSourceKey && !options.agentId);
	const selected = selectDiscoveredAgent(agents, {
		requestedAgentId: options.agentId,
		selectedAgentKey: shouldIgnoreSavedSelection ? undefined : selectedAgentKey,
		selectedAgentId: shouldIgnoreSavedSelection ? undefined : selectedAgentId,
		explicitSourceKey,
		autoSelectExplicit: true
	});
	if (!selected) {
		throw new Error(
			`No agent selected in ${environmentId}. Use --agent with one of: ${formatAgentCandidates(agents)}. Sources checked: ${formatSourceStatuses(discovery)}`
		);
	}
	return selected;
}

function createHeadlessRunLogger(
	createLogger: typeof createChatSessionLogger,
	environmentId: AionEnvironmentId,
	stderr: WritableStreamLike
): CreateChatSessionLoggerResult {
	// A run is short and may fail before an asynchronous log file opens; flushing
	// such a file throws and hides the run's own error, so the run writes synchronously.
	const result = createLogger({ environmentId, sync: true });
	if (result.warning) {
		writeLine(stderr, result.warning);
	}
	return result;
}

function appendOutput(
	state: MessageOutputState,
	key: string,
	body: string,
	append = false
): boolean {
	if (!body) {
		return false;
	}

	const existing = state.entries.find((entry) => entry.key === key);
	if (existing) {
		existing.body = append ? `${existing.body}${body}` : body;
	} else {
		state.entries.push({ key, body });
	}
	return true;
}

function renderAgentMessage(
	state: MessageOutputState,
	message: Message,
	fallbackTaskId?: string
): boolean {
	if (!shouldRenderLiveResponseMessage(message)) {
		return false;
	}

	const body = formatMessageParts(message.parts);
	if (!body) {
		return false;
	}

	const shownMessageKey = markShownMessage(
		state.shownMessageKeys,
		message,
		fallbackTaskId
	);
	return appendOutput(state, `message:${shownMessageKey}`, body);
}

function renderArtifact(
	state: MessageOutputState,
	artifact: Artifact,
	taskId: string,
	append = false
): boolean {
	const artifactKey = `${taskId}:${artifact.artifactId}`;
	const body = formatMessageParts(artifact.parts);
	if (!body) {
		return false;
	}

	state.shownArtifactKeys.add(artifactKey);
	return appendOutput(state, `artifact:${artifactKey}`, body, append);
}

function renderTaskArtifacts(state: MessageOutputState, task: Task): boolean {
	let rendered = false;
	for (const artifact of task.artifacts ?? []) {
		if (isAnswerArtifact(artifact)) continue;
		const artifactKey = `${task.id}:${artifact.artifactId}`;
		if (state.shownArtifactKeys.has(artifactKey)) {
			continue;
		}
		rendered = renderArtifact(state, artifact, task.id) || rendered;
	}
	return rendered;
}

function renderCanonicalOutput(state: MessageOutputState): boolean {
	const replaced = state.answer.replacedEntryIds();
	state.entries = state.entries.filter((entry) => !replaced.has(entry.key));
	const message = state.answer.message();
	if (!message) return false;
	return appendOutput(state, state.answer.entryId, formatMessageParts(message.parts));
}

function handleMessageOutputMessage(
	state: MessageOutputState,
	message: Message,
	reachedTerminal = false
): boolean {
	state.reachedTerminal ||= reachedTerminal;
	state.answer.observe(message);
	return renderCanonicalOutput(state);
}

function handleMessageOutputTask(state: MessageOutputState, task: Task): boolean {
	state.answer.observe(task);
	const terminal = isTerminalTaskState(task.status?.state);
	if (!terminal && !isTaskContinuationState(task.status?.state)) return false;
	state.reachedTerminal ||= terminal;
	const artifactsRendered = renderTaskArtifacts(state, task);
	return renderCanonicalOutput(state) || artifactsRendered;
}

function handleMessageOutputStatusUpdate(
	state: MessageOutputState,
	event: TaskStatusUpdateEvent
): boolean {
	state.answer.observe(event);
	if (isTerminalTaskState(event.status?.state)) {
		state.reachedTerminal = true;
		return renderCanonicalOutput(state);
	}
	if (shouldRenderLiveStatusMessage({ message: event.status?.message,
		taskId: event.taskId, streamedTaskIds: state.streamedTaskIds })) {
		return event.status?.message ? renderAgentMessage(state, event.status.message, event.taskId) : false;
	}
	return false;
}

function handleMessageOutputArtifactUpdate(
	state: MessageOutputState,
	event: TaskArtifactUpdateEvent
): boolean {
	state.answer.observe(event);
	if (!event.artifact) return false;
	if (event.artifact.artifactId === STREAM_DELTA_ARTIFACT_ID) {
		state.streamedTaskIds.add(event.taskId);
	}
	if (isAnswerArtifact(event.artifact)) return renderCanonicalOutput(state);
	return renderArtifact(state, event.artifact, event.taskId, event.append);
}

function isAnswerArtifact(artifact: Artifact): boolean {
	return artifact.artifactId === ASSISTANT_ANSWER_ARTIFACT_ID
		|| artifact.artifactId === STREAM_DELTA_ARTIFACT_ID;
}

function createMessageOutputState(requestMessageId?: string): MessageOutputState {
	return {
		answer: new ResponseAnswer(requestMessageId),
		entries: [],
		shownMessageKeys: new Set<string>(),
		shownArtifactKeys: new Set<string>(),
		streamedTaskIds: new Set<string>(),
		reachedTerminal: false
	};
}

function writeMessageOutput(
	state: MessageOutputState,
	responseMode: ResponseMode,
	stdout: WritableStreamLike,
	stderr: WritableStreamLike
): void {
	renderCanonicalOutput(state);
	const output = state.entries
		.map((entry) => entry.body)
		.filter(Boolean)
		.join("\n\n");
	if (output) {
		writeLine(stdout, output);
	}

	if (
		shouldShowNoAgentMessageNotice({
			responseMode,
			reachedTerminal: state.reachedTerminal,
			renderedAgentOutput: Boolean(output)
		})
	) {
		writeLine(stderr, NO_AGENT_MESSAGE_NOTICE);
	}
}

/**
 * Records the task state an event carries. A message answers on its own only while no
 * task has been seen; once a task exists, its latest state decides how the run ended.
 */
function observeOutcome(outcome: RunOutcome, event: StreamEvent | Message | Task): RunOutcome {
	if (isMessage(event)) {
		return outcome.kind === "task" ? outcome : { kind: "message" };
	}
	if (isTask(event)) {
		return { kind: "task", taskId: event.id, state: event.status?.state };
	}
	if (isTaskStatusUpdateEvent(event)) {
		return { kind: "task", taskId: event.taskId, state: event.status?.state };
	}
	if (isTaskArtifactUpdateEvent(event) && outcome.kind !== "task") {
		return { kind: "task", taskId: event.taskId, state: undefined };
	}
	return outcome;
}

/** Writes one A2A JSON object as one compact line, the form of `--response-mode a2a`. */
function writeProtocolJson(stream: WritableStreamLike, json: unknown): void {
	writeLine(stream, JSON.stringify(json));
}

async function sendSingleMessage({
	clientState,
	params,
	responseMode,
	stdout,
	stderr
}: {
	clientState: ConnectedClient;
	params: SendMessageRequest;
	responseMode: ResponseMode;
	stdout: WritableStreamLike;
	stderr: WritableStreamLike;
}): Promise<RunOutcome> {
	const response = await clientState.client.sendMessage(params);
	const outcome = observeOutcome({ kind: "none" }, response);
	if (responseMode === "a2a-protocol") {
		writeProtocolJson(stdout, toSendMessageResponseJson(response));
		return outcome;
	}

	const state = createMessageOutputState(params.message?.messageId);
	if (isMessage(response)) {
		handleMessageOutputMessage(state, response, true);
	} else {
		handleMessageOutputTask(state, response);
	}
	writeMessageOutput(state, responseMode, stdout, stderr);
	return outcome;
}

async function sendStreamingMessage({
	clientState,
	params,
	responseMode,
	stdout,
	stderr
}: {
	clientState: ConnectedClient;
	params: SendMessageRequest;
	responseMode: ResponseMode;
	stdout: WritableStreamLike;
	stderr: WritableStreamLike;
}): Promise<RunOutcome> {
	const state = createMessageOutputState(params.message?.messageId);
	let outcome: RunOutcome = { kind: "none" };

	for await (const streamResponse of clientState.client.sendMessageStream(params)) {
		const event = unwrapStreamResponse(streamResponse);
		if (event) {
			outcome = observeOutcome(outcome, event);
		}
		if (responseMode === "a2a-protocol") {
			writeProtocolJson(stdout, toStreamResponseJson(streamResponse));
			continue;
		}
		if (!event) {
			continue;
		}
		if (isMessage(event)) {
			handleMessageOutputMessage(state, event);
		} else if (isTask(event)) {
			handleMessageOutputTask(state, event);
		} else if (isTaskStatusUpdateEvent(event)) {
			handleMessageOutputStatusUpdate(state, event);
		} else if (isTaskArtifactUpdateEvent(event)) {
			handleMessageOutputArtifactUpdate(state, event);
		}
	}

	if (responseMode !== "a2a-protocol") {
		writeMessageOutput(state, responseMode, stdout, stderr);
	}
	return outcome;
}

/**
 * Turns how the response ended into the run's exit code (`exitCodes.ts`). In message
 * mode a failing code comes with one stderr line that names the task and its state; a2a
 * mode prints the protocol payloads only.
 */
function finishRun(
	outcome: RunOutcome,
	responseMode: ResponseMode,
	stderr: WritableStreamLike
): number {
	const notice = responseMode === "a2a-protocol" ? undefined : runOutcomeNotice(outcome);
	if (notice) {
		writeLine(stderr, notice);
	}
	return runExitCode(outcome);
}

function canStream(agentCard: AgentCard): boolean {
	return Boolean(agentCard.capabilities?.streaming);
}

export async function runHeadless(
	options: HeadlessRunOptions,
	dependencies: HeadlessRunDependencies = {}
): Promise<number> {
	const stdout = dependencies.stdout ?? process.stdout;
	const stderr = dependencies.stderr ?? process.stderr;
	const fetchImpl = dependencies.fetchImpl ?? fetch;
	const loadChatSettingsImpl =
		dependencies.loadChatSettingsImpl ?? loadChatSettings;
	const discoverAgentSourcesImpl =
		dependencies.discoverAgentSourcesImpl ?? discoverAgentSources;
	const connectClientImpl = dependencies.connectClientImpl ?? connectClient;
	const buildMessagePartsImpl =
		dependencies.buildMessagePartsImpl ?? buildMessageParts;
	const getStoredAccessTokenImpl =
		dependencies.getStoredAccessTokenImpl ?? getStoredAccessToken;
	const createChatSessionLoggerImpl =
		dependencies.createChatSessionLoggerImpl ?? createChatSessionLogger;

	const { settings, warning } = loadChatSettingsImpl();
	if (warning) {
		writeLine(stderr, warning);
	}
	const selectedEnvironment = settings.selectedEnvironment;
	const { logger } = createHeadlessRunLogger(
		createChatSessionLoggerImpl,
		selectedEnvironment,
		stderr
	);
	const environmentSettings = settings.environments[selectedEnvironment];
	const controlPlaneOrigin = environmentSettings.controlPlaneOrigin;
	const accountToken: AccessTokenProvider = request => controlPlaneOrigin || request
		? getStoredAccessTokenImpl(selectedEnvironment, { controlPlaneOrigin, ...request })
		: getStoredAccessTokenImpl(selectedEnvironment);
	const explicitSourceKey = options.url
		? createExplicitAgentSource(options.url).sourceKey
		: undefined;
	const runtimeSources = options.url ? [createExplicitAgentSource(options.url)] : mergeAgentSources(
		environmentSettings.agentSources,
		selectedEnvironment,
		options.url,
		controlPlaneOrigin
	);
	const credentials = new SourceCredentials({
		environmentId: selectedEnvironment, controlPlaneOrigin, cli: options,
		accountToken,
		store: dependencies.sessionStore, fetch: fetchImpl
	});

	logger.info("headless.run.started", {
		environmentId: selectedEnvironment,
		requestMode: options.requestMode,
		responseMode: options.responseMode,
		agentSelector: options.agentSelector,
		agentId: options.agentId,
		hasExplicitUrl: Boolean(options.url),
		sourceCount: runtimeSources.length,
		usesPersistedContext: false
	});

	try {
		// Files are read before any request, so a file that cannot be attached stops the run.
		const parts = await buildMessagePartsImpl(options.message ?? "", options.files ?? []);
		if (options.newSession) {
			const source = runtimeSources.find((item) => item.sourceKey === explicitSourceKey);
			if (!source) throw new Error("--new-session requires --url to choose the guest source.");
			writeLine(stderr, GUEST_HISTORY_WARNING);
			await credentials.startNew(source);
		}
		const discovery = await discoverAgentSourcesImpl(runtimeSources, fetchImpl, {
			environmentId: selectedEnvironment,
			controlPlaneOrigin,
			controlPlaneAccessTokenProvider: accountToken,
			graphQLFetchImpl: (url, init) => fetchImpl(url, { ...init, signal: credentials.signal }),
			sourceFetchImpl: (source) => credentials.fetch(source),
			logger
		});
		writeDiscoveryErrors(discovery, stderr);
		if (!options.url && !discovery.registry && discovery.workspaceAccount) {
			throw new Error("Workspace selection failed. Check the active workspace for this login.");
		}
		const registry = discovery.registry;
		const savedRegistryKey = registry
			? environmentSettings.registryAccounts?.[registry.accountScope]?.selectedAgentKeys?.[registry.workspace.id] : undefined;
		const savedDirect = discovery.agents.find((agent) => agent.source.type !== "registry" &&
			agent.agentKey === environmentSettings.selectedAgentKey);

		if (discovery.agents.length === 0) {
			throw new Error(
				`No agents discovered for ${selectedEnvironment}. Sources checked: ${formatSourceStatuses(discovery)}`
			);
		}

		const selectedAgent = selectHeadlessAgent(
			discovery,
			options,
			savedRegistryKey ?? savedDirect?.agentKey,
			undefined,
			explicitSourceKey,
			selectedEnvironment
		);
		const clientState = await connectClientImpl({
			...options, headers: {}, token: undefined,
			url: selectedAgent.connectionUrl, agentId: selectedAgent.connectionAgentId,
			fetchImpl: credentials.fetch(selectedAgent.source, undefined, selectedAgent.registry?.credentialWorkspace)
		});
		const pushConfig = options.pushNotifications
			? createPushNotificationConfig(options.pushReceiver)
			: undefined;
		const params = buildMessageParams(
			parts,
			undefined,
			undefined,
			pushConfig
		);

		if (
			options.requestMode === "streaming-message" &&
			canStream(clientState.agentCard)
		) {
			const outcome = await sendStreamingMessage({
				clientState,
				params,
				responseMode: options.responseMode,
				stdout,
				stderr
			});
			const exitCode = finishRun(outcome, options.responseMode, stderr);
			logger.info("headless.run.completed", {
				environmentId: selectedEnvironment,
				selectedAgentKey: selectedAgent.agentKey,
				selectedAgentId: selectedAgent.agentId,
				selectedAgentHandle: selectedAgent.agentHandle,
				requestMode: options.requestMode,
				responseMode: options.responseMode,
				exitCode
			});
			return exitCode;
		}

		if (options.requestMode === "streaming-message") {
			writeLine(
				stderr,
				"Request mode fallback: agent does not support streaming, using Send message."
			);
		}

		const outcome = await sendSingleMessage({
			clientState,
			params,
			responseMode: options.responseMode,
			stdout,
			stderr
		});
		const exitCode = finishRun(outcome, options.responseMode, stderr);
		logger.info("headless.run.completed", {
			environmentId: selectedEnvironment,
			selectedAgentKey: selectedAgent.agentKey,
			selectedAgentId: selectedAgent.agentId,
			selectedAgentHandle: selectedAgent.agentHandle,
			requestMode: options.requestMode,
			responseMode: options.responseMode,
			exitCode
		});
		return exitCode;
	} catch (error) {
		logger.error("headless.run.failed", { error });
		throw error;
	} finally {
		credentials.dispose();
		logger.flush();
	}
}
