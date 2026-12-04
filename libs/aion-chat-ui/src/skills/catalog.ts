import { createHash } from "node:crypto";
import { unzipSync } from "fflate";
import { AccountRequests, withAccountToken, type AccountCredential } from "../lib/accountRequests.js";
import { loadChatSettings } from "../lib/chatSettings.js";
import { getControlPlaneApiBaseUrl, getGraphQLHttpUrl } from "../lib/environment.js";
import { GraphQLRequestError } from "../lib/graphql/client.js";
import { installableSkill, installableSkillMatches, installableSkillRelease,
	reportSkillInstallation, requestCatalog } from "../lib/graphql/catalog.js";
import type { InstallableSkillQuery, InstallableSkillQueryVariables, InstallableSkillMatchesQuery,
	InstallableSkillMatchesQueryVariables, InstallableSkillReleaseQuery, InstallableSkillReleaseQueryVariables,
	ReportSkillInstallationMutation, ReportSkillInstallationMutationVariables } from "../graphql/generated/graphql.js";
import { fetchRegistryAccount } from "../lib/graphql/registry.js";
import { getStoredAccessToken } from "../lib/workosAuth.js";
import { loginInstruction } from "../lib/credentialStore.js";
import { registryAccountScope, resolveWorkspace } from "../lib/workspaces.js";

export const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const canonical = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const maxArchive = 20 * 1024 * 1024;
const maxExpanded = 64 * 1024 * 1024;

export type CatalogSkill = NonNullable<InstallableSkillQuery["installableSkill"]>;
interface Pin { byteSize: number; sha256: string; executable: boolean }
export interface ArchiveMember { path: string; bytes: Uint8Array; executable: boolean }

const digest = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");

export function validName(name: string): boolean {
	return typeof name === "string" && name.length <= 64 && canonical.test(name);
}

export class CatalogRequestError extends Error {
	readonly label: string;
	constructor(readonly reason: number | string) {
		const label = typeof reason === "number" ? `HTTP ${reason}` : reason;
		super(reason === 401 ? "Aion rejected the user API key (HTTP 401). Check AION_USER_API_KEY." : `Skill catalog request failed (${label}).`);
		this.label = label;
	}
	get unavailable(): boolean {
		return [403, 404, 410, "FORBIDDEN", "NOT_FOUND"].includes(this.reason);
	}
	get releaseSpecific(): boolean {
		return this.unavailable || [400, 409, "BAD_USER_INPUT", "CONFLICT", "PRECONDITION_FAILED"].includes(this.reason);
	}
}

/** Bind all reads and archive verification to the authenticated control plane. */
export class SkillCatalog {
	constructor(
		readonly origin: string,
		private readonly credential: AccountCredential,
		readonly reporter: string,
		readonly reportWorkspace?: string
	) {}

	private async query<TData, TVariables>(document: string, variables: TVariables): Promise<TData> {
		try {
			return await requestCatalog<TData, TVariables>(this.origin, this.credential, document, variables, 60_000);
		} catch (error) {
			if (error instanceof GraphQLRequestError) {
				const reason = error.status ?? error.errors?.[0]?.extensions?.code;
				if (typeof reason === "string" || typeof reason === "number") throw new CatalogRequestError(reason);
			}
			throw error;
		}
	}
	async reportInstallation({ skillId, releaseId, operationId, occurredAt }: ReportSkillInstallationMutationVariables): Promise<void> {
		const data = await this.query<ReportSkillInstallationMutation, ReportSkillInstallationMutationVariables>(
			reportSkillInstallation, { skillId, releaseId, operationId, occurredAt });
		if (data.reportSkillInstallation !== true) throw new Error("Installation was not acknowledged.");
	}
	async find(selector: string): Promise<CatalogSkill[]> {
		if (uuid.test(selector)) {
			const id = selector.toLowerCase();
			const { installableSkill: item } = await this.query<InstallableSkillQuery, InstallableSkillQueryVariables>(
				installableSkill, { skillId: id });
			if (!item || item.id !== id) throw new Error("Unexpected catalog skill ID.");
			return [item];
		}
		const found = new Map<string, CatalogSkill>();
		for (let offset = 0; ; ) {
			const { installableSkillMatches: page } = await this.query<InstallableSkillMatchesQuery, InstallableSkillMatchesQueryVariables>(
				installableSkillMatches, { name: selector, limit: 100, offset });
			if (!page) throw new Error("The catalog returned no skill matches page.");
			for (const skill of page.items) {
				if ([skill.canonicalName, skill.displayName].some(n => n.toLowerCase() === selector.toLowerCase())) {
					found.set(skill.id, skill);
				}
			}
			if (!page.hasMore || !page.items.length) break;
			offset += page.items.length;
		}
		return [...found.values()];
	}
	async download(skill: CatalogSkill, releaseId: string): Promise<{ members: ArchiveMember[]; sha256: string }> {
		if (!uuid.test(skill.id) || !uuid.test(releaseId) || !validName(skill.canonicalName)) {
			throw new Error("Invalid catalog identifiers.");
		}
		const { installableSkillRelease: manifest } = await this.query<InstallableSkillReleaseQuery, InstallableSkillReleaseQueryVariables>(
			installableSkillRelease, { skillId: skill.id, releaseId });
		if (!manifest || manifest.skillId !== skill.id || manifest.id !== releaseId ||
			manifest.name !== skill.canonicalName || !Number.isSafeInteger(manifest.archive.byteSize) ||
			manifest.archive.byteSize < 1 || manifest.archive.byteSize > maxArchive) {
			throw new Error("The catalog returned an invalid release manifest.");
		}
		const pins: Record<string, Pin> = Object.create(null);
		for (const member of manifest.members) {
			if (Object.hasOwn(pins, member.path)) throw new Error("Duplicate path in the release manifest.");
			pins[member.path] = member;
		}
		const res = await withAccountToken(this.credential, token => fetch(`${this.origin}/skills/${skill.id}/releases/${releaseId}/archive`, {
			headers: { Authorization: `Bearer ${token}` }, redirect: "error", signal: AbortSignal.timeout(60_000)
		}));
		if (!res.ok) throw new CatalogRequestError(res.status);
		const chunks: Uint8Array[] = [];
		let size = 0;
		if (!res.body) throw new Error("The release archive is empty.");
		for await (const chunk of res.body as unknown as AsyncIterable<Uint8Array>) {
			size += chunk.length;
			if (size > manifest.archive.byteSize) throw new Error("Archive exceeds its declared size.");
			chunks.push(chunk);
		}
		const bytes = Buffer.concat(chunks);
		if (size !== manifest.archive.byteSize || digest(bytes) !== manifest.archive.sha256) {
			throw new Error("Archive integrity check failed.");
		}
		return { members: unpack(bytes, pins), sha256: manifest.archive.sha256 };
	}
}

function unpack(bytes: Uint8Array, pins: Record<string, Pin>): ArchiveMember[] {
	const paths = new Set<string>();
	let expanded = 0;
	const members = unzipSync(bytes, { filter(entry) {
		const parts = entry.name.split("/");
		if (parts.some(p => !p || p === "." || p === ".." || /[\\:\u0000-\u001f]/.test(p)) ||
			!Object.hasOwn(pins, entry.name) || paths.has(entry.name) ||
			paths.size >= 1024 || entry.originalSize !== pins[entry.name].byteSize) {
			throw new Error("Invalid archive member.");
		}
		paths.add(entry.name);
		expanded += entry.originalSize;
		if (expanded > maxExpanded) throw new Error("Expanded package is too large.");
		return true;
	} });
	if (!paths.has("SKILL.md") || paths.size !== Object.keys(pins).length) {
		throw new Error("Incomplete skill archive.");
	}
	return [...paths].map(path => {
		const content = members[path];
		const pin = pins[path];
		if (!content || content.length !== pin.byteSize || digest(content) !== pin.sha256) {
			throw new Error(`Member integrity check failed: ${path}`);
		}
		return { path, bytes: content, executable: pin.executable };
	});
}

export async function connectCatalog(): Promise<SkillCatalog> {
	const { settings } = loadChatSettings();
	const env = settings.selectedEnvironment;
	const config = settings.environments[env];
	const origin = getControlPlaneApiBaseUrl(env, config.controlPlaneOrigin);
	const apiKey = process.env.AION_USER_API_KEY;
	if (apiKey) {
		return new SkillCatalog(origin, apiKey, digest(Buffer.from(apiKey)));
	}
	const token = await getStoredAccessToken(env, { controlPlaneOrigin: config.controlPlaneOrigin });
	if (!token) throw new Error(`${loginInstruction()} before installing or updating skills.`);
	const requests = new AccountRequests(token, rejectedAccessToken => getStoredAccessToken(env,
		{ controlPlaneOrigin: config.controlPlaneOrigin, forceRefresh: true, rejectedAccessToken }));
	const account = await fetchRegistryAccount({ environmentId: env, accessToken: requests,
		graphQLUrl: getGraphQLHttpUrl(env, config.controlPlaneOrigin),
		fetchImpl: (url, init) => fetch(url, { ...init, redirect: "error" }) });
	const scope = registryAccountScope(env, account.userId, config.controlPlaneOrigin);
	return new SkillCatalog(origin, requests, scope, resolveWorkspace(account).id);
}
