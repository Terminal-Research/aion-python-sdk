import type { RegistrySelection } from "./lib/agents/discovery.js";
import { loadChatSettings, selectLoginWorkspace, updateChatSettings } from "./lib/chatSettings.js";
import { loginInstruction } from "./lib/credentialStore.js";
import { getGraphQLHttpUrl, type AionEnvironmentId } from "./lib/environment.js";
import { runLoginBootstrap } from "./lib/graphql/authBootstrap.js";
import { fetchRegistryAccount, prepareWorkspaceAuthentication, type RegistryAccount, type RegistryWorkspace } from "./lib/graphql/registry.js";
import type { ChatSessionLogger } from "./lib/sessionLogger.js";
import { registryTokenScopes } from "./lib/sourceCredentials.js";
import { withStoredWorkOSLogin, type AuthOptions } from "./lib/workosAuth.js";
import { registryAccountScope, resolveWorkspace, workspaceLabel } from "./lib/workspaces.js";

interface WorkspaceOptions extends Pick<AuthOptions, "credentialStore" | "fetchImpl" | "controlPlaneOrigin"> {
	signal?: AbortSignal;
	logger?: ChatSessionLogger;
	onSwitching?: (message: string) => void;
	onSelected?: (selection: RegistrySelection) => void;
}

function workspaceDescription(workspace: RegistryWorkspace): string {
	const name = workspaceLabel(workspace.name);
	return name ? `${name} (${workspace.id})` : workspace.id;
}

/** List memberships or activate a workspace after both WorkOS and Aion confirm the new credential. */
export async function loginWorkspaces(
	environmentId: AionEnvironmentId, selector: string | undefined, options: WorkspaceOptions = {}
): Promise<RegistryAccount> {
	const { controlPlaneOrigin, signal } = options;
	const graphQLUrl = getGraphQLHttpUrl(environmentId, controlPlaneOrigin);
	const fetchImpl = options.fetchImpl ?? fetch;
	// GraphQL reads can be cancelled. Let an in-flight WorkOS rotation return its new refresh token.
	const graphQLFetch: typeof fetch = (input, init) => fetchImpl(input, { ...init, redirect: "error", signal });
	const result = await withStoredWorkOSLogin(environmentId, options, async (login) => {
		signal?.throwIfAborted();
		const request = { environmentId, graphQLUrl, accessToken: login.accessToken, fetchImpl: graphQLFetch, logger: options.logger };
		const account = await fetchRegistryAccount(request);
		signal?.throwIfAborted();
		if (selector === undefined) return account;

		const workspace = resolveWorkspace(account, { selector });
		let activeToken = login.accessToken;
		if (workspace.id !== account.activeWorkspaceId || !login.organizationId) {
			options.onSwitching?.(`Switching to ${workspaceDescription(workspace)}...`);
			const organizationId = await prepareWorkspaceAuthentication(request, workspace.id);
			signal?.throwIfAborted();
			await login.switchOrganization(organizationId, async (accessToken) => {
				const confirmed = await runLoginBootstrap({ ...request, accessToken });
				signal?.throwIfAborted();
				if (confirmed.activeOrganizationId !== workspace.id) {
					throw new Error("Aion could not confirm the new token for the requested workspace.");
				}
				activeToken = accessToken;
			});
		}
		const activeAccount = { ...account, activeWorkspaceId: workspace.id };
		options.onSelected?.({ account: activeAccount, workspace, credentialWorkspace: registryTokenScopes(activeToken).workspace,
			accountScope: registryAccountScope(environmentId, account.userId, controlPlaneOrigin) });
		return activeAccount;
	});
	if (!result) throw new Error(`${loginInstruction()} before choosing a workspace.`);
	return result;
}

/** Print the active login or switch it using the current launcher's credential store. */
export async function runWorkspaceCommand(
	selector?: string, settingsPath?: string, auth: Pick<AuthOptions, "credentialStore" | "fetchImpl"> = {}
): Promise<string> {
	const { settings } = loadChatSettings(settingsPath);
	const environmentId = settings.selectedEnvironment;
	const account = await loginWorkspaces(environmentId, selector, {
		...auth, controlPlaneOrigin: settings.environments[environmentId].controlPlaneOrigin,
		onSwitching: (message) => console.error(message),
		onSelected: ({ accountScope, workspace }) => {
			const warning = updateChatSettings((current) =>
				selectLoginWorkspace(current, environmentId, { accountScope, id: workspace.id }), settingsPath);
			if (warning) throw new Error(`${workspaceDescription(workspace)} is active, but the chat preference could not be saved. ${warning}`);
		}
	});
	if (selector !== undefined) return `${workspaceDescription(resolveWorkspace(account))} is your active workspace.`;
	if (!account.workspaces.length) return "No workspaces are available for this login.";
	const lines = account.workspaces.map(({ id, name }) =>
		`${workspaceLabel(name)}  ${id}${id === account.activeWorkspaceId ? "  (current)" : ""}`
	);
	if (!account.workspaces.some(({ id }) => id === account.activeWorkspaceId)) {
		lines.push("Aion could not confirm the current workspace.");
	}
	return lines.join("\n");
}
