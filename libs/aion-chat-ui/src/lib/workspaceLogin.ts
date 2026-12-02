import { getGraphQLHttpUrl } from "./environment.js";
import { resolvePostAuthPath, runLoginBootstrap } from "./graphql/authBootstrap.js";
import { fetchCurrentRegistryAccount, type RegistryRequestOptions } from "./graphql/registry.js";
import { registryAccountScope, workspaceLabel } from "./workspaces.js";

/** Resolve the workspace selected by an explicit sign-in against the user's current memberships. */
export async function resolveWorkspaceLogin(
	options: Omit<RegistryRequestOptions, "graphQLUrl"> & { controlPlaneOrigin?: string }
) {
	const { environmentId, controlPlaneOrigin } = options;
	const request = { ...options, graphQLUrl: getGraphQLHttpUrl(environmentId, controlPlaneOrigin) };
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
			options.logger?.warn("auth.workspace_lookup.failed", {
				failureClass: error instanceof Error ? error.name : "Unknown"
			});
		}
	}
	return { postAuthPath, workspace: null, message: "Logged in to Aion. Could not confirm the active workspace." };
}
