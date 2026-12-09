import { describe, expect, it, vi } from "vitest";

import { SourceCredentials } from "../src/lib/sourceCredentials.js";
import { CredentialDestinationError } from "../src/lib/credentialErrors.js";

import {
	discoverAgentSources,
	selectDiscoveredAgent
} from "../src/lib/agents/discovery.js";
import {
	type AgentSourceRecord,
	type DiscoveredAgentRecord,
	createDefaultLocalAgentSource,
	createDefaultRegistryAgentSource,
	createExplicitAgentSource,
	isTransientAgentSource
} from "../src/lib/agents/model.js";
import type {
	ChatSessionLogger,
	ChatSessionLogLevel
} from "../src/lib/sessionLogger.js";

interface LoggedEvent {
	level: ChatSessionLogLevel;
	event: string;
	data?: Record<string, unknown>;
}

function createMockSessionLogger(): ChatSessionLogger & { events: LoggedEvent[] } {
	const events: LoggedEvent[] = [];
	const log =
		(level: ChatSessionLogLevel) =>
		(event: string, data?: Record<string, unknown>): void => {
			events.push({ level, event, data });
		};
	return {
		chatSessionId: "test-session",
		logFilePath: "memory",
		level: "debug",
		debug: log("debug"),
		info: log("info"),
		warn: log("warn"),
		error: log("error"),
		flush: () => undefined,
		events
	};
}

function findLoggedEvent(
	logger: { events: LoggedEvent[] },
	event: string,
	predicate: (data: Record<string, unknown>) => boolean = () => true
): LoggedEvent | undefined {
	return logger.events.find(
		(entry) => entry.event === event && predicate(entry.data ?? {})
	);
}

const agentCard = {
	name: "Command Agent",
	description: "Runs commands.",
	url: "http://localhost:8000/agents/command-agent/",
	version: "1.0.0",
	protocolVersion: "0.3.0",
	capabilities: {},
	defaultInputModes: ["text"],
	defaultOutputModes: ["text"],
	skills: []
};

function discoveredAgent(
	id: string,
	sourceKey: string
): DiscoveredAgentRecord {
	const source: AgentSourceRecord = {
		sourceKey,
		type: "manifest",
		url: `http://localhost/${sourceKey}`,
		description: sourceKey,
		enabled: true
	};
	return {
		agentKey: `${sourceKey}:${id}`,
		agentId: id,
		id,
		path: `/agents/${id}`,
		sourceKey,
		source,
		agentCardUrl: `http://localhost/${sourceKey}/${id}/.well-known/agent-card.json`,
		lastSeenAt: "2026-04-29T00:00:00.000Z",
		status: "available",
		connectionUrl: `http://localhost/${sourceKey}`,
		connectionAgentId: id
	};
}

describe("discoverAgentSources", () => {
	it("discovers manifest agents and loads their cards", async () => {
		const fetchImpl = vi.fn(async (url: string | URL | Request) => {
			const nextUrl = String(url);
			if (nextUrl === "http://localhost:8000/.well-known/manifest.json") {
				return new Response(
					JSON.stringify({
						endpoints: {
							"command-agent": "/agents/command-agent"
						}
					}),
					{ status: 200 }
				);
			}
			if (
				nextUrl ===
				"http://localhost:8000/agents/command-agent/.well-known/agent-card.json"
			) {
				return new Response(JSON.stringify(agentCard), { status: 200 });
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;

		const result = await discoverAgentSources(
			[createDefaultLocalAgentSource()],
			fetchImpl
		);

		expect(result.errors).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			sourceKey: "default-localhost-8000",
			type: "manifest",
			status: "available"
		});
		expect(result.agents[0]).toMatchObject({
			id: "command-agent",
			agentCardName: "Command Agent",
			connectionUrl: "http://localhost:8000",
			connectionAgentId: "command-agent"
		});
	});

	it("falls back from explicit manifest lookup to direct agent-card lookup", async () => {
		const fetchImpl = vi.fn(async (url: string | URL | Request) => {
			const nextUrl = String(url);
			if (nextUrl === "http://localhost:9000/.well-known/agent-card.json") {
				return new Response(
					JSON.stringify({
						...agentCard,
						name: "Direct Agent",
						url: "http://localhost:9000/"
					}),
					{ status: 200 }
				);
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;

		const result = await discoverAgentSources(
			[createExplicitAgentSource("http://localhost:9000")],
			fetchImpl
		);

		expect(result.errors).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			type: "agentCard",
			status: "available",
			description: "Provided with --url"
		});
		expect(result.agents[0]).toMatchObject({
			id: "Direct Agent",
			connectionUrl: "http://localhost:9000/.well-known/agent-card.json"
		});
		expect(isTransientAgentSource(result.sources[0])).toBe(true);
	});

	it("uses the resolved direct card URL instead of the card rpc URL for connection", async () => {
		const fetchImpl = vi.fn(async (url: string | URL | Request) => {
			const nextUrl = String(url);
			if (
				nextUrl ===
				"http://localhost:9000/agents/direct/.well-known/agent-card.json"
			) {
				return new Response(
					JSON.stringify({
						...agentCard,
						name: "Nested Direct Agent",
						url: "http://localhost:9000/rpc/direct"
					}),
					{ status: 200 }
				);
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;

		const result = await discoverAgentSources(
			[
				createExplicitAgentSource(
					"http://localhost:9000/agents/direct/.well-known/agent-card.json"
				)
			],
			fetchImpl
		);

		expect(result.errors).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			type: "agentCard",
			url: "http://localhost:9000/agents/direct/.well-known/agent-card.json"
		});
		expect(result.agents[0]).toMatchObject({
			id: "Nested Direct Agent",
			connectionUrl:
				"http://localhost:9000/agents/direct/.well-known/agent-card.json"
		});
	});

	it("records explicit source errors without throwing", async () => {
		const fetchImpl = vi.fn(
			async () => new Response("", { status: 404 })
		) as unknown as typeof fetch;

		const result = await discoverAgentSources(
			[createExplicitAgentSource("http://localhost:9000")],
			fetchImpl
		);

		expect(result.agents).toEqual([]);
		expect(result.errors[0]?.source).toMatchObject({
			type: "manifest",
			status: "unavailable",
			description: "Provided with --url"
		});
	});

	it("discovers registry identities through GraphQL and direct agent cards", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const graphQLFetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
			const nextUrl = String(url);
			if (nextUrl === "http://localhost:8080/api/graphql") {
				const body = JSON.parse(String(init?.body)) as { query: string };
				if (body.query.includes("query LoginBootstrap")) {
					return new Response(
						JSON.stringify({
							data: {
								login: {
									activeOrganizationId: "org-1",
									nextRoute: null,
									email: null,
									name: null
								}
							}
						}),
						{ status: 200 }
					);
				}
				if (body.query.includes("query CurrentUser")) {
					return new Response(
						JSON.stringify({
							data: {
								user: {
									id: "user-1",
									homeOrganization: { id: "org-1", name: "Org" },
									agentIdentity: {
										id: "identity-personal",
										name: "Personal Agent",
										atName: "@me",
										a2aUrl: null,
										agentType: "Personal",
										organizationId: "org-1",
										updatedAt: "2026-05-01T00:00:00Z"
									}
								}
							}
						}),
						{ status: 200 }
					);
				}
				return new Response(
					JSON.stringify({
						data: {
							agentIdentityDetails: [
								{
									identity: {
										id: "identity-team",
										name: "Team Agent",
										atName: "@team-agent",
										a2aUrl: "http://registry.example/agents/team-agent",
										agentType: "Principal",
										userId: null,
										organizationId: "org-1",
										systemKey: null,
										website: null,
										email: null,
										biography: null,
										avatarImageUrl: null,
										backgroundImageUrl: null,
										updatedAt: "2026-05-01T00:00:00Z",
										notes: null
									},
									distributionUsages: [
										{ distributionId: "dist-1", networkType: "A2A" }
									]
								}
							]
						}
					}),
					{ status: 200 }
				);
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;
		const agentCardFetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
			const nextUrl = String(url);
			if (
				nextUrl ===
				"http://registry.example/agents/team-agent/.well-known/agent-card.json"
			) {
				const headers = new Headers(init?.headers);
				expect(headers.get("Authorization")).toBeNull();
				return new Response(JSON.stringify(agentCard), { status: 200 });
			}
			return new Response("", { status: 404 });
		}) as unknown as typeof fetch;
		const appAuthenticatedFetch = vi.fn(
			async (url: string | URL | Request, init?: RequestInit) => {
				const headers = new Headers(init?.headers);
				headers.set("Authorization", "Bearer cli-token");
				return agentCardFetchImpl(url, { ...init, headers });
			}
		) as unknown as typeof fetch;
		const logger = createMockSessionLogger();

		const result = await discoverAgentSources([source], appAuthenticatedFetch, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: async () => "access-token",
			graphQLFetchImpl,
			sourceFetchImpl: () => agentCardFetchImpl,
			logger
		});

		expect(result.errors).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			type: "registry",
			status: "available"
		});
		expect(result.agents[0]).toMatchObject({
			agentId: "identity-team",
			id: "team-agent",
			agentHandle: "@team-agent",
			connectionUrl:
				"http://registry.example/agents/team-agent/.well-known/agent-card.json"
		});
		expect(appAuthenticatedFetch).not.toHaveBeenCalled();
		expect(findLoggedEvent(logger, "source.discovery.started")).toBeDefined();
		expect(
			findLoggedEvent(
				logger,
				"graphql.request",
				(data) => data.operationName === "LoginBootstrap"
			)
		).toMatchObject({
			level: "debug",
			data: { variables: { token: "[REDACTED]" } }
		});
		expect(
			findLoggedEvent(logger, "registry.agent_identities.loaded")?.data
		).toMatchObject({
			organizationId: "org-1",
			resolvedIdentityCount: 1
		});
		expect(
			findLoggedEvent(logger, "agent_card.request")?.data
		).toMatchObject({
			sourceKey: "aion-registry-development",
			identityId: "identity-team"
		});
		expect(
			findLoggedEvent(logger, "source.discovery.completed")?.data
		).toMatchObject({
			sourceKey: "aion-registry-development",
			agentCount: 1
		});
	});

	it("explains a blocked registry agent card without asking for login or forwarding credentials", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const account = vi.fn(async (_request?: { forceRefresh?: boolean }) => "account-secret");
		const network = vi.fn<typeof fetch>(async (_input, init) => {
			const { query } = JSON.parse(String(init?.body)) as { query: string };
			if (query.includes("query LoginBootstrap")) {
				return Response.json({ data: { login: { activeOrganizationId: "org-1", nextRoute: null } } });
			}
			if (query.includes("query CurrentUser")) {
				return Response.json({ data: { user: {
					id: "user-1", homeOrganization: { id: "org-1" },
					agentIdentity: { id: "personal", organizationId: "org-1", a2aUrl: null }
				} } });
			}
			return Response.json({ data: { agentIdentityDetails: [{ identity: {
				id: "nfl", name: "NFL Stats", atName: "NFL_Stats",
				a2aUrl: "https://agents.example/distributions/nfl/a2a",
				updatedAt: "2026-01-01T00:00:00Z"
			}, distributionUsages: [] }] } });
		});
		const credentials = new SourceCredentials({
			environmentId: "development", cli: { headers: {} }, accountToken: account,
			fetch: network
		});
		const guarded = credentials.fetch(source);
		try {
			const result = await discoverAgentSources([source], network, {
				environmentId: "development", controlPlaneAccessTokenProvider: account,
				graphQLFetchImpl: guarded, sourceFetchImpl: () => guarded
			});
			const message = result.errors[0]?.error;
			expect(message).toContain("https://agents.example");
			expect(message).toContain('Trusted credential destination for "Aion development registry": http://localhost:8080');
			expect(message).not.toContain("Authentication failed");
			expect(message).not.toContain("/login");
			expect(result.sources[0]?.lastError).toBe(message);
			expect(account).not.toHaveBeenCalledWith({ forceRefresh: true });
			expect(network).toHaveBeenCalledTimes(3);
			for (const [input] of network.mock.calls) {
				expect(new URL(String(input)).origin).toBe("http://localhost:8080");
			}
		} finally {
			credentials.dispose();
		}
	});

	it("does not refresh tokens when a registry request is blocked by its credential destination", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const account = vi.fn(async (_request?: { forceRefresh?: boolean }) => "account-secret");
		const error = new CredentialDestinationError(source, "http://localhost:8080", "https://other.test");
		const graphQLFetchImpl = vi.fn<typeof fetch>(async () => { throw error; });
		const result = await discoverAgentSources([source], vi.fn(), {
			environmentId: "development", controlPlaneAccessTokenProvider: account,
			graphQLFetchImpl
		});
		expect(result.errors[0]?.error).toBe(error.message);
		expect(account).toHaveBeenCalledTimes(1);
		expect(graphQLFetchImpl).toHaveBeenCalledTimes(1);
	});

	it("marks registry sources as login-required when no token is available", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const logger = createMockSessionLogger();
		const result = await discoverAgentSources([source], vi.fn() as unknown as typeof fetch, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: async () => undefined,
			logger
		});

		expect(result.agents).toEqual([]);
		expect(result.errors[0]?.error).toBe("/login to authenticate.");
		expect(result.sources[0]).toMatchObject({
			type: "registry",
			status: "unavailable",
			lastError: "/login to authenticate."
		});
		expect(findLoggedEvent(logger, "registry.auth.token_missing")).toMatchObject({
			level: "warn"
		});
		expect(findLoggedEvent(logger, "source.discovery.failed")).toMatchObject({
			level: "warn",
			data: { error: "/login to authenticate." }
		});
	});

	it("force refreshes the control-plane token and retries registry auth failures", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const claims = Buffer.from(JSON.stringify({ iss: "issuer", sub: "user", org_id: "org-1" })).toString("base64url");
		const stale = "header." + claims + ".old", fresh = "header." + claims + ".new";
		const accessTokenProvider = vi.fn(async (request?: { forceRefresh?: boolean }) =>
			request?.forceRefresh ? fresh : stale
		);
		const graphQLFetchImpl = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
			const headers = init?.headers as Headers;
			if (headers.get("Authorization") === "Bearer " + stale) {
				return new Response("", { status: 401, statusText: "Unauthorized" });
			}

			const body = JSON.parse(String(init?.body)) as { query: string };
			if (body.query.includes("query LoginBootstrap")) {
				return new Response(
					JSON.stringify({ data: { login: { activeOrganizationId: "org-1", nextRoute: null, email: null, name: null } } }),
					{ status: 200 }
				);
			}
			if (body.query.includes("query CurrentUser")) {
				return new Response(
					JSON.stringify({
						data: {
							user: {
								id: "user-1",
								homeOrganization: { id: "org-1", name: "Org" },
								agentIdentity: {
									id: "identity-personal",
									name: "Personal Agent",
									atName: "@me",
									a2aUrl: null,
									agentType: "Personal",
									organizationId: "org-1",
									updatedAt: "2026-01-01T00:00:00Z"
								}
							}
						}
					}),
					{ status: 200 }
				);
			}
			return new Response(
				JSON.stringify({
					data: {
						agentIdentityDetails: [
							{
								identity: {
									id: "identity-team",
									agentType: "Principal",
									userId: null,
									organizationId: "org-1",
									systemKey: null,
									name: "Team Agent",
									a2aUrl: "http://registry.example/agents/team-agent",
									website: null,
									email: null,
									atName: "@team-agent",
									biography: null,
									avatarImageUrl: null,
									backgroundImageUrl: null,
									updatedAt: "2026-01-01T00:00:00Z",
									notes: null
								},
								distributionUsages: []
							}
						]
					}
				}),
				{ status: 200 }
			);
		}) as unknown as typeof fetch;
		const agentCardFetchImpl = vi.fn(async () =>
			new Response(JSON.stringify(agentCard), { status: 200 })
		) as unknown as typeof fetch;

		const result = await discoverAgentSources([source], vi.fn() as unknown as typeof fetch, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: accessTokenProvider,
			graphQLFetchImpl,
			sourceFetchImpl: () => agentCardFetchImpl
		});

		expect(result.errors).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			type: "registry",
			status: "available"
		});
		expect(result.agents[0]).toMatchObject({ id: "team-agent" });
		expect(accessTokenProvider.mock.calls[0]).toEqual([]);
		expect(accessTokenProvider).toHaveBeenNthCalledWith(2, {
			forceRefresh: true, rejectedAccessToken: stale
		});
	});

	it.each(["invalid_grant", "Session ended due to inactivity."])(
		"prompts for explicit login when token refresh fails: %s",
		async (reason) => {
			const source = createDefaultRegistryAgentSource("development");
			const fetchImpl = vi.fn();
			const accessTokenProvider = vi.fn(async () => {
				throw new Error(`WorkOS token refresh failed: ${reason}`);
			});
			const result = await discoverAgentSources([source], fetchImpl, {
				environmentId: "development",
				controlPlaneAccessTokenProvider: accessTokenProvider,
				graphQLFetchImpl: fetchImpl
			});

			expect(result.agents).toEqual([]);
			expect(result.errors[0]?.error).toBe("Authentication failed. Sign in again:\n\n  aio login");
			expect(result.sources[0]).toMatchObject({
				type: "registry",
				status: "unavailable",
				lastError: "Authentication failed. Sign in again:\n\n  aio login"
			});
			expect(accessTokenProvider).toHaveBeenCalledTimes(1);
			expect(fetchImpl).not.toHaveBeenCalled();
		}
	);

	it("prompts for login without retrying discovery when forced refresh finds an inactive session", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const accessTokenProvider = vi.fn()
			.mockResolvedValueOnce("expired-access-token")
			.mockRejectedValueOnce(new Error("WorkOS token refresh failed: Session ended due to inactivity."));
		const graphQLFetchImpl = vi.fn(async () =>
			new Response("", { status: 401, statusText: "Unauthorized" })
		);
		const agentFetchImpl = vi.fn();
		const result = await discoverAgentSources([source], agentFetchImpl, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: accessTokenProvider,
			graphQLFetchImpl
		});

		expect(result.agents).toEqual([]);
		expect(result.errors[0]?.error).toBe("Authentication failed. Sign in again:\n\n  aio login");
		expect(accessTokenProvider).toHaveBeenCalledTimes(2);
		expect(accessTokenProvider).toHaveBeenNthCalledWith(2, { forceRefresh: true, rejectedAccessToken: "expired-access-token" });
		expect(graphQLFetchImpl).toHaveBeenCalledTimes(1);
		expect(agentFetchImpl).not.toHaveBeenCalled();
	});

	it("marks registry sources with control-plane failure when GraphQL fails", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const logger = createMockSessionLogger();
		const graphQLFetchImpl = vi.fn(
			async () => new Response("", { status: 503, statusText: "Unavailable" })
		) as unknown as typeof fetch;

		const result = await discoverAgentSources([source], vi.fn() as unknown as typeof fetch, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: async () => "access-token",
			graphQLFetchImpl,
			logger
		});

		expect(result.agents).toEqual([]);
		expect(result.errors[0]?.error).toBe("Workspace membership lookup failed: Aion Control Plane did not respond.");
		expect(result.sources[0]).toMatchObject({
			type: "registry",
			status: "unavailable",
			lastError: "Workspace membership lookup failed: Aion Control Plane did not respond."
		});
		expect(
			findLoggedEvent(logger, "graphql.response.http_error")?.data
		).toMatchObject({
			operationName: "LoginBootstrap",
			status: 503,
			statusText: "Unavailable"
		});
		expect(findLoggedEvent(logger, "registry.identities.failed")).toMatchObject({
			level: "warn"
		});
	});

	it("marks registry sources with unexpected failure for uncategorized errors", async () => {
		const source = createDefaultRegistryAgentSource("development");
		const graphQLFetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
			const body = JSON.parse(String(init?.body)) as { query: string };
			if (body.query.includes("query LoginBootstrap")) {
				return new Response(
					JSON.stringify({ data: { login: { activeOrganizationId: "org-1", nextRoute: null, email: null, name: null } } }),
					{ status: 200 }
				);
			}
			if (body.query.includes("query CurrentUser")) {
				return new Response(
					JSON.stringify({
						data: {
							user: {
								id: "user-1",
								homeOrganization: { id: "org-1", name: "Org" },
								agentIdentity: {
									id: "identity-personal",
									name: "Personal Agent",
									atName: "@me",
									a2aUrl: null,
									agentType: "Personal",
									organizationId: "org-1",
									updatedAt: "2026-05-01T00:00:00Z"
								}
							}
						}
					}),
					{ status: 200 }
				);
			}
			return new Response(
				JSON.stringify({
					data: {
						agentIdentityDetails: [
							{
								identity: {
									id: "identity-team",
									name: "Team Agent",
									atName: "@team-agent",
									a2aUrl: "http://registry.example/agents/team-agent",
									agentType: "Principal",
									userId: null,
									organizationId: "org-1",
									systemKey: null,
									website: null,
									email: null,
									biography: null,
									avatarImageUrl: null,
									backgroundImageUrl: null,
									updatedAt: "2026-05-01T00:00:00Z",
									notes: null
								},
								distributionUsages: []
							}
						]
					}
				}),
				{ status: 200 }
			);
		}) as unknown as typeof fetch;
		const sourceFetchImpl = vi.fn(
			() => async () => {
				throw new Error("opaque failure");
			}
		);

		const result = await discoverAgentSources([source], vi.fn() as unknown as typeof fetch, {
			environmentId: "development",
			controlPlaneAccessTokenProvider: async () => "access-token",
			graphQLFetchImpl,
			sourceFetchImpl
		});

		expect(result.agents).toEqual([]);
		expect(result.sources[0]).toMatchObject({
			type: "registry",
			status: "unavailable",
			lastError: expect.stringContaining("Unexpected error.")
		});
	});

	it("prefers an explicit source when selecting a requested agent id", () => {
		const selected = selectDiscoveredAgent(
			[
				discoveredAgent("command-agent", "default-localhost-8000"),
				discoveredAgent("command-agent", "cli-explicit")
			],
			{
				requestedAgentId: "command-agent",
				explicitSourceKey: "cli-explicit"
			}
		);

		expect(selected?.sourceKey).toBe("cli-explicit");
	});
});
