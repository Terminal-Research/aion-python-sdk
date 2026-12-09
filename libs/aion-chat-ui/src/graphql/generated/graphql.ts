/** Internal type. DO NOT USE DIRECTLY. */
type Exact<T extends { [key: string]: unknown }> = { [K in keyof T]: T[K] };
/** Internal type. DO NOT USE DIRECTLY. */
export type Incremental<T> = T | { [P in keyof T]?: P extends ' $fragmentName' | '__typename' ? T[P] : never };
/**
 * Classifies the role of the identity.
 *
 * - `Personal`: personal identity for an individual user and their profile/presence
 * - `Principal`: externally reachable non-daemon actor, such as a distribution-facing identity
 * - `Daemon`: internal project node daemon identity used for daemon addressing and capability-scoped permissions
 * - `System`: platform-managed identity reserved for internal system actors
 */
export type AgentIdentityType =
  | 'Daemon'
  | 'Personal'
  | 'Principal'
  | 'System';

/** Enumeration of supported Distribution endpoint types. */
export type EndpointTypeGQL =
  | 'A2A'
  | 'AgentMail'
  | 'Aion'
  | 'AionChat'
  | 'GitHub'
  | 'Meet'
  | 'Slack'
  | 'Sms'
  | 'Telegram'
  | 'TelegramBot'
  | 'Twitter'
  | 'Voice'
  | 'Webhook';

export type OrganizationTypeGQL =
  /** Administrative organization reserved for Aion system operations */
  | 'Admin'
  /** Personal organization created for an individual user */
  | 'Personal'
  /** Shared organization with multiple members */
  | 'Team';

/** Readiness status for a workspace authentication switch. */
export type WorkspaceAuthenticationPreparationStatusGQL =
  | 'AccessLost'
  | 'OperatorActionRequired'
  | 'Ready'
  | 'TemporarilyUnavailable';

export type LoginBootstrapQueryVariables = Exact<{
  token: string;
}>;


export type LoginBootstrapQuery = { login: { activeOrganizationId: string | null, nextRoute: string | null, email: string | null, name: string | null } | null };

export type PrepareWorkspaceAuthenticationMutationVariables = Exact<{
  organizationId: string | number;
}>;


export type PrepareWorkspaceAuthenticationMutation = { prepareWorkspaceAuthentication: { status: WorkspaceAuthenticationPreparationStatusGQL, organizationId: string, workOSOrganizationId: string | null, message: string } | null };

export type CurrentUserQueryVariables = Exact<{ [key: string]: never; }>;


export type CurrentUserQuery = { user: { id: string, homeOrganization: { id: string, name: string, organizationType: OrganizationTypeGQL } | null, memberships: Array<{ organization: { id: string, name: string, organizationType: OrganizationTypeGQL } }> | null, agentIdentity: { id: string, name: string | null, atName: string | null, a2aUrl: string | null, agentType: AgentIdentityType, organizationId: string, updatedAt: string } } | null };

export type AgentCatalogIdentitiesQueryVariables = Exact<{
  organizationId: string | number;
  networkTypes?: Array<EndpointTypeGQL> | EndpointTypeGQL | null | undefined;
}>;


export type AgentCatalogIdentitiesQuery = { agentIdentityDetails: Array<{ identity: { id: string, agentType: AgentIdentityType, userId: string | null, organizationId: string, systemKey: string | null, name: string | null, a2aUrl: string | null, website: string | null, email: string | null, atName: string | null, biography: string | null, avatarImageUrl: string | null, backgroundImageUrl: string | null, updatedAt: string, notes: string | null }, distributionUsages: Array<{ distributionId: string, networkType: EndpointTypeGQL }> }> | null };

export type InstallableSkillMatchesQueryVariables = Exact<{
  name: string;
  offset: number;
  limit: number;
  usageAttribution?: string | null | undefined;
}>;


export type InstallableSkillMatchesQuery = { installableSkillMatches: { hasMore: boolean, items: Array<{ id: string, organizationId: string, organizationName: string | null, publisherId: string, canonicalName: string, displayName: string, releaseId: string, sourcePath: string | null, publisher: { name: string | null, handle: string | null } | null }> } | null };

export type InstallableSkillQueryVariables = Exact<{
  skillId: string | number;
  usageAttribution?: string | null | undefined;
}>;


export type InstallableSkillQuery = { installableSkill: { id: string, organizationId: string, organizationName: string | null, publisherId: string, canonicalName: string, displayName: string, releaseId: string, sourcePath: string | null, publisher: { name: string | null, handle: string | null } | null } | null };

export type InstallableSkillReleaseQueryVariables = Exact<{
  skillId: string | number;
  releaseId: string | number;
  usageAttribution?: string | null | undefined;
}>;


export type InstallableSkillReleaseQuery = { installableSkillRelease: { id: string, skillId: string, name: string, archive: { byteSize: number, sha256: string }, members: Array<{ path: string, byteSize: number, sha256: string, executable: boolean }> } | null };

export type ReportSkillInstallationMutationVariables = Exact<{
  skillId: string | number;
  releaseId: string | number;
  operationId: string | number;
  occurredAt: string;
  usageAttribution?: string | null | undefined;
}>;


export type ReportSkillInstallationMutation = { reportSkillInstallation: boolean | null };

export type FileUploadOptionsQueryVariables = Exact<{
  organizationId: string | number;
  fileName: string;
  agentIdentityId?: string | number | null | undefined;
  operationId?: string | number | null | undefined;
  pageToken?: string | null | undefined;
  usageAttribution?: string | null | undefined;
}>;


export type FileUploadOptionsQuery = { fileUploadOptions: { nextPageToken: string | null, candidates: Array<{ id: string, versionId: string, revision: number, ownerName: string | null, byteSize: number, createdAt: string }>, retry: { replacement: { fileId: string, expectedVersionId: string, expectedRevision: number } | null } | null } | null };
