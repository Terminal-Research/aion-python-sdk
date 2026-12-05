import { AccountSessionError } from "../lib/accountRequests.js";
import { randomUUID } from "node:crypto";
import { promises as fs, realpathSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import lockfile from "proper-lockfile";
import { CatalogRequestError, type ArchiveMember, type CatalogSkill, type SkillCatalog, uuid, validName } from "./catalog.js";

export const hosts = ["codex", "claude-code", "deepagents", "antigravity"] as const;
export type Host = typeof hosts[number];
export interface Location {
	hosts: Host[]; origin: string; skillId: string; name: string;
	releaseId: string; archiveSha256: string; entryId: string; pin?: string; copy: boolean; directory: string;
}
interface InstallReport {
	origin: string; workspace?: string; reporter: string; skillId: string; releaseId: string;
	operationId: string; occurredAt: string;
}
export interface Registry { version: 2; transaction?: string; locations: Location[]; pending?: InstallReport[] }
type LegacyRegistry = Omit<Registry, "version" | "locations"> & {
	version: 1; locations: (Omit<Location, "hosts" | "entryId"> & { host: Host; entryId?: string })[];
};
interface Swap { host: Host; name: string; directory: string }
interface Journal { id: string; swaps: (Swap & { entryId: string })[] }
export interface InstallOptions { force: boolean; copy: boolean; pin?: string; advancePin?: boolean }

function missing(error: unknown): boolean {
	return (error as NodeJS.ErrnoException).code === "ENOENT";
}
async function stat(file: string) {
	try { return await fs.lstat(file); } catch (error) { if (!missing(error)) throw error; }
}
async function entryId(file: string): Promise<string | undefined> {
	try {
		const s = await fs.lstat(file, { bigint: true });
		return [s.dev, s.ino, s.birthtimeNs].join(":");
	} catch (error) { if (!missing(error)) throw error; }
}
async function json<T>(file: string, fallback: T): Promise<T> {
	try { return JSON.parse(await fs.readFile(file, "utf8")) as T; }
	catch (error) { if (missing(error)) return fallback; throw error; }
}
async function save(file: string, data: unknown) {
	const temp = file + "." + randomUUID();
	try {
		await fs.writeFile(temp, JSON.stringify(data, null, 2) + "\n", { mode: 0o600, flag: "wx" });
		await fs.rename(temp, file);
	} finally { await fs.rm(temp, { force: true }); }
}
async function materialize(directory: string, members: ArchiveMember[]) {
	await fs.mkdir(directory);
	for (const member of members) {
		const file = path.join(directory, member.path);
		await fs.mkdir(path.dirname(file), { recursive: true });
		await fs.writeFile(file, member.bytes, { mode: member.executable ? 0o755 : 0o644, flag: "wx" });
	}
}

/** Resolve existing ancestors. An unusable host path is checked when that host is selected. */
function canonicalDirectory(directory: string): string {
	try { return realpathSync(directory); }
	catch (error) {
		const parent = path.dirname(directory);
		const code = (error as NodeJS.ErrnoException).code;
		if (parent === directory || (code !== "ENOENT" && code !== "ENOTDIR" && code !== "EACCES")) throw error;
		return path.join(canonicalDirectory(parent), path.basename(directory));
	}
}

/** Version 1 repeated the installation for each host. A surviving pin applies to the whole destination. */
function migrateRegistry(legacy: LegacyRegistry): Registry {
	const locations = new Map<string, Location>();
	for (const { host, ...row } of legacy.locations) {
		const target = path.join(row.directory, row.name);
		const existing = locations.get(target);
		if (!existing) {
			locations.set(target, { ...row, entryId: row.entryId ?? "", hosts: [host] });
			continue;
		}
		if (existing.origin !== row.origin || existing.skillId !== row.skillId ||
			(existing.entryId && row.entryId && existing.entryId !== row.entryId) ||
			existing.releaseId !== row.releaseId || existing.archiveSha256 !== row.archiveSha256 ||
			existing.copy !== row.copy || (existing.pin && row.pin && existing.pin !== row.pin)) {
			throw new Error(`Conflicting skill installation records for ${target}. Check installations.json before updating.`);
		}
		if (!existing.hosts.includes(host)) existing.hosts.push(host);
		if (!existing.entryId && row.entryId) existing.entryId = row.entryId;
		existing.pin ??= row.pin;
	}
	return { ...legacy, version: 2, locations: [...locations.values()] };
}

export function destinations(global: boolean): Record<Host, string> {
	const base = global ? os.homedir() : process.cwd();
	const shared = path.join(base, ".agents", "skills");
	const configured = (value: string | undefined, fallback: string) =>
		canonicalDirectory(path.resolve(value || fallback));
	return {
		codex: configured(process.env.AION_CODEX_SKILLS_DIR,
			global && process.env.CODEX_HOME ? path.join(process.env.CODEX_HOME, "skills") : shared),
		"claude-code": configured(process.env.AION_CLAUDE_CODE_SKILLS_DIR,
			global && process.env.CLAUDE_CONFIG_DIR ? path.join(process.env.CLAUDE_CONFIG_DIR, "skills") :
				path.join(base, ".claude", "skills")),
		deepagents: configured(process.env.AION_DEEPAGENTS_SKILLS_DIR, shared),
		antigravity: configured(process.env.AION_ANTIGRAVITY_SKILLS_DIR,
			global ? path.join(base, ".gemini", "config", "skills") : shared)
	};
}

/** Files under the scope's state directory are common to Python and npm. */
export class Installations {
	readonly stateDir: string;
	readonly dirs: Record<Host, string>;
	constructor(global: boolean) {
		this.stateDir = global ? path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"), "aion", "skills") :
			path.join(process.cwd(), ".aion", "skills");
		this.dirs = destinations(global);
	}
	private target(item: Pick<Swap, "host" | "name" | "directory">): string {
		if (!hosts.includes(item.host) || !validName(item.name) || this.dirs[item.host] !== item.directory) {
			throw new Error("The recorded host directory differs from its configuration. Restore the original directory first.");
		}
		return path.join(item.directory, item.name);
	}
	/** Serialize local commands and recover interrupted swaps before reading records. */
	async run<T>(work: (registry: Registry) => Promise<T>): Promise<T> {
		await fs.mkdir(this.stateDir, { recursive: true, mode: 0o700 });
		const release = await lockfile.lock(this.stateDir, { stale: 10_000,
			retries: { retries: 20, minTimeout: 120, maxTimeout: 700 } });
		try {
			const saved = await json<Registry | LegacyRegistry>(this.recordPath, { version: 2, locations: [] });
			if ((saved.version !== 1 && saved.version !== 2) || !Array.isArray(saved.locations)) {
				throw new Error("Unknown skill installation record.");
			}
			const journal = await json<Journal | null>(this.journalPath, null);
			if (journal) {
				if (!uuid.test(journal.id) || !Array.isArray(journal.swaps) ||
					journal.swaps.some(swap => !swap.entryId)) throw new Error("Invalid skill transaction record.");
				const targets = journal.swaps.map(swap => this.target(swap));
				await this.withTargetLocks(targets, () => this.finishJournal(journal, saved.transaction));
			}
			const configured = new Set(Object.values(this.dirs));
			for (const row of saved.locations) {
				if (configured.has(row.directory)) continue;
				const directory = canonicalDirectory(row.directory);
				if (row.directory !== directory &&
					await entryId(path.join(directory, row.name)) === row.entryId) row.directory = directory;
			}
			const registry = saved.version === 1 ? migrateRegistry(saved) : saved;
			if (saved.version === 1) await save(this.recordPath, registry);
			if (journal) await this.cleanObjects(registry);
			return await work(registry);
		} finally { await release(); }
	}
	/** Replay only the original account and workspace, with the original key and time. */
	async report(catalog: SkillCatalog, registry: Registry): Promise<void> {
		for (const item of [...(registry.pending || [])]) {
			if (item.origin !== catalog.origin || item.reporter !== catalog.reporter) continue;
			// A key belongs to one workspace. A signed-in account can switch workspaces.
			if (catalog.reportWorkspace !== undefined && item.workspace !== catalog.reportWorkspace) continue;
			if (!uuid.test(item.skillId) || !uuid.test(item.releaseId) || !uuid.test(item.operationId)) continue;
			try {
				await catalog.reportInstallation(item);
			} catch (error) {
				const reason = error instanceof AccountSessionError || error instanceof CatalogRequestError ? ` ${error.message}` : "";
				console.warn(`Installation report pending.${reason} A later skills command in this workspace will retry.`);
				// A withdrawal or a skill-specific denial affects only this release.
				if (error instanceof CatalogRequestError && error.releaseSpecific) continue;
				break;
			}
			const next = { ...registry, pending: registry.pending!.filter(r => r.operationId !== item.operationId) };
			await save(this.recordPath, next);
			Object.assign(registry, next);
		}
	}
	private get recordPath() { return path.join(this.stateDir, "installations.json"); }
	private get journalPath() { return path.join(this.stateDir, "transaction.json"); }
	private tmp(target: string, id: string, suffix: string) {
		return path.join(path.dirname(target), `.aion-${path.basename(target)}-${id}.${suffix}`);
	}
	/** Finish under the destination locks. A newer occupant keeps ownership of its path. */
	private async finishJournal(journal: Journal, transaction?: string) {
		const committed = transaction === journal.id;
		for (const swap of journal.swaps) {
			const target = this.target(swap);
			const stage = this.tmp(target, journal.id, "new");
			const backup = this.tmp(target, journal.id, "old");
			if (!committed) {
				const current = await entryId(target);
				if (current === swap.entryId)
					await fs.rm(target, { recursive: true, force: true });
				if ((current === undefined || current === swap.entryId) && await stat(backup))
					await fs.rename(backup, target);
			}
			await fs.rm(stage, { recursive: true, force: true });
			await fs.rm(backup, { recursive: true, force: true });
		}
		if (!committed) await fs.rm(path.join(this.stateDir, "objects", journal.id), { recursive: true, force: true });
		await fs.rm(this.journalPath);
	}
	async install(catalog: SkillCatalog, skill: CatalogSkill, releaseId: string,
		chosen: Host[], registry: Registry, options: InstallOptions): Promise<void> {
		if (!validName(skill.canonicalName) || !uuid.test(skill.id) || !uuid.test(releaseId)) throw new Error("Invalid skill identity.");
		const byPath = new Map<string, Host[]>();
		for (const host of chosen) {
			const target = path.join(this.dirs[host], skill.canonicalName);
			byPath.set(target, [...(byPath.get(target) || []), host]);
		}
		await this.withTargetLocks([...byPath.keys()], () =>
			this.replace(catalog, skill, releaseId, byPath, registry, options));
	}
	/** Lock shared host paths in the same order for installs and interrupted transactions. */
	private async withTargetLocks(targets: string[], work: () => Promise<void>) {
		const unlock: Array<() => Promise<void>> = [];
		try {
			for (const target of [...new Set(targets)].sort()) {
				const dir = path.dirname(target);
				await fs.mkdir(dir, { recursive: true });
				unlock.push(await lockfile.lock(dir, { lockfilePath: path.join(dir, `.aion-${path.basename(target)}.lock`),
					stale: 10_000, retries: { retries: 20, minTimeout: 120, maxTimeout: 700 } }));
			}
			await work();
		} finally { for (const release of unlock.reverse()) await release(); }
	}
	private async replace(catalog: SkillCatalog, skill: CatalogSkill, releaseId: string,
		byPath: Map<string, Host[]>, registry: Registry, options: InstallOptions): Promise<void> {
		const id = randomUUID();
		const swaps: (Swap & { location: Location })[] = [];
		const changedReleases = new Set<string>();
		const selected: Location[] = [];
		for (const [target, requested] of byPath) {
			const known = registry.locations.find(row => path.join(row.directory, row.name) === target &&
				row.origin === catalog.origin && row.skillId === skill.id);
			const identity = await entryId(target);
			const ours = identity !== undefined && known?.entryId === identity ? known : undefined;
			if (identity !== undefined && !ours && !options.force) {
				throw new Error(`Destination is occupied: ${target}. Replacement requires --force.`);
			}
			const pin = options.pin ?? (options.advancePin && known?.pin ? releaseId : known?.pin);
			const location: Location = {
				directory: path.dirname(target), name: skill.canonicalName, hosts: [...new Set([...(known?.hosts ?? []), ...requested])],
				origin: catalog.origin, skillId: skill.id, releaseId: pin ?? releaseId, pin,
				archiveSha256: ours?.archiveSha256 ?? "", entryId: identity ?? "", copy: options.copy || !!known?.copy,
			};
			selected.push(location);
			const changed = ours?.releaseId !== location.releaseId;
			if (changed) changedReleases.add(location.releaseId);
			if (changed || options.force || (options.copy && !ours?.copy)) {
				swaps.push({ host: requested[0], directory: location.directory, name: location.name, location });
			}
		}
		const untouched = registry.locations.filter(row => !byPath.has(path.join(row.directory, row.name)));
		const next: Registry = { ...registry, transaction: id, locations: [...untouched, ...selected] };
		const journal: Journal = { id, swaps: [] };
		let journalWritten = false;
		const objects = path.join(this.stateDir, "objects");
		try {
			if (swaps.length) {
				await fs.mkdir(objects, { recursive: true });
				const releases = new Map<string, { directory: string; sha256: string }>();
				for (const { location, ...swap } of swaps) {
					const selectedRelease = location.releaseId;
					let object = releases.get(selectedRelease);
					if (!object) {
						const content = await catalog.download(skill, selectedRelease);
						const operationId = releases.size === 0 ? id : randomUUID();
						object = { directory: path.join(objects, operationId), sha256: content.sha256 };
						await materialize(object.directory, content.members);
						releases.set(selectedRelease, object);
						if (changedReleases.has(selectedRelease)) {
							next.pending = [...(next.pending ?? []), { origin: catalog.origin, workspace: catalog.reportWorkspace,
								reporter: catalog.reporter, skillId: skill.id, releaseId: selectedRelease,
								operationId, occurredAt: new Date().toISOString() }];
						}
					}
					location.archiveSha256 = object.sha256;
					const target = this.target(swap);
					await fs.mkdir(swap.directory, { recursive: true });
					const stage = this.tmp(target, id, "new");
					if (location.copy) {
						await fs.cp(object.directory, stage, { recursive: true, errorOnExist: true, force: false });
					} else await fs.symlink(object.directory, stage, "junction");
					const identity = await entryId(stage);
					if (!identity) throw new Error("The staged installation disappeared.");
					location.entryId = identity;
					journal.swaps.push({ ...swap, entryId: identity });
				}
				await save(this.journalPath, journal);
				journalWritten = true;
				for (const swap of swaps) {
					const target = this.target(swap), backup = this.tmp(target, id, "old");
					const old = await stat(target);
					if (old?.isSymbolicLink() && (await fs.lstat(this.tmp(target, id, "new"))).isSymbolicLink()) {
						// Preserve the link itself, including the identity in the prior registry.
						try { await fs.link(target, backup); }
						catch { await fs.rename(target, backup); }
					} else if (old) await fs.rename(target, backup);
					await fs.rename(this.tmp(target, id, "new"), target);
				}
			}
			await save(this.recordPath, next);
			Object.assign(registry, next);
		} finally {
			if (journalWritten) await this.finishJournal(journal, registry.transaction);
			for (const swap of swaps) await fs.rm(this.tmp(this.target(swap), id, "new"), { recursive: true, force: true });
			await this.cleanObjects(registry);
		}
		for (const row of selected) console.log(`${row.name} ${row.releaseId} → ${path.join(row.directory, row.name)}`);
	}
	private async cleanObjects(registry: Registry) {
		const directory = path.join(this.stateDir, "objects");
		if (!await stat(directory)) return;
		const used = new Set<string>();
		for (const location of registry.locations) {
			const target = path.join(location.directory, location.name);
			if ((await stat(target))?.isSymbolicLink()) used.add(path.resolve(path.dirname(target), await fs.readlink(target)));
		}
		for (const id of await fs.readdir(directory)) {
			const object = path.join(directory, id);
			if (uuid.test(id) && !used.has(object)) await fs.rm(object, { recursive: true, force: true });
		}
	}
}
