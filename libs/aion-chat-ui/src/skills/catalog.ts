import { createHash } from "node:crypto";
import { unzipSync } from "fflate";
import { loadChatSettings } from "../lib/chatSettings.js";
import { getControlPlaneApiBaseUrl, getGraphQLHttpUrl } from "../lib/environment.js";
import { fetchRegistryAccount } from "../lib/graphql/registry.js";
import { getStoredAccessToken } from "../lib/workosAuth.js";
import { registryAccountScope, resolveWorkspace } from "../lib/workspaces.js";

export const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const canonical = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const maxArchive = 20 * 1024 * 1024;
const maxExpanded = 64 * 1024 * 1024;

export interface CatalogSkill {
	id: string; organizationId: string; publisherId: string; canonicalName: string; displayName: string;
	releaseId: string; organizationName?: string; publisher?: { name?: string; handle?: string };
	sourcePath?: string;
}
interface Pin { byteSize: number; sha256: string; executable: boolean }
interface Manifest { id: string; skillId: string; name: string; archive: Pin; members: Record<string, Pin> }
export interface ArchiveMember { path: string; bytes: Uint8Array; executable: boolean }

const digest = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");

export function validName(name: string): boolean {
	return typeof name === "string" && name.length <= 64 && canonical.test(name);
}

export class CatalogRequestError extends Error {
	constructor(readonly status: number) { super(`Skill catalog request failed (HTTP ${status}).`); }
}

/** Bind all reads and archive verification to the authenticated control plane. */
export class SkillCatalog {
	constructor(readonly origin: string, readonly workspace: string, readonly reporter: string, private readonly token: string) {}

	async request(path: string, init: RequestInit = {}): Promise<Response> {
		const res = await fetch(`${this.origin}/skills/${this.workspace}/${path}`, {
			...init, redirect: "error", signal: AbortSignal.timeout(60_000),
			headers: { ...init.headers, Authorization: `Bearer ${this.token}` }
		});
		if (!res.ok) throw new CatalogRequestError(res.status);
		return res;
	}
	async find(selector: string): Promise<CatalogSkill[]> {
		if (uuid.test(selector)) {
			const id = selector.toLowerCase();
			const item: CatalogSkill = await (await this.request(id)).json();
			if (item.id !== id) throw new Error("Unexpected catalog skill ID.");
			return [item];
		}
		const found = new Map<string, CatalogSkill>();
		for (let offset = 0; ; ) {
			const query = new URLSearchParams({ name: selector, limit: "100", offset: String(offset) });
			const page: { items: CatalogSkill[]; hasMore: boolean } =
				await (await this.request(`resolve?${query}`)).json();
			for (const skill of page.items) {
				if ([skill.canonicalName, skill.displayName].some(n => n.toLowerCase() === selector.toLowerCase())) {
					found.set(skill.id, skill);
				}
			}
			if (!page.hasMore || !page.items.length) break;
			offset += page.items.length;
		}
		return [...found.values()].sort((a, b) =>
			Number(b.organizationId === this.workspace) - Number(a.organizationId === this.workspace));
	}
	async download(skill: CatalogSkill, releaseId: string): Promise<{ members: ArchiveMember[]; sha256: string }> {
		if (!uuid.test(skill.id) || !uuid.test(releaseId) || !validName(skill.canonicalName)) {
			throw new Error("Invalid catalog identifiers.");
		}
		const path = `${skill.id}/releases/${releaseId}`;
		const manifest: Manifest = await (await this.request(path)).json();
		if (manifest.skillId !== skill.id || manifest.id !== releaseId ||
			manifest.name !== skill.canonicalName || !Number.isSafeInteger(manifest.archive.byteSize) ||
			manifest.archive.byteSize < 1 || manifest.archive.byteSize > maxArchive) {
			throw new Error("The catalog returned an invalid release manifest.");
		}
		const res = await this.request(path + "/archive");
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
		return { members: unpack(bytes, manifest.members), sha256: manifest.archive.sha256 };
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

export async function connectCatalog(selector?: string): Promise<SkillCatalog> {
	const { settings } = loadChatSettings();
	const env = settings.selectedEnvironment;
	const config = settings.environments[env];
	const origin = getControlPlaneApiBaseUrl(env, config.controlPlaneOrigin);
	const token = process.env.AION_USER_API_KEY ||
		await getStoredAccessToken(env, { controlPlaneOrigin: config.controlPlaneOrigin });
	if (!token) throw new Error("Sign in with aio login or the login command inside aion chat.");
	const apiKey = process.env.AION_USER_API_KEY;
	const keyScope = apiKey && digest(Buffer.from(apiKey));
	if (keyScope && selector && uuid.test(selector)) return new SkillCatalog(origin, selector, keyScope, token);
	const account = await fetchRegistryAccount({ environmentId: env, accessToken: token,
		graphQLUrl: getGraphQLHttpUrl(env, config.controlPlaneOrigin) });
	const scope = registryAccountScope(env, account.userId, config.controlPlaneOrigin);
	const workspace = resolveWorkspace(account, { selector, savedWorkspaceId: config.registryAccounts?.[scope]?.workspaceId });
	return new SkillCatalog(origin, workspace.id, keyScope || scope, token);
}
