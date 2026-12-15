import type { AgentCard, Message, Part, SendMessageRequest, StreamResponse, Task } from "@a2a-js/sdk";
import { Artifact, Role, TaskState, TaskArtifactUpdateEvent } from "@a2a-js/sdk";
import { describe, expect, it, vi } from "vitest";

import type { HeadlessRunOptions } from "../src/args.js";
import type { ChatSettings } from "../src/lib/chatSettings.js";
import type { ConnectedClient } from "../src/lib/connection.js";
import type { ChatSessionLogger } from "../src/lib/sessionLogger.js";
import { makeTextPart } from "../src/lib/a2aProtocol.js";
import { runHeadless } from "../src/lib/headlessRun.js";
import type {
	AgentDiscoveryResult,
	AgentDiscoveryOptions
} from "../src/lib/agents/discovery.js";
import {
	type DiscoveredAgentRecord,
	createExplicitAgentSource,
	createDefaultLocalAgentSource,
	createDefaultRegistryAgentSource
} from "../src/lib/agents/model.js";

const agentCard: AgentCard = {
	name: "Team Agent",
	description: "Answers team questions.",
	supportedInterfaces: [
		{
			url: "http://localhost:8000/agents/team-agent/",
			protocolBinding: "JSONRPC",
			protocolVersion: "1.0",
			tenant: ""
		}
	],
	provider: undefined,
	version: "1.0.0",
	documentationUrl: undefined,
	capabilities: { extensions: [] },
	securitySchemes: {},
	securityRequirements: [],
	defaultInputModes: ["text/plain"],
	defaultOutputModes: ["text/plain"],
	skills: [],
	signatures: [],
	iconUrl: undefined
};

function createStream(): { stream: { write(chunk: string): void }; output: () => string } {
	let value = "";
	return {
		stream: {
			write(chunk: string): void {
				value += chunk;
			}
		},
		output: () => value
	};
}

function message(
	messageId: string,
	role: "agent" | "user",
	text: string,
	taskId?: string
): Message {
	return {
		messageId,
		contextId: "context-1",
		taskId: taskId ?? "",
		role: role === "agent" ? Role.ROLE_AGENT : Role.ROLE_USER,
		parts: [makeTextPart(text)],
		metadata: undefined,
		extensions: [],
		referenceTaskIds: []
	};
}

function task(overrides: Partial<Task> = {}): Task {
	return {
		id: "task-1",
		contextId: "context-1",
		status: {
			state: TaskState.TASK_STATE_COMPLETED,
			message: undefined,
			timestamp: undefined
		},
		artifacts: [],
		history: [],
		metadata: undefined,
		...overrides
	};
}

function discoveredAgent(
	overrides: Partial<DiscoveredAgentRecord> = {}
): DiscoveredAgentRecord {
	const source = createDefaultLocalAgentSource();
	return {
		agentKey: "default-localhost-8000:team-agent",
		agentId: "team-agent",
		id: "team-agent",
		path: "/agents/team-agent",
		sourceKey: source.sourceKey,
		source,
		agentCardUrl:
			"http://localhost:8000/agents/team-agent/.well-known/agent-card.json",
		agentCardName: "Team Agent",
		agentHandle: "@team-agent",
		lastSeenAt: "2026-05-01T00:00:00.000Z",
		lastLoadedAt: "2026-05-01T00:00:00.000Z",
		status: "available",
		connectionUrl: "http://localhost:8000",
		connectionAgentId: "team-agent",
		agentCard,
		...overrides
	};
}

function settings(agent = discoveredAgent()): ChatSettings {
	const source = agent.source;
	return {
		selectedEnvironment: "development",
		environments: {
			production: {
				requestMode: "send-message",
				responseMode: "message-output",
				agentSources: {},
				agents: {}
			},
			staging: {
				requestMode: "send-message",
				responseMode: "message-output",
				agentSources: {},
				agents: {}
			},
			development: {
				requestMode: "send-message",
				responseMode: "message-output",
				selectedAgentKey: agent.agentKey,
				selectedAgentId: agent.id,
				agentSources: {
					[source.sourceKey]: source
				},
				agents: {
					[agent.agentKey]: {
						agentKey: agent.agentKey,
						agentId: agent.agentId,
						sourceKey: agent.sourceKey,
						agentCardUrl: agent.agentCardUrl,
						agentCardName: agent.agentCardName,
						agentHandle: agent.agentHandle,
						lastSeenAt: agent.lastSeenAt,
						lastLoadedAt: agent.lastLoadedAt,
						status: agent.status,
						activeContextId: "context-saved"
					}
				}
			}
		}
	};
}

function options(overrides: Partial<HeadlessRunOptions> = {}): HeadlessRunOptions {
	return {
		headers: {},
		pushNotifications: false,
		pushReceiver: "http://localhost:5000",
		requestMode: "send-message",
		responseMode: "message-output",
		readMessageFromStdin: false,
		message: "hello",
		...overrides
	};
}

function discoveryResult(agent = discoveredAgent()): AgentDiscoveryResult {
	return {
		sources: [agent.source],
		agents: [agent],
		errors: []
	};
}

function failedSourceResult(
	source = createDefaultRegistryAgentSource("development"),
	error = "/login to authenticate."
): AgentDiscoveryResult["errors"][number] {
	return {
		source: {
			...source,
			status: "unavailable",
			lastCheckedAt: "2026-05-01T00:00:00.000Z",
			lastError: error
		},
		agents: [],
		error
	};
}

function createMockLogger(
	overrides: Partial<ChatSessionLogger> = {}
): ChatSessionLogger {
	return {
		chatSessionId: "test-session",
		logFilePath: "/tmp/aion-chat-test.jsonl",
		level: "debug",
		debug: vi.fn(),
		info: vi.fn(),
		warn: vi.fn(),
		error: vi.fn(),
		flush: vi.fn(),
		...overrides
	};
}

type HeadlessRunTestDependencies = NonNullable<
	Parameters<typeof runHeadless>[1]
>;

function runHeadlessForTest(
	options: HeadlessRunOptions,
	dependencies: HeadlessRunTestDependencies = {}
): Promise<number> {
	return runHeadless(options, {
		createChatSessionLoggerImpl: () => ({ logger: createMockLogger() }),
		...dependencies
	});
}

function buildParts(text: string): Part[] {
	return [makeTextPart(text)];
}

function connectedClient({
	card = agentCard,
	sendMessage,
	streamEvents = []
}: {
	card?: AgentCard;
	sendMessage?: ConnectedClient["client"]["sendMessage"];
	streamEvents?: StreamResponse[];
}): ConnectedClient {
	const client = {
		sendMessage:
			sendMessage ??
			vi.fn(async () => message("agent-1", "agent", "answer")),
		async *sendMessageStream() {
			for (const event of streamEvents) {
				yield event;
			}
		}
	} as unknown as ConnectedClient["client"];

	return {
		agentCard: card,
		client,
		endpoints: {
			baseUrl: "http://localhost:8000",
			cardUrl: "http://localhost:8000/.well-known/agent-card.json",
			cardPath: "/.well-known/agent-card.json",
			rpcUrl: "http://localhost:8000/"
		}
	};
}

function streamArtifactUpdate(text: string): StreamResponse {
	return {
		payload: {
			$case: "artifactUpdate",
			value: {
				taskId: "task-1",
				contextId: "context-1",
				append: true,
				lastChunk: false,
				metadata: undefined,
				artifact: {
					artifactId: "aion:stream-delta",
					name: "",
					description: "",
					parts: [makeTextPart(text)],
					metadata: undefined,
					extensions: []
				}
			}
		}
	};
}

function streamStatusUpdate(text: string): StreamResponse {
	return {
		payload: {
			$case: "statusUpdate",
			value: {
				taskId: "task-1",
				contextId: "context-1",
				status: {
					state: TaskState.TASK_STATE_COMPLETED,
					message: message("agent-1", "agent", text, "task-1"),
					timestamp: undefined
				},
				metadata: undefined
			}
		}
	};
}

describe("runHeadless", () => {
	it("selects an agent by handle and writes rendered message output", async () => {
		const selected = discoveredAgent();
		const stdout = createStream();
		const stderr = createStream();
		const sendMessage = vi.fn(async () => message("agent-1", "agent", "answer"));
		const connectClientImpl = vi.fn(async () =>
			connectedClient({ sendMessage })
		);

		await expect(
			runHeadlessForTest(options({ agentSelector: "@team-agent" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(selected) }),
				discoverAgentSourcesImpl: async () => discoveryResult(selected),
				connectClientImpl,
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined
			})
		).resolves.toBe(0);

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toBe("");
		expect(connectClientImpl).toHaveBeenCalledWith(
			expect.objectContaining({
				url: "http://localhost:8000",
				agentId: "team-agent"
			})
		);
		expect(sendMessage).toHaveBeenCalledWith(
			expect.objectContaining({
				message: expect.objectContaining({
					contextId: "",
					parts: [makeTextPart("hello")]
				})
			})
		);
	});

	it("passes a headless session logger into source discovery", async () => {
		const logger = createMockLogger();
		const createChatSessionLoggerImpl = vi.fn(() => ({
			logger,
			warning: "logger warning"
		}));
		let discoveryLogger: ChatSessionLogger | undefined;
		const stdout = createStream();
		const stderr = createStream();

		await expect(
			runHeadlessForTest(options(), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings() }),
				discoverAgentSourcesImpl: async (
					_sources,
					_fetchImpl,
					discoveryOptions?: AgentDiscoveryOptions
				) => {
					discoveryLogger = discoveryOptions?.logger;
					return discoveryResult();
				},
				connectClientImpl: async () => connectedClient({}),
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined,
				createChatSessionLoggerImpl
			})
		).resolves.toBe(0);

		expect(createChatSessionLoggerImpl).toHaveBeenCalledWith({
			environmentId: "development",
			sync: true
		});
		expect(discoveryLogger).toBe(logger);
		expect(logger.info).toHaveBeenCalledWith(
			"headless.run.started",
			expect.objectContaining({
				environmentId: "development",
				requestMode: "send-message",
				responseMode: "message-output",
				usesPersistedContext: false
			})
		);
		expect(logger.info).toHaveBeenCalledWith(
			"headless.run.completed",
			expect.objectContaining({
				environmentId: "development",
				selectedAgentKey: "default-localhost-8000:team-agent"
			})
		);
		expect(logger.flush).toHaveBeenCalled();
		expect(stderr.output()).toContain("logger warning");
	});

	it("surfaces default registry discovery errors in headless stderr", async () => {
		const selected = discoveredAgent();
		const registryError = failedSourceResult(
			createDefaultRegistryAgentSource("development"),
			"/login to authenticate."
		);
		const stdout = createStream();
		const stderr = createStream();

		await expect(
			runHeadlessForTest(options({ agentSelector: "@team-agent" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(selected) }),
				discoverAgentSourcesImpl: async () => ({
					sources: [selected.source, registryError.source],
					agents: [selected],
					errors: [registryError]
				}),
				connectClientImpl: async () => connectedClient({}),
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined
			})
		).resolves.toBe(0);

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toContain(
			"Failed to discover agents from Aion development registry: /login to authenticate."
		);
	});

	it("keeps noisy default local discovery failures quiet when agents exist", async () => {
		const registrySource = createDefaultRegistryAgentSource("development");
		const registryAgent = discoveredAgent({
			agentKey: `${registrySource.sourceKey}:prompt-agent`,
			agentId: "identity-1",
			id: "prompt-agent",
			sourceKey: registrySource.sourceKey,
			source: registrySource,
			agentCardUrl:
				"http://localhost:8080/distributions/demo/a2a/.well-known/agent-card.json",
			connectionUrl:
				"http://localhost:8080/distributions/demo/a2a/.well-known/agent-card.json",
			connectionAgentId: undefined,
			agentHandle: "@prompt-agent"
		});
		const localError = failedSourceResult(
			createDefaultLocalAgentSource(),
			"Failed to fetch manifest from http://localhost:8000/.well-known/manifest.json"
		);
		const stdout = createStream();
		const stderr = createStream();

		await expect(
			runHeadlessForTest(options({ agentSelector: "@prompt-agent" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(registryAgent) }),
				discoverAgentSourcesImpl: async () => ({
					sources: [localError.source, registrySource],
					agents: [registryAgent],
					errors: [localError]
				}),
				connectClientImpl: async () => connectedClient({}),
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined
			})
		).resolves.toBe(0);

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toBe("");
	});

	it("includes environment and source status context on selector misses", async () => {
		const selected = discoveredAgent();
		const registryError = failedSourceResult(
			createDefaultRegistryAgentSource("development"),
			"/login to authenticate."
		);
		const stdout = createStream();
		const stderr = createStream();

		let thrown: unknown;
		try {
			await runHeadlessForTest(options({ agentSelector: "@david" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(selected) }),
				discoverAgentSourcesImpl: async () => ({
					sources: [selected.source, registryError.source],
					agents: [selected],
					errors: [registryError]
				}),
				connectClientImpl: async () => connectedClient({}),
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined
			});
		} catch (error) {
			thrown = error;
		}

		expect(thrown).toBeInstanceOf(Error);
		expect((thrown as Error).message).toContain(
			"No discovered agent matched '@david' in development."
		);
		expect((thrown as Error).message).toContain(
			"Available agents: @team-agent (Local Aion SDK server)."
		);
		expect((thrown as Error).message).toContain(
			"Sources checked: Local Aion SDK server: available (1 agent); Aion development registry: unavailable (/login to authenticate.)"
		);
		expect(stderr.output()).toContain(
			"Failed to discover agents from Aion development registry: /login to authenticate."
		);
	});

	it("prefers an explicit URL source over saved selection without an agent selector", async () => {
		const saved = discoveredAgent();
		const explicitSource = createExplicitAgentSource("http://localhost:9000");
		const explicitAgent = discoveredAgent({
			agentKey: `${explicitSource.sourceKey}:team-agent`,
			sourceKey: explicitSource.sourceKey,
			source: explicitSource,
			agentCardUrl: "http://localhost:9000/.well-known/agent-card.json",
			connectionUrl: "http://localhost:9000"
		});
		const stdout = createStream();
		const stderr = createStream();
		const connectClientImpl = vi.fn(async () => connectedClient({}));

		await expect(
			runHeadlessForTest(options({ url: "http://localhost:9000" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(saved) }),
				discoverAgentSourcesImpl: async () => ({
					sources: [saved.source, explicitSource],
					agents: [saved, explicitAgent],
					errors: []
				}),
				connectClientImpl,
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl: async () => undefined
			})
		).resolves.toBe(0);

		expect(connectClientImpl).toHaveBeenCalledWith(
			expect.objectContaining({
				url: "http://localhost:9000"
			})
		);
		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toBe("");
	});

	it("writes raw A2A JSON for message sends in a2a response mode", async () => {
		const stdout = createStream();
		const stderr = createStream();

		await runHeadlessForTest(options({ responseMode: "a2a-protocol" }), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					sendMessage: vi.fn(async () => message("agent-1", "agent", "answer"))
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe(
			'{"message":{"messageId":"agent-1","contextId":"context-1","role":"ROLE_AGENT","parts":[{"text":"answer","mediaType":"text/plain"}]}}\n'
		);
		expect(stderr.output()).toBe("");
	});

	it("renders status messages from terminal tasks that also contain user history", async () => {
		const stdout = createStream();
		const stderr = createStream();

		await runHeadlessForTest(options(), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					sendMessage: vi.fn(async (request: SendMessageRequest) =>
						task({
							history: [request.message!],
							status: {
								state: TaskState.TASK_STATE_COMPLETED,
								message: message("agent-1", "agent", "answer", "task-1"),
								timestamp: undefined
							}
						})
					)
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toBe("");
	});

	it("suppresses duplicate final status messages after stream deltas", async () => {
		const stdout = createStream();
		const stderr = createStream();
		const streamingCard = {
			...agentCard,
			capabilities: { extensions: [], streaming: true }
		};

		await runHeadlessForTest(options({ requestMode: "streaming-message" }), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					card: streamingCard,
					streamEvents: [
						streamArtifactUpdate("hel"),
						streamArtifactUpdate("lo"),
						streamStatusUpdate("hello")
					]
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe("hello\n");
		expect(stderr.output()).toBe("");
	});

	it("renders terminal status messages after empty stream deltas", async () => {
		const stdout = createStream();
		const stderr = createStream();
		const streamingCard = {
			...agentCard,
			capabilities: { extensions: [], streaming: true }
		};

		await runHeadlessForTest(options({ requestMode: "streaming-message" }), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					card: streamingCard,
					streamEvents: [
						streamArtifactUpdate(""),
						streamStatusUpdate("answer")
					]
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toBe("");
	});

	it("falls back to send-message when streaming is not supported", async () => {
		const stdout = createStream();
		const stderr = createStream();

		await runHeadlessForTest(options({ requestMode: "streaming-message" }), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					sendMessage: vi.fn(async () => message("agent-1", "agent", "answer"))
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe("answer\n");
		expect(stderr.output()).toContain("Request mode fallback");
	});

	it("reports terminal tasks with no agent output on stderr", async () => {
		const stdout = createStream();
		const stderr = createStream();

		await runHeadlessForTest(options(), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () =>
				connectedClient({
					sendMessage: vi.fn(async () =>
						task({
							history: [message("user-1", "user", "question", "task-1")]
						})
					)
				}),
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});

		expect(stdout.output()).toBe("");
		expect(stderr.output()).toBe("Task completed with no agent message.\n");
	});

	it("passes Aion registry auth only to built-in control-plane registry agents", async () => {
		const registrySource = createDefaultRegistryAgentSource("development");
		const registryAgent = discoveredAgent({
			agentKey: `${registrySource.sourceKey}:prompt-agent`,
			agentId: "identity-1",
			id: "prompt-agent",
			sourceKey: registrySource.sourceKey,
			source: registrySource,
			agentCardUrl:
				"http://localhost:8080/distributions/demo/a2a/.well-known/agent-card.json",
			connectionUrl:
				"http://localhost:8080/distributions/demo/a2a/.well-known/agent-card.json",
			connectionAgentId: undefined
		});
		const stdout = createStream();
		const stderr = createStream();
		const getStoredAccessTokenImpl = vi.fn(async () => "registry-token");
		const connectClientImpl = vi.fn(async (connectionOptions) => {
			await connectionOptions.fetchImpl(registryAgent.connectionUrl);
			return connectedClient({});
		});
		const fetchImpl = vi.fn<typeof fetch>(async (_input, init) => {
			expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer registry-token");
			return new Response("{}");
		});

		await expect(
			runHeadlessForTest(options({ agentSelector: "@prompt-agent" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(registryAgent) }),
				discoverAgentSourcesImpl: async () => discoveryResult(registryAgent),
				connectClientImpl,
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl, fetchImpl
			})
		).resolves.toBe(0);

		expect(getStoredAccessTokenImpl).toHaveBeenCalledWith("development");
		expect(connectClientImpl).toHaveBeenCalledWith(
			expect.objectContaining({
				token: undefined,
				headers: {},
				fetchImpl: expect.any(Function)
			})
		);
	});

	it("does not pass Aion registry auth to arbitrary registry sources", async () => {
		const customRegistrySource = {
			...createDefaultRegistryAgentSource("development"),
			sourceKey: "custom-registry",
			url: "http://example.com"
		};
		const registryAgent = discoveredAgent({
			agentKey: `${customRegistrySource.sourceKey}:prompt-agent`,
			agentId: "identity-1",
			id: "prompt-agent",
			sourceKey: customRegistrySource.sourceKey,
			source: customRegistrySource,
			agentCardUrl: "http://example.com/agents/prompt/.well-known/agent-card.json",
			connectionUrl: "http://example.com/agents/prompt/.well-known/agent-card.json",
			connectionAgentId: undefined
		});
		const stdout = createStream();
		const stderr = createStream();
		const getStoredAccessTokenImpl = vi.fn(async () => "registry-token");
		const connectClientImpl = vi.fn(async () => connectedClient({}));

		await expect(
			runHeadlessForTest(options({ agentSelector: "@prompt-agent" }), {
				stdout: stdout.stream,
				stderr: stderr.stream,
				loadChatSettingsImpl: () => ({ settings: settings(registryAgent) }),
				discoverAgentSourcesImpl: async () => discoveryResult(registryAgent),
				connectClientImpl,
				buildMessagePartsImpl: async (text) => buildParts(text),
				getStoredAccessTokenImpl
			})
		).resolves.toBe(0);

		expect(connectClientImpl).toHaveBeenCalledWith(
			expect.objectContaining({ token: undefined, fetchImpl: expect.any(Function) })
		);
		expect(getStoredAccessTokenImpl).not.toHaveBeenCalled();
	});

	it("passes CLI auth only to explicit source fetches during discovery", async () => {
		const explicitFetchCalls: string[] = [];
		const defaultFetchCalls: string[] = [];
		const source = discoveredAgent().source;
		const explicitSourceKey = createExplicitAgentSource(
			"http://localhost:9000"
		).sourceKey;
		const stdout = createStream();
		const stderr = createStream();
		const discoverAgentSourcesImpl = vi.fn(
			async (
				sources,
				_fetchImpl,
				discoveryOptions?: AgentDiscoveryOptions
			): Promise<AgentDiscoveryResult> => {
				for (const runtimeSource of sources) {
					const sourceFetch = discoveryOptions?.sourceFetchImpl?.(runtimeSource);
					if (runtimeSource.type !== "registry") {
						await sourceFetch?.(`${runtimeSource.url}/${runtimeSource.sourceKey}`);
					}
				}
				return discoveryResult();
			}
		);
		const fetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
			if (String(url).endsWith("/auth/anonymous-sessions")) {
				return Response.json({ sessionId: "00000000-0000-4000-8000-000000000001", token: "guest", expiresAt: new Date(Date.now() + 30 * 86400000).toISOString() });
			}
			if (new Headers(init?.headers).get("Authorization") === "Bearer explicit-token") explicitFetchCalls.push(String(url));
			else defaultFetchCalls.push(String(url));
			return new Response("", { status: 404 });
		}) as typeof fetch;
		const originalFetch = globalThis.fetch;
		globalThis.fetch = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
			const headers = new Headers(init?.headers);
			if (headers.get("Authorization") === "Bearer explicit-token") {
				explicitFetchCalls.push(String(url));
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;

		try {
			const baseSettings = settings();
			await runHeadlessForTest(
				options({
					url: "http://localhost:9000",
					token: "explicit-token"
				}),
				{
					stdout: stdout.stream,
					stderr: stderr.stream,
					fetchImpl,
					sessionStore: { getAnonymousSession: async () => undefined, setAnonymousSession: async () => undefined },
					loadChatSettingsImpl: () => ({
						settings: {
							...baseSettings,
							environments: {
								...baseSettings.environments,
								development: {
									...baseSettings.environments.development,
									agentSources: { [source.sourceKey]: source }
								}
							}
						}
					}),
					discoverAgentSourcesImpl,
					connectClientImpl: async () => connectedClient({}),
					buildMessagePartsImpl: async (text) => buildParts(text),
					getStoredAccessTokenImpl: async () => undefined
				}
			);
		} finally {
			globalThis.fetch = originalFetch;
		}

		expect(defaultFetchCalls).toEqual([]);
		expect(explicitFetchCalls.some((url) => url.includes(explicitSourceKey))).toBe(true);
	});
});

it("uses the login's catalog even when the composer has another saved workspace", async () => {
	const source = createDefaultRegistryAgentSource("development");
	const registry = { account: { userId: "user", homeWorkspaceId: "home", workspaces: [{ id: "team", name: "Team", organizationType: "Team" as const }] }, accountScope: "scope", workspace: { id: "team", name: "Team", organizationType: "Team" as const } };
	const agent = discoveredAgent({ source, sourceKey: source.sourceKey, agentKey: "scoped-team", registry });
	const saved = settings(agent);
	saved.environments.development.registryAccounts = { scope: { workspaceId: "home", selectedAgentKeys: { team: agent.agentKey } } };
	const before = JSON.stringify(saved);
	const connect = vi.fn(async () => ({ agentCard, client: { sendMessage: vi.fn(async () => message("reply", "agent", "Hello")) } } as unknown as ConnectedClient));
	const result = await runHeadless(options({}), {
		loadChatSettingsImpl: () => ({ settings: saved }),
		discoverAgentSourcesImpl: async (sources) => {
			expect(sources.map((item) => item.type)).toContain("registry");
			return { sources: [source], agents: [agent, discoveredAgent()], errors: [], registry };
		},
		connectClientImpl: connect, getStoredAccessTokenImpl: async () => undefined,
		stdout: { write: () => undefined }, stderr: { write: () => undefined },
		createChatSessionLoggerImpl: () => ({ logger: createMockLogger() })
	});
	expect(result).toBe(0);
	expect(connect).toHaveBeenCalledOnce();
	const connected = await connect.mock.results[0].value;
	expect(connected.client.sendMessage).toHaveBeenCalledWith(expect.objectContaining({
		message: expect.objectContaining({ contextId: "" })
	}));
	expect(JSON.stringify(saved)).toBe(before);
});

it("does not invoke a local fallback when workspace validation fails", async () => {
	const localAgent = discoveredAgent();
	const connect = vi.fn();
	await expect(runHeadless(options({ agentSelector: "@team-agent" }), {
		loadChatSettingsImpl: () => ({ settings: settings(localAgent) }),
		discoverAgentSourcesImpl: async () => ({
			...discoveryResult(localAgent), workspaceAccount: { userId: "user", workspaces: [] }
		}),
		connectClientImpl: connect,
		stdout: { write: () => undefined }, stderr: { write: () => undefined },
		createChatSessionLoggerImpl: () => ({ logger: createMockLogger() })
	})).rejects.toThrow("Workspace selection failed");
	expect(connect).not.toHaveBeenCalled();
});

it("passes --file paths to the message builder", async () => {
	const selected = discoveredAgent();
	const buildMessagePartsImpl = vi.fn(async (text: string) => buildParts(text));
	await expect(runHeadless(options({ agentSelector: "@team-agent", files: ["./app.py", "notes.md"] }), {
		loadChatSettingsImpl: () => ({ settings: settings(selected) }),
		discoverAgentSourcesImpl: async () => discoveryResult(selected),
		connectClientImpl: async () => connectedClient({}),
		buildMessagePartsImpl,
		getStoredAccessTokenImpl: async () => undefined,
		stdout: { write: () => undefined }, stderr: { write: () => undefined },
		createChatSessionLoggerImpl: () => ({ logger: createMockLogger() })
	})).resolves.toBe(0);
	expect(buildMessagePartsImpl).toHaveBeenCalledWith("hello", ["./app.py", "notes.md"]);
});

it("stops before any request when a file cannot be attached", async () => {
	const discover = vi.fn();
	const connect = vi.fn();
	await expect(runHeadless(options({ agentSelector: "@team-agent", files: ["./missing.txt"] }), {
		loadChatSettingsImpl: () => ({ settings: settings(discoveredAgent()) }),
		discoverAgentSourcesImpl: discover,
		connectClientImpl: connect,
		stdout: { write: () => undefined }, stderr: { write: () => undefined },
		createChatSessionLoggerImpl: () => ({ logger: createMockLogger() })
	})).rejects.toThrow("'./missing.txt' is not attached: no such file");
	expect(discover).not.toHaveBeenCalled();
	expect(connect).not.toHaveBeenCalled();
});

/** Exercise real headless rendering, including the final task after stream events. */
it.each(["send-message", "streaming-message"] as const)("selects one canonical answer in %s output", async (requestMode) => {
	const stdout = createStream();
	const stderr = createStream();
	const answer = Artifact.fromJSON({ artifactId: "aion:assistant-answer",
		parts: [{ text: "Canonical answer" }], metadata: { "aion:sourceMessageId": "absent" } });
	const finalTask = task({ history: [message("fallback", "agent", "Message fallback")],
		artifacts: [answer, Artifact.fromJSON({ artifactId: "aion:stream-delta", parts: [{ text: "Draft" }] })] });
	await runHeadlessForTest(options({ requestMode }), {
		stdout: stdout.stream, stderr: stderr.stream,
		loadChatSettingsImpl: () => ({ settings: settings() }),
		discoverAgentSourcesImpl: async () => discoveryResult(),
		connectClientImpl: async () => connectedClient({
			card: { ...agentCard, capabilities: { extensions: [], streaming: true } },
			sendMessage: vi.fn(async () => finalTask),
			streamEvents: [streamArtifactUpdate("Draft"),
				{ payload: { $case: "artifactUpdate", value: {
					...TaskArtifactUpdateEvent.fromJSON({ taskId: "task-1", contextId: "context-1" }), artifact: answer } } },
				streamStatusUpdate("Status fallback"),
				{ payload: { $case: "task", value: finalTask } }]
		}),
		buildMessagePartsImpl: async (text) => buildParts(text),
		getStoredAccessTokenImpl: async () => undefined
	});
	expect(stdout.output()).toBe("Canonical answer\n");
	expect(stderr.output()).toBe("");
});


it.each(["", " \n\t"])("does not restore draft text after a blank answer (%j)", async (blank) => {
	const stdout = createStream();
	const stderr = createStream();
	const answerEvent = (text: string): StreamResponse => ({ payload: { $case: "artifactUpdate", value:
		TaskArtifactUpdateEvent.fromJSON({ taskId: "task-1", contextId: "context-1",
			artifact: { artifactId: "aion:assistant-answer", parts: [{ text }] } }) } });
	await runHeadlessForTest(options({ requestMode: "streaming-message" }), {
		stdout: stdout.stream, stderr: stderr.stream,
		loadChatSettingsImpl: () => ({ settings: settings() }),
		discoverAgentSourcesImpl: async () => discoveryResult(),
		connectClientImpl: async () => connectedClient({
			card: { ...agentCard, capabilities: { extensions: [], streaming: true } },
			streamEvents: [streamArtifactUpdate("Draft"), answerEvent("obsolete"), answerEvent(blank),
				{ payload: { $case: "task", value: task({
					history: [message("fallback", "agent", "Do not restore")],
					artifacts: [Artifact.fromJSON({ artifactId: "aion:stream-delta", parts: [{ text: "Draft" }] })]
				}) } }]
		}),
		buildMessagePartsImpl: async (text) => buildParts(text),
		getStoredAccessTokenImpl: async () => undefined
	});
	expect(stdout.output()).toBe("");
	expect(stderr.output()).toContain("no agent message");
});

describe("runHeadless exit codes", () => {
	const streamingCard = {
		...agentCard,
		capabilities: { extensions: [], streaming: true }
	};

	function statusEvent(state: TaskState, text?: string): StreamResponse {
		return {
			payload: {
				$case: "statusUpdate",
				value: {
					taskId: "t1",
					contextId: "context-1",
					status: {
						state,
						message: text ? message("agent-1", "agent", text, "t1") : undefined,
						timestamp: undefined
					},
					metadata: undefined
				}
			}
		};
	}

	function taskEvent(state: TaskState): StreamResponse {
		return { payload: { $case: "task", value: taskWithState(state) } };
	}

	function taskWithState(state: TaskState, text?: string): Task {
		return task({
			id: "t1",
			status: {
				state,
				message: text ? message("agent-1", "agent", text, "t1") : undefined,
				timestamp: undefined
			}
		});
	}

	async function run(
		requestMode: HeadlessRunOptions["requestMode"],
		responseMode: HeadlessRunOptions["responseMode"],
		client: ConnectedClient
	): Promise<{ code: number; stdout: string; stderr: string }> {
		const stdout = createStream();
		const stderr = createStream();
		const code = await runHeadlessForTest(options({ requestMode, responseMode }), {
			stdout: stdout.stream,
			stderr: stderr.stream,
			loadChatSettingsImpl: () => ({ settings: settings() }),
			discoverAgentSourcesImpl: async () => discoveryResult(),
			connectClientImpl: async () => client,
			buildMessagePartsImpl: async (text) => buildParts(text),
			getStoredAccessTokenImpl: async () => undefined
		});
		return { code, stdout: stdout.output(), stderr: stderr.output() };
	}

	const cases: Array<{ state: TaskState; code: number; notice?: string }> = [
		{ state: TaskState.TASK_STATE_COMPLETED, code: 0 },
		{ state: TaskState.TASK_STATE_FAILED, code: 1, notice: "Task t1 ended failed." },
		{ state: TaskState.TASK_STATE_REJECTED, code: 1, notice: "Task t1 ended rejected." },
		{ state: TaskState.TASK_STATE_CANCELED, code: 1, notice: "Task t1 ended canceled." },
		{ state: TaskState.TASK_STATE_INPUT_REQUIRED, code: 3 },
		{ state: TaskState.TASK_STATE_AUTH_REQUIRED, code: 3 },
		{
			state: TaskState.TASK_STATE_WORKING,
			code: 1,
			notice: "Task t1 ended before a final state (working)."
		},
		{
			state: TaskState.TASK_STATE_SUBMITTED,
			code: 1,
			notice: "Task t1 ended before a final state (submitted)."
		}
	];
	const responseModes = ["message-output", "a2a-protocol"] as const;

	for (const { state, code, notice } of cases) {
		for (const responseMode of responseModes) {
			const label = `${TaskState[state]} in ${responseMode}`;
			const expectedNotice = responseMode === "a2a-protocol" ? undefined : notice;

			it(`exits ${code} for a sent message whose task is ${label}`, async () => {
				const result = await run(
					"send-message",
					responseMode,
					connectedClient({
						sendMessage: vi.fn(async () => taskWithState(state, "agent reply"))
					})
				);

				expect(result.code).toBe(code);
				if (expectedNotice) {
					expect(result.stderr).toBe(`${expectedNotice}\n`);
				} else {
					expect(result.stderr).not.toContain("Task t1 ended");
				}
				if (responseMode === "a2a-protocol") {
					const lines = result.stdout.trimEnd().split("\n");
					expect(lines).toHaveLength(1);
					expect(JSON.parse(lines[0])).toMatchObject({
						task: {
							id: "t1",
							status: {
								state: TaskState[state],
								message: { role: "ROLE_AGENT", parts: [{ text: "agent reply" }] }
							}
						}
					});
					expect(result.stdout).not.toContain("$case");
				}
			});

			it(`exits ${code} for a stream whose task is ${label}`, async () => {
				const final = state === TaskState.TASK_STATE_SUBMITTED
					? [taskEvent(state)]
					: [taskEvent(TaskState.TASK_STATE_SUBMITTED), statusEvent(state, "agent reply")];
				const result = await run(
					"streaming-message",
					responseMode,
					connectedClient({ card: streamingCard, streamEvents: final })
				);

				expect(result.code).toBe(code);
				if (expectedNotice) {
					expect(result.stderr).toBe(`${expectedNotice}\n`);
				} else {
					expect(result.stderr).not.toContain("Task t1 ended");
				}
				if (responseMode === "a2a-protocol") {
					const lines = result.stdout.trimEnd().split("\n").map((line) => JSON.parse(line));
					expect(lines).toHaveLength(final.length);
					expect(lines[0]).toMatchObject({ task: { id: "t1" } });
					if (final.length > 1) {
						expect(lines[1]).toMatchObject({
							statusUpdate: {
								taskId: "t1",
								status: {
									state: TaskState[state],
									message: { role: "ROLE_AGENT", parts: [{ text: "agent reply" }] }
								}
							}
						});
					}
					expect(result.stdout).not.toContain("$case");
					expect(result.stdout).not.toContain('"payload"');
				}
			});
		}
	}

	it("prints the agent's reply to stdout before the stderr line of a failed task", async () => {
		const result = await run(
			"send-message",
			"message-output",
			connectedClient({
				sendMessage: vi.fn(async () =>
					taskWithState(TaskState.TASK_STATE_FAILED, "The agent stopped on an unexpected error.")
				)
			})
		);

		expect(result.stdout).toBe("The agent stopped on an unexpected error.\n");
		expect(result.stderr).toBe("Task t1 ended failed.\n");
	});

	it("prints the question of a task that waits for input and exits 3", async () => {
		const result = await run(
			"streaming-message",
			"message-output",
			connectedClient({
				card: streamingCard,
				streamEvents: [
					taskEvent(TaskState.TASK_STATE_SUBMITTED),
					statusEvent(TaskState.TASK_STATE_INPUT_REQUIRED, "Which account?")
				]
			})
		);

		expect(result).toEqual({ code: 3, stdout: "Which account?\n", stderr: "" });
	});

	for (const responseMode of responseModes) {
		it(`exits 0 when the agent answers with a message in ${responseMode}`, async () => {
			const sent = await run(
				"send-message",
				responseMode,
				connectedClient({
					sendMessage: vi.fn(async () => message("agent-1", "agent", "answer"))
				})
			);
			const streamed = await run(
				"streaming-message",
				responseMode,
				connectedClient({
					card: streamingCard,
					streamEvents: [
						{ payload: { $case: "message", value: message("agent-1", "agent", "answer") } }
					]
				})
			);

			expect([sent.code, streamed.code]).toEqual([0, 0]);
			expect(sent.stderr + streamed.stderr).toBe("");
			if (responseMode === "a2a-protocol") {
				const json = { messageId: "agent-1", contextId: "context-1", role: "ROLE_AGENT", parts: [{ text: "answer", mediaType: "text/plain" }] };
				expect(JSON.parse(sent.stdout)).toEqual({ message: json });
				expect(JSON.parse(streamed.stdout)).toEqual({ message: json });
			}
		});
	}

	it("exits 1 when a stream ends before any event", async () => {
		const result = await run(
			"streaming-message",
			"message-output",
			connectedClient({ card: streamingCard, streamEvents: [] })
		);

		expect(result.code).toBe(1);
		expect(result.stderr).toBe("The response ended before the agent answered.\n");
	});

	it("keeps exiting 0 for a completed task that a stream updates with artifacts only", async () => {
		const result = await run(
			"streaming-message",
			"message-output",
			connectedClient({
				card: streamingCard,
				streamEvents: [
					taskEvent(TaskState.TASK_STATE_WORKING),
					{
						payload: {
							$case: "artifactUpdate",
							value: { ...(streamArtifactUpdate("hi").payload!.value as TaskArtifactUpdateEvent), taskId: "t1" }
						}
					},
					statusEvent(TaskState.TASK_STATE_COMPLETED)
				]
			})
		);

		expect(result).toEqual({ code: 0, stdout: "hi\n", stderr: "" });
	});
});
