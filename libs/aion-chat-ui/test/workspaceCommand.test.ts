import { readFile, readdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { getOperationAST, parse } from "graphql";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createDefaultRegistryAgentSource } from "../src/lib/agents/model.js";
import { loadChatSettings, resolveAionConfigDirectory, resolveChatSettingsPath } from "../src/lib/chatSettings.js";
import { SourceCredentials } from "../src/lib/sourceCredentials.js";
import { registryTokenScopes } from "../src/lib/accountRequests.js";
import { getStoredAccessToken } from "../src/lib/workosAuth.js";
import { runWorkspaceCommand } from "../src/workspace.js";
import { isolateChatConfig } from "./isolatedChatConfig.js";

const home = { id: "019ea602-925f-7d7d-b319-2f257e59b000", name: "Personal Workspace" };
const team = { id: "019ea602-925f-7d7d-b319-2f257e59b001", name: "Research" };
const namesake = { id: "019ea602-925f-7d7d-b319-2f257e59b002", name: "Personal Workspace" };

beforeEach(isolateChatConfig);
beforeEach(() => {
	vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => { vi.restoreAllMocks(); });

/** An unscoped refresh defaults to home. Each success invalidates the previous token. */
function device(organizations = [home, team]) {
	let validRefresh = "initial-" + resolveAionConfigDirectory();
	let stored: string | undefined = validRefresh;
	const requested: (string | null)[] = [];
	const prepared: string[] = [];
	const activeIds = new Map<string, string>();
	const options = {
		readiness: "Ready", confirmedId: undefined as string | undefined, denySwitch: false,
		ignoreSelection: false, defaultOrganization: "org_home", rejectBootstrapOnceIn: ""
	};
	const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
	const fetchImpl: typeof fetch = async (input, init) => {
		const url = String(input);
		if (url.endsWith("/auth/cli/config")) return json({
			apiBaseUrl: "https://api.aion.to", authProvider: "workos", authMode: "cliDevice",
			workos: { clientId: "client_test", issuer: "https://id.example",
				deviceAuthorizationUrl: "https://id.example/device", tokenUrl: "https://id.example/token",
				refreshTokenUrl: "https://id.example/token", supportsDirectRefresh: true }
		});
		if (url === "https://id.example/token") {
			const form = new URLSearchParams(String(init?.body));
			expect(form.get("refresh_token")).toBe(validRefresh);
			expect(form.get("client_id")).toBe("client_test");
			const selected = form.get("organization_id");
			requested.push(selected);
			if (selected && options.denySwitch) return json({ error: "sso_required" }, 403);
			const org = options.ignoreSelection ? "org_home" : selected ?? options.defaultOrganization;
			const claims = { iss: "https://id.example", sub: "user", org_id: org, n: requested.length };
			const token = "header." + Buffer.from(JSON.stringify(claims)).toString("base64url") + ".sig";
			activeIds.set(token, org === "org_home" ? home.id : org.slice(4));
			validRefresh += "-rotated";
			return json({ access_token: token, refresh_token: validRefresh });
		}
		expect(url).toMatch(/\/api\/graphql$/);
		const token = new Headers(init?.headers).get("Authorization")?.slice(7) ?? "";
		expect(activeIds.has(token)).toBe(true);
		const { query, variables } = JSON.parse(String(init?.body));
		const operationName = getOperationAST(parse(query))?.name?.value;
		switch (operationName) {
			case "LoginBootstrap":
				expect(variables.token).toBe(token);
				if (options.rejectBootstrapOnceIn === activeIds.get(token)) {
					options.rejectBootstrapOnceIn = "";
					return json({}, 401);
				}
				return json({ data: { login: {
					activeOrganizationId: activeIds.get(token) === home.id ? home.id : options.confirmedId ?? activeIds.get(token)
				} } });
			case "CurrentUser": return json({ data: { user: {
				id: "user", homeOrganization: home, memberships: organizations.map(organization => ({ organization })),
				agentIdentity: { id: "personal-agent" }
			} } });
			case "PrepareWorkspaceAuthentication":
				prepared.push(variables.organizationId);
				return json({ data: { prepareWorkspaceAuthentication: {
					status: options.readiness, organizationId: variables.organizationId,
					workOSOrganizationId: variables.organizationId === home.id ? "org_home" : "org_" + variables.organizationId,
					message: "Workspace preparation is unavailable."
				} } });
			default: throw new Error("Unexpected operation: " + operationName);
		}
	};
	const auth = { fetchImpl, credentialStore: {
		getRefreshToken: async () => stored,
		setRefreshToken: async (_env: string, value: string) => { stored = value; },
		deleteRefreshToken: async () => { stored = undefined; }
	} };
	const settingsPath = resolveChatSettingsPath();
	const run = (selector?: string) => runWorkspaceCommand(selector, settingsPath, auth);
	const preference = () => Object.values(loadChatSettings(settingsPath).settings.environments.production.registryAccounts ?? {})[0]?.workspaceId;
	function replaceLogin() {
		validRefresh += "-fresh-login";
		stored = validRefresh;
	}
	return { run, auth, requested, prepared, preference, options, replaceLogin };
}

describe("aio workspace", () => {
	it.each([home, team])("refreshes the correct credential if Aion rejects the $name bootstrap", async workspace => {
		const d = device();
		d.options.rejectBootstrapOnceIn = workspace.id;
		await expect(d.run(team.id)).resolves.toContain("Research");
		expect(d.requested).toEqual(workspace === home
			? [null, null, "org_" + team.id]
			: [null, "org_" + team.id, "org_" + team.id]);
		expect(d.preference()).toBe(team.id);
		await expect(d.run()).resolves.toContain(team.id + "  (current)");
	});

	it("lists names and IDs, marks only the active login, and resolves duplicate names by UUID", async () => {
		const d = device([home, team, namesake]);
		const listing = await d.run();
		expect(listing).toContain(`${home.name}  ${home.id}  (current)`);
		expect(listing).toContain(namesake.id);
		expect(listing.match(/\(current\)/g)).toHaveLength(1);
		await expect(d.run("Personal Workspace")).rejects.toThrow(new RegExp(home.id + ".*" + namesake.id));
		expect(d.prepared).toEqual([]);
		expect(d.requested).toEqual([null]);
		expect(d.preference()).toBeUndefined();
		expect(console.error).not.toHaveBeenCalled();
		await expect(d.run(namesake.id.toUpperCase())).resolves.toBe(
			`${namesake.name} (${namesake.id}) is your active workspace.`
		);
		expect(console.error).toHaveBeenCalledWith(`Switching to ${namesake.name} (${namesake.id})...`);
		expect(d.prepared).toEqual([namesake.id]);
		expect(d.preference()).toBe(namesake.id);
	});

	it("switches by name, retains the organization on later refreshes and avoids a redundant switch", async () => {
		const d = device();
		const confirmation = `${team.name} (${team.id}) is your active workspace.`;
		await expect(d.run("research")).resolves.toBe(confirmation);
		expect(console.error).toHaveBeenCalledWith(`Switching to ${team.name} (${team.id})...`);
		expect(d.prepared).toEqual([team.id]);
		expect(d.requested).toEqual([null, "org_" + team.id]);
		expect(d.preference()).toBe(team.id);
		await getStoredAccessToken("production", { ...d.auth, forceRefresh: true });
		expect(d.requested.at(-1)).toBe("org_" + team.id);
		await expect(d.run()).resolves.toContain(`${team.name}  ${team.id}  (current)`);
		await expect(d.run(team.id)).resolves.toBe(confirmation);
		expect(console.error).toHaveBeenCalledTimes(1);
		expect(d.prepared).toEqual([team.id]);
	});

	it("checks the shared login before sending from an open chat", async () => {
		const d = device();
		// The shell and chat have independent access-token caches and one saved login.
		vi.resetModules();
		const chatAuth = await import("../src/lib/workosAuth.js");
		const accountToken = () => chatAuth.getStoredAccessToken("production", d.auth);
		const startingToken = (await accountToken())!;
		const source = createDefaultRegistryAgentSource("production");
		const transport = vi.fn<typeof fetch>(async () => new Response(null, { status: 200 }));
		const credentials = new SourceCredentials({
			environmentId: "production", cli: { headers: {} }, accountToken, fetch: transport
		});
		const sendFrom = (token: string) => credentials.fetch(source, undefined, registryTokenScopes(token).workspace);

		await d.run();
		const refreshCount = d.requested.length;
		expect(await accountToken()).toBe(startingToken);
		expect(d.requested).toHaveLength(refreshCount);

		await d.run(team.id);
		await expect(sendFrom(startingToken)(source.url)).rejects.toThrow("The login workspace changed");
		expect(transport).not.toHaveBeenCalled();
		const switchedToken = (await accountToken())!;
		expect(d.requested.at(-1)).toBe("org_" + team.id);
		await sendFrom(switchedToken)(source.url);
		expect(new Headers(transport.mock.calls[0][1]?.headers).get("Authorization")).toBe("Bearer " + switchedToken);

		await d.auth.credentialStore.deleteRefreshToken();
		await expect(sendFrom(switchedToken)(source.url)).rejects.toThrow("requires an account");
		expect(transport).toHaveBeenCalledTimes(1);
	});

	it("observes a changed workspace on an unscoped refresh from another process", async () => {
		const d = device();
		vi.resetModules();
		const chatAuth = await import("../src/lib/workosAuth.js");
		const chatToken = () => chatAuth.getStoredAccessToken("production", d.auth);
		const startingScope = registryTokenScopes((await chatToken())!).workspace;

		d.options.defaultOrganization = "org_" + team.id;
		const renewed = await getStoredAccessToken("production", { ...d.auth, forceRefresh: true });
		const renewedScope = registryTokenScopes(renewed!).workspace;
		expect(renewedScope).not.toBe(startingScope);
		expect(registryTokenScopes((await chatToken())!).workspace).toBe(renewedScope);
		expect(d.requested).toEqual([null, null, null]);
	});

	it("keeps the selected workspace when a saved login predates cache tracking", async () => {
		const d = device();
		await d.run(team.id);
		const directory = path.join(resolveAionConfigDirectory(), "workos-sessions");
		const [name] = await readdir(directory);
		const file = path.join(directory, name);
		const { organizationId, tokenHashes } = JSON.parse(await readFile(file, "utf8"));
		await writeFile(file, JSON.stringify({ organizationId, tokenHashes }));

		const count = d.requested.length;
		const token = await getStoredAccessToken("production", d.auth);
		expect(d.requested.slice(count)).toEqual(["org_" + team.id]);
		expect(await getStoredAccessToken("production", d.auth)).toBe(token);
		expect(d.requested).toHaveLength(count + 1);
	});

	it("rejects an unknown name, failed preparation or interactive sign-in without selecting a workspace", async () => {
		const d = device([home, team, { ...namesake, name: "019ea602-925f-7d7d-b319-2f257e59ffff" }]);
		await expect(d.run("unknown")).rejects.toThrow("unavailable to this account");
		await expect(d.run("019ea602-925f-7d7d-b319-2f257e59ffff")).rejects.toThrow("unavailable to this account");
		expect(d.prepared).toEqual([]);
		d.options.readiness = "AccessLost";
		await expect(d.run(team.id)).rejects.toThrow("Workspace preparation is unavailable");
		expect(d.requested).toEqual([null]);
		d.options.readiness = "Ready";
		d.options.denySwitch = true;
		await expect(d.run(team.id)).rejects.toThrow("\n\n  aio login");
		expect(d.preference()).toBeUndefined();
		await expect(d.run()).resolves.toContain(`${home.id}  (current)`);
	});

	it("keeps a rotated credential usable for the previous organization if Aion cannot confirm the new token", async () => {
		const d = device();
		d.options.confirmedId = home.id;
		await expect(d.run(team.id)).rejects.toThrow("could not confirm the new token");
		expect(d.preference()).toBeUndefined();
		await expect(d.run()).resolves.toContain(`${home.id}  (current)`);
		expect(d.requested).toEqual([null, "org_" + team.id, "org_home"]);
	});

	it("rejects a provider token with the wrong organization and does not inherit a selection on a fresh login", async () => {
		const d = device();
		d.options.ignoreSelection = true;
		await expect(d.run(team.id)).rejects.toThrow("different organization");
		expect(d.preference()).toBeUndefined();
		d.options.ignoreSelection = false;
		await d.run(team.id);
		d.replaceLogin();
		await expect(d.run()).resolves.toContain(`${home.id}  (current)`);
		expect(d.requested.at(-1)).toBeNull();
	});

	it("serializes concurrent switches sharing a rotating credential", async () => {
		const d = device([home, team, namesake]);
		await Promise.all([d.run(team.id), d.run(namesake.id)]);
		expect(d.prepared.sort()).toEqual([team.id, namesake.id].sort());
		await expect(d.run()).resolves.toContain(`${d.preference()}  (current)`);
	});

	it("directs signed-out users to login before making any request", async () => {
		const d = device();
		await d.auth.credentialStore.deleteRefreshToken();
		await expect(d.run()).rejects.toThrow("\n\n  aio login");
		expect(d.requested).toEqual([]);
	});
});
