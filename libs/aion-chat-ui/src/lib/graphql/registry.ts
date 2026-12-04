import { withAccountToken, type AccountCredential } from "../accountRequests.js";
import type {
	AgentCatalogIdentitiesQuery,
	AgentCatalogIdentitiesQueryVariables,
	CurrentUserQuery,
	CurrentUserQueryVariables,
	PrepareWorkspaceAuthenticationMutation,
	PrepareWorkspaceAuthenticationMutationVariables
} from "../../graphql/generated/graphql.js";
import {
	type AionEnvironmentId,
	getGraphQLHttpUrl
} from "../environment.js";
import type { ChatSessionLogger } from "../sessionLogger.js";
import { runLoginBootstrap } from "./authBootstrap.js";
import { executeGraphQL } from "./client.js";

export interface RegistryAgentIdentity {
	id: string;
	name?: string;
	atName?: string;
	a2aUrl: string;
	updatedAt: string;
}

export type RegistryWorkspace = NonNullable<
	NonNullable<CurrentUserQuery["user"]>["homeOrganization"]
>;

export interface RegistryAccount {
	userId: string;
	activeWorkspaceId?: string;
	homeWorkspaceId?: string;
	workspaces: RegistryWorkspace[];
}

export interface RegistryRequestOptions {
	environmentId: AionEnvironmentId;
	accessToken: AccountCredential;
	fetchImpl?: typeof fetch;
	graphQLUrl?: string;
	logger?: ChatSessionLogger;
}

export const PREPARE_WORKSPACE_AUTHENTICATION_MUTATION = `
mutation PrepareWorkspaceAuthentication($organizationId: ID!) {
	prepareWorkspaceAuthentication(organizationId: $organizationId) {
		status
		organizationId
		workOSOrganizationId
		message
	}
}
`;

/** Prepare the selected Aion membership and return the provider's organization ID. */
export async function prepareWorkspaceAuthentication(options: RegistryRequestOptions, organizationId: string): Promise<string> {
	const { data } = await withAccountToken(options.accessToken, accessToken => executeGraphQL<PrepareWorkspaceAuthenticationMutation, PrepareWorkspaceAuthenticationMutationVariables>({
		...options, accessToken, url: options.graphQLUrl, operationName: "PrepareWorkspaceAuthentication",
		query: PREPARE_WORKSPACE_AUTHENTICATION_MUTATION, variables: { organizationId }
	}));
	const preparation = data?.prepareWorkspaceAuthentication;
	if (!preparation || preparation.organizationId !== organizationId) {
		throw new Error("Aion could not confirm the requested workspace.");
	}
	if (preparation.status !== "Ready" || !preparation.workOSOrganizationId?.trim()) {
		throw new Error(preparation.message || "The requested workspace is not ready for sign-in.");
	}
	return preparation.workOSOrganizationId;
}

export const CURRENT_USER_QUERY = `
query CurrentUser {
	user {
		id
		homeOrganization {
			id
			name
			organizationType
		}
		memberships {
			organization {
				id
				name
				organizationType
			}
		}
		agentIdentity {
			id
			name
			atName
			a2aUrl
			agentType
			organizationId
			updatedAt
		}
	}
}
`;

export const AGENT_CATALOG_IDENTITIES_QUERY = `
query AgentCatalogIdentities(
	$organizationId: ID!
	$networkTypes: [EndpointTypeGQL!]
) {
	agentIdentityDetails(
		organizationId: $organizationId
		types: [Principal, Personal]
		networkTypes: $networkTypes
		includePersonalSelf: true
	) {
		identity {
			id
			agentType
			userId
			organizationId
			systemKey
			name
			a2aUrl
			website
			email
			atName
			biography
			avatarImageUrl
			backgroundImageUrl
			updatedAt
			notes
		}
		distributionUsages {
			distributionId
			networkType
		}
	}
}
`;

function normalizeIdentity(
	identity:
		| NonNullable<CurrentUserQuery["user"]>["agentIdentity"]
		| NonNullable<
				NonNullable<AgentCatalogIdentitiesQuery["agentIdentityDetails"]>[number]
		  >["identity"]
): RegistryAgentIdentity | undefined {
	const a2aUrl = identity.a2aUrl?.trim();
	if (!a2aUrl) {
		return undefined;
	}

	return {
		id: identity.id,
		...(identity.name?.trim() ? { name: identity.name.trim() } : {}),
		...(identity.atName?.trim() ? { atName: identity.atName.trim() } : {}),
		a2aUrl,
		updatedAt: identity.updatedAt
	};
}

function summarizeRegistryIdentity(
	identity: RegistryAgentIdentity
): Record<string, unknown> {
	return {
		id: identity.id,
		name: identity.name,
		atName: identity.atName,
		a2aUrl: identity.a2aUrl,
		updatedAt: identity.updatedAt
	};
}

function summarizeCurrentUser(
	user: NonNullable<CurrentUserQuery["user"]>
): Record<string, unknown> {
	return {
		userId: user.id,
		homeOrganizationId: user.homeOrganization?.id,
		organizationId: user.agentIdentity.organizationId,
		agentIdentityId: user.agentIdentity.id,
		agentIdentityName: user.agentIdentity.name,
		agentIdentityAtName: user.agentIdentity.atName,
		agentIdentityType: user.agentIdentity.agentType,
		agentIdentityHasA2aUrl: Boolean(user.agentIdentity.a2aUrl)
	};
}

function summarizeIdentityForSkipLog(
	identity:
		| NonNullable<CurrentUserQuery["user"]>["agentIdentity"]
		| NonNullable<
				NonNullable<AgentCatalogIdentitiesQuery["agentIdentityDetails"]>[number]
		  >["identity"]
): Record<string, unknown> {
	return {
		id: identity.id,
		name: identity.name,
		atName: identity.atName,
		agentType: identity.agentType,
		organizationId: identity.organizationId
	};
}

function summarizeDistributionUsagesForLog(
	distributionUsages:
		| NonNullable<
				NonNullable<AgentCatalogIdentitiesQuery["agentIdentityDetails"]>[number]
		  >["distributionUsages"]
		| undefined
): Array<Record<string, unknown>> {
	return (distributionUsages ?? []).map((usage) => ({
		distributionId: usage.distributionId,
		networkType: usage.networkType
	}));
}

function logSkippedIdentity(
	logger: ChatSessionLogger | undefined,
	identity:
		| NonNullable<CurrentUserQuery["user"]>["agentIdentity"]
		| NonNullable<
				NonNullable<AgentCatalogIdentitiesQuery["agentIdentityDetails"]>[number]
		  >["identity"],
	reason: string,
	extra: Record<string, unknown> = {}
): void {
	logger?.debug("registry.agent_identity.skipped", {
		reason,
		identity: summarizeIdentityForSkipLog(identity),
		...extra
	});
}

export async function fetchRegistryAccount(
	options: RegistryRequestOptions
): Promise<RegistryAccount> {
	const bootstrap = await runLoginBootstrap(options);
	options.logger?.debug("registry.login_bootstrap.loaded", {
		nextRoutePath: bootstrap.nextRoutePath,
		hasLoginEmail: Boolean(bootstrap.loginEmail),
		hasLoginName: Boolean(bootstrap.loginName)
	});
	const account = await fetchCurrentRegistryAccount(options);
	return { ...account, activeWorkspaceId: bootstrap.activeOrganizationId ?? undefined };
}

/** Load current memberships after login has finished provisioning the user. */
export async function fetchCurrentRegistryAccount(
	options: RegistryRequestOptions
): Promise<RegistryAccount> {
	const currentUser = await withAccountToken(options.accessToken, accessToken => executeGraphQL<
		CurrentUserQuery,
		CurrentUserQueryVariables
	>({
		environmentId: options.environmentId,
		url: options.graphQLUrl ?? getGraphQLHttpUrl(options.environmentId),
		operationName: "CurrentUser",
		query: CURRENT_USER_QUERY,
		variables: {} as CurrentUserQueryVariables,
		accessToken,
		fetchImpl: options.fetchImpl,
		logger: options.logger
	}));

	const user = currentUser.data?.user;
	if (!user) {
		throw new Error("Aion registry did not return the current user.");
	}

	options.logger?.debug("registry.current_user.loaded", summarizeCurrentUser(user));

	const workspaces = new Map<string, RegistryWorkspace>();
	const organizations = [
		user.homeOrganization,
		...(user.memberships ?? []).map((item) => item.organization)
	];
	for (const organization of organizations) {
		if (organization) workspaces.set(organization.id, organization);
	}
	return {
		userId: user.id,
		...(user.homeOrganization ? { homeWorkspaceId: user.homeOrganization.id } : {}),
		workspaces: [...workspaces.values()].sort((left, right) =>
			(left.name ?? left.id).localeCompare(right.name ?? right.id) || left.id.localeCompare(right.id)
		)
	};
}

/** The caller resolves this organization against freshly loaded memberships. */
export async function fetchRegistryAgentIdentities(
	options: RegistryRequestOptions & { organizationId: string }
): Promise<RegistryAgentIdentity[]> {
	const graphQLUrl = options.graphQLUrl ?? getGraphQLHttpUrl(options.environmentId);
	const { organizationId } = options;
	const catalog = await withAccountToken(options.accessToken, accessToken => executeGraphQL<
		AgentCatalogIdentitiesQuery,
		AgentCatalogIdentitiesQueryVariables
	>({
		environmentId: options.environmentId,
		url: graphQLUrl,
		operationName: "AgentCatalogIdentities",
		query: AGENT_CATALOG_IDENTITIES_QUERY,
		variables: {
			organizationId,
			networkTypes: ["A2A", "AionChat"]
		},
		accessToken,
		fetchImpl: options.fetchImpl,
		logger: options.logger
	}));

	const identities = new Map<string, RegistryAgentIdentity>();

	for (const detail of catalog.data?.agentIdentityDetails ?? []) {
		const identity = normalizeIdentity(detail.identity);
		if (identity) {
			identities.set(identity.id, identity);
		} else {
			logSkippedIdentity(options.logger, detail.identity, "missing_a2a_url", {
				source: "agent_catalog",
				distributionUsages: summarizeDistributionUsagesForLog(
					detail.distributionUsages
				)
			});
		}
	}

	const resolvedIdentities = [...identities.values()].sort((left, right) =>
		(left.atName ?? left.name ?? left.id).localeCompare(
			right.atName ?? right.name ?? right.id
		)
	);
	options.logger?.debug("registry.agent_identities.loaded", {
		organizationId,
		catalogIdentityCount: catalog.data?.agentIdentityDetails?.length ?? 0,
		resolvedIdentityCount: resolvedIdentities.length,
		identities: resolvedIdentities.map(summarizeRegistryIdentity)
	});

	return resolvedIdentities;
}
