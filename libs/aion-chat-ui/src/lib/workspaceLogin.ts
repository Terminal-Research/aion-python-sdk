import { AccountRequests, AccountSessionError } from "./accountRequests.js";
import { getStoredAccessToken } from "./workosAuth.js";
import { getGraphQLHttpUrl } from "./environment.js";
import { resolvePostAuthPath, runLoginBootstrap } from "./graphql/authBootstrap.js";
import { fetchCurrentRegistryAccount, type RegistryRequestOptions } from "./graphql/registry.js";
import { registryAccountScope, workspaceLabel } from "./workspaces.js";

/** Resolve the workspace selected by an explicit sign-in against the user's current memberships. */
export async function resolveWorkspaceLogin(
	options: Omit<RegistryRequestOptions, "graphQLUrl" | "accessToken"> & { accessToken: string; controlPlaneOrigin?: string }
) {
	const { environmentId, controlPlaneOrigin } = options;
	const requests = new AccountRequests(options.accessToken, rejectedAccessToken => getStoredAccessToken(environmentId,
		{ controlPlaneOrigin, fetchImpl: options.fetchImpl, forceRefresh: true, rejectedAccessToken }));
	const request = { ...options, accessToken: requests, graphQLUrl: getGraphQLHttpUrl(environmentId, controlPlaneOrigin),
		fetchImpl: (input: RequestInfo | URL, init?: RequestInit) => (options.fetchImpl ?? fetch)(input, { ...init, redirect: "error" }) };
	const bootstrap = await runLoginBootstrap(request);
	const postAuthPath = resolvePostAuthPath(bootstrap);
	if (bootstrap.activeOrganizationId) {
		try {
			const account = await fetchCurrentRegistryAccount(request);
			const workspace = account.workspaces.find(({ id }) => id === bootstrap.activeOrganizationId);
			if (workspace) {
				const name = workspaceLabel(workspace.name);
				const accountScope = registryAccountScope(environmentId, account.userId, controlPlaneOrigin);
				return {
					postAuthPath,
					workspace: { id: workspace.id, accountScope },
					message: `Logged into ${name || workspace.id}.`
				};
			}
		} catch (error) {
			if (error instanceof AccountSessionError) throw error;
			options.logger?.warn("auth.workspace_lookup.failed", {
				failureClass: error instanceof Error ? error.name : "Unknown"
			});
		}
	}
	return { postAuthPath, workspace: null, message: "Logged in to Aion. Could not confirm the active workspace." };
}
