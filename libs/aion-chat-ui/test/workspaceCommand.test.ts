import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { getOperationAST, parse } from "graphql";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadChatSettings, resolveChatSettingsPath } from "../src/lib/chatSettings.js";
import { getStoredAccessToken } from "../src/lib/workosAuth.js";
import { runWorkspaceCommand } from "../src/workspace.js";

const home = { id: "019ea602-925f-7d7d-b319-2f257e59b000", name: "Personal Workspace" };
const team = { id: "019ea602-925f-7d7d-b319-2f257e59b001", name: "Research" };
const namesake = { id: "019ea602-925f-7d7d-b319-2f257e59b002", name: "Personal Workspace" };
let directory: string;

beforeEach(async () => {
	directory = await mkdtemp(path.join(os.tmpdir(), "aio-workspace-test-"));
	vi.stubEnv("XDG_CONFIG_HOME", directory);
	vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(async () => {
	vi.unstubAllEnvs();
	vi.restoreAllMocks();
	await rm(directory, { recursive: true, force: true });
});

/** An unscoped refresh defaults to home. Each success invalidates the previous token. */
function device(organizations = [home, team]) {
	let validRefresh = "initial-" + directory;
	let stored: string | undefined = validRefresh;
	const requested: (string | null)[] = [];
	const prepared: string[] = [];
	const activeIds = new Map<string, string>();
	const options = {
		readiness: "Ready", confirmedId: undefined as string | undefined, denySwitch: false, ignoreSelection: false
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
			const org = options.ignoreSelection ? "org_home" : selected ?? "org_home";
			const token = "header." + Buffer.from(JSON.stringify({ org_id: org, n: requested.length })).toString("base64url") + ".sig";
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
		await expect(d.run(team.id)).rejects.toThrow("Run aio login");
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
		await expect(d.run()).rejects.toThrow("Run aio login");
		expect(d.requested).toEqual([]);
	});
});
