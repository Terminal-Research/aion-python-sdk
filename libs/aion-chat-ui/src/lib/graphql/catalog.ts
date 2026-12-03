import { withAccountToken, type AccountCredential } from "../accountRequests.js";
import { getGraphQLHttpUrlForBaseUrl } from "../environment.js";
import { executeGraphQL } from "./client.js";

export const installableSkillMatches = /* GraphQL */ `
	query InstallableSkillMatches($name: String!, $offset: Int!, $limit: Int!, $usageAttribution: String) {
		installableSkillMatches(name: $name, offset: $offset, limit: $limit, usageAttribution: $usageAttribution) {
			items { id organizationId organizationName publisherId publisher { name handle }
				canonicalName displayName releaseId sourcePath }
			hasMore
		}
	}
`;

export const installableSkill = /* GraphQL */ `
	query InstallableSkill($skillId: ID!, $usageAttribution: String) {
		installableSkill(skillId: $skillId, usageAttribution: $usageAttribution) {
			id organizationId organizationName publisherId publisher { name handle }
			canonicalName displayName releaseId sourcePath
		}
	}
`;

export const installableSkillRelease = /* GraphQL */ `
	query InstallableSkillRelease($skillId: ID!, $releaseId: ID!, $usageAttribution: String) {
		installableSkillRelease(skillId: $skillId, releaseId: $releaseId, usageAttribution: $usageAttribution) {
			id skillId name
			archive { byteSize sha256 }
			members { path byteSize sha256 executable }
		}
	}
`;

export const reportSkillInstallation = /* GraphQL */ `
	mutation ReportSkillInstallation(
		$skillId: ID!, $releaseId: ID!, $operationId: ID!, $occurredAt: OffsetDateTime!, $usageAttribution: String
	) {
		reportSkillInstallation(skillId: $skillId, releaseId: $releaseId,
			operationId: $operationId, occurredAt: $occurredAt, usageAttribution: $usageAttribution)
	}
`;

export const fileUploadOptions = /* GraphQL */ `
	query FileUploadOptions(
		$organizationId: ID!, $fileName: String!, $agentIdentityId: ID,
		$operationId: ID, $pageToken: String, $usageAttribution: String
	) {
		fileUploadOptions(organizationId: $organizationId, fileName: $fileName, agentIdentityId: $agentIdentityId,
			operationId: $operationId, pageToken: $pageToken, usageAttribution: $usageAttribution) {
			candidates { id versionId revision ownerName byteSize createdAt }
			nextPageToken
			retry { replacement { fileId expectedVersionId expectedRevision } }
		}
	}
`;

/** Send catalog metadata only to the control plane that issued the credential. */
export async function requestCatalog<TData, TVariables>(
	origin: string, credential: AccountCredential, query: string, variables: TVariables, timeoutMs: number
): Promise<TData> {
	const result = await withAccountToken(credential, accessToken => executeGraphQL<TData, TVariables>({
		url: getGraphQLHttpUrlForBaseUrl(origin), accessToken, query, variables,
		fetchImpl: (url, init) => fetch(url, { ...init, redirect: "error", signal: AbortSignal.timeout(timeoutMs) })
	}));
	if (!result.data) throw new Error("The catalog returned no data.");
	return result.data;
}
