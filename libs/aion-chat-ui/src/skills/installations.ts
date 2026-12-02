import { randomUUID } from "node:crypto";
import { promises as fs, realpathSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import lockfile from "proper-lockfile";
import { CatalogRequestError, type ArchiveMember, type CatalogSkill, type SkillCatalog, uuid, validName } from "./catalog.js";

export const hosts = ["codex", "claude-code", "deepagents"] as const;
export type Host = typeof hosts[number];
export interface Location {
	host: Host; origin: string; skillId: string; name: string;
	releaseId: string; archiveSha256: string; entryId: string; pin?: string; copy: boolean; directory: string;
}
interface InstallReport {
	origin: string; workspace?: string; reporter: string; skillId: string; releaseId: string;
	operationId: string; occurredAt: string;
}
export interface Registry { version: 1; transaction?: string; locations: Location[]; pending?: InstallReport[] }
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

/** Resolve existing ancestors even before a host has created its skills directory. */
function canonicalDirectory(directory: string): string {
	try { return realpathSync(directory); }
	catch (error) {
		const parent = path.dirname(directory);
		if (!missing(error) || parent === directory) throw error;
		return path.join(canonicalDirectory(parent), path.basename(directory));
	}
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
		deepagents: configured(process.env.AION_DEEPAGENTS_SKILLS_DIR, shared)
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
			const registry = await json<Registry>(this.recordPath, { version: 1, locations: [] });
			if (registry.version !== 1 || !Array.isArray(registry.locations)) throw new Error("Unknown skill installation record.");
			const journal = await json<Journal | null>(this.journalPath, null);
			if (journal) {
				if (!uuid.test(journal.id) || !Array.isArray(journal.swaps) ||
					journal.swaps.some(swap => !swap.entryId)) throw new Error("Invalid skill transaction record.");
				const targets = journal.swaps.map(swap => this.target(swap));
				await this.withTargetLocks(targets, () => this.finishJournal(journal, registry));
			}
			for (const row of registry.locations) {
				const directory = this.dirs[row.host];
				if (row.directory !== directory && canonicalDirectory(row.directory) === directory &&
					await entryId(path.join(directory, row.name)) === row.entryId) row.directory = directory;
			}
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
				await catalog.request(`${item.skillId}/releases/${item.releaseId}/install-reports`, {
					method: "POST", headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ operationId: item.operationId, occurredAt: item.occurredAt })
				});
			} catch (error) {
				console.warn("Installation report pending. A later skills command in this workspace will retry.");
				// A withdrawal or a skill-specific denial affects only this release.
				if (error instanceof CatalogRequestError && [400, 403, 404, 409, 410].includes(error.status)) continue;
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
	private async finishJournal(journal: Journal, registry: Registry) {
		const committed = registry.transaction === journal.id;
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
		const swaps: Swap[] = [];
		let newInstallation = false;
		const locations = registry.locations.filter(row =>
			!byPath.has(path.join(row.directory, row.name)));
		for (const [target, requested] of byPath) {
			const previous = registry.locations.filter(row => path.join(row.directory, row.name) === target);
			const identity = await entryId(target);
			const known = previous.find(row => row.origin === catalog.origin && row.skillId === skill.id);
			const ours = known?.entryId === identity ? known : undefined;
			const exists = identity !== undefined;
			newInstallation ||= !exists || ours?.releaseId !== releaseId;
			if (exists && !ours && !options.force) throw new Error(`Destination is occupied: ${target}. Replacement requires --force.`);
			const members = new Set([...requested, ...(known ? previous.map(p => p.host) : [])]);
			const copy = options.copy || !!known?.copy;
			for (const host of members) locations.push({ host, directory: path.dirname(target), origin: catalog.origin,
				skillId: skill.id, name: skill.canonicalName, releaseId, archiveSha256: ours?.archiveSha256 || "", entryId: identity || "", pin: options.pin ?? (options.advancePin && known?.pin ? releaseId : undefined), copy });
			if (options.force || !exists || ours?.releaseId !== releaseId || (options.copy && !ours.copy)) {
				swaps.push({ host: requested[0], directory: path.dirname(target), name: skill.canonicalName });
			}
		}
		const next: Registry = { ...registry, transaction: id, locations };
		const journal: Journal = { id, swaps: [] };
		let journalWritten = false;
		const objects = path.join(this.stateDir, "objects");
		const object = path.join(objects, id);
		try {
			if (swaps.length) {
				const content = await catalog.download(skill, releaseId);
				await fs.mkdir(objects, { recursive: true });
				await materialize(object, content.members);
				for (const location of locations) {
					if (location.origin === catalog.origin && location.skillId === skill.id &&
						byPath.has(path.join(location.directory, location.name))) location.archiveSha256 = content.sha256;
				}
				for (const swap of swaps) {
					const target = this.target(swap);
					await fs.mkdir(swap.directory, { recursive: true });
					const stage = this.tmp(target, id, "new");
					if (locations.find(l => l.host === swap.host && l.skillId === skill.id && l.origin === catalog.origin)?.copy) {
						await fs.cp(object, stage, { recursive: true, errorOnExist: true, force: false });
					} else await fs.symlink(object, stage, "junction");
					const identity = await entryId(stage);
					if (!identity) throw new Error("The staged installation disappeared.");
					journal.swaps.push({ ...swap, entryId: identity });
					for (const row of locations) {
						if (row.directory === swap.directory && row.name === swap.name) row.entryId = identity;
					}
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
			if (newInstallation) {
				next.pending = [...(registry.pending || []), { origin: catalog.origin, workspace: catalog.reportWorkspace,
					reporter: catalog.reporter, skillId: skill.id, releaseId, operationId: id, occurredAt: new Date().toISOString() }];
			}
			await save(this.recordPath, next);
			Object.assign(registry, next);
		} finally {
			if (journalWritten) await this.finishJournal(journal, registry);
			for (const swap of swaps) await fs.rm(this.tmp(this.target(swap), id, "new"), { recursive: true, force: true });
			await this.cleanObjects(registry);
		}
		for (const [target] of byPath) console.log(`${skill.canonicalName} ${releaseId} → ${target}`);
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
