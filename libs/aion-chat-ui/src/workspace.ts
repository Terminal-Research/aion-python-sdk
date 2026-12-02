import { loadChatSettings, selectLoginWorkspace, updateChatSettings } from "./lib/chatSettings.js";
import { getGraphQLHttpUrl } from "./lib/environment.js";
import { runLoginBootstrap } from "./lib/graphql/authBootstrap.js";
import { fetchCurrentRegistryAccount, prepareWorkspaceAuthentication } from "./lib/graphql/registry.js";
import { withStoredWorkOSLogin, type AuthOptions } from "./lib/workosAuth.js";
import { registryAccountScope, resolveWorkspace, workspaceLabel } from "./lib/workspaces.js";

/** List memberships or switch the device login and the registry default together. */
export async function runWorkspaceCommand(
	selector?: string, settingsPath?: string, auth: Pick<AuthOptions, "credentialStore" | "fetchImpl"> = {}
): Promise<string> {
	const { settings } = loadChatSettings(settingsPath);
	const environmentId = settings.selectedEnvironment;
	const controlPlaneOrigin = settings.environments[environmentId].controlPlaneOrigin;
	const graphQLUrl = getGraphQLHttpUrl(environmentId, controlPlaneOrigin);
	const output = await withStoredWorkOSLogin(environmentId, { ...auth, controlPlaneOrigin }, async (login) => {
		const request = { environmentId, graphQLUrl, accessToken: login.accessToken, fetchImpl: auth.fetchImpl };
		const { activeOrganizationId } = await runLoginBootstrap(request);
		const account = await fetchCurrentRegistryAccount(request);
		if (selector === undefined) {
			if (!account.workspaces.length) return "No workspaces are available for this login.";
			const lines = account.workspaces.map(({ id, name }) =>
				`${workspaceLabel(name)}  ${id}${id === activeOrganizationId ? "  (current)" : ""}`
			);
			if (!account.workspaces.some(({ id }) => id === activeOrganizationId)) {
				lines.push("Aion could not confirm the current workspace.");
			}
			return lines.join("\n");
		}
		const workspace = resolveWorkspace(account, { selector });
		const name = workspaceLabel(workspace.name);
		const label = name ? `${name} (${workspace.id})` : workspace.id;
		if (workspace.id !== activeOrganizationId || !login.organizationId) {
			console.error(`Switching to ${label}...`);
			const organizationId = await prepareWorkspaceAuthentication(request, workspace.id);
			await login.switchOrganization(organizationId, async (accessToken) => {
				const confirmed = await runLoginBootstrap({ ...request, accessToken });
				if (confirmed.activeOrganizationId !== workspace.id) {
					throw new Error("Aion could not confirm the new token for the requested workspace.");
				}
			});
		}
		const accountScope = registryAccountScope(environmentId, account.userId, controlPlaneOrigin);
		const warning = updateChatSettings((current) =>
			selectLoginWorkspace(current, environmentId, { accountScope, id: workspace.id }), settingsPath);
		if (warning) throw new Error(`${label} is active, but the chat preference could not be saved. ${warning}`);
		return `${label} is your active workspace.`;
	});
	if (output === undefined) throw new Error("Run aio login to sign in before choosing a workspace.");
	return output;
}
