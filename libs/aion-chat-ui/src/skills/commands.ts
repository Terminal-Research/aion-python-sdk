import { existsSync, statSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { parseArgs, stripVTControlCharacters } from "node:util";
import { createInterface } from "node:readline/promises";
import { CatalogRequestError, connectCatalog, type CatalogSkill, uuid } from "./catalog.js";
import { hosts, type Host, Installations } from "./installations.js";
import { shellCommand } from "../lib/hints.js";
import { readArguments } from "../lib/usageError.js";

const help = `skills install <catalog-id-or-name> [options]
skills update [installed-id-or-name] [options]

  -a, --agent HOST    Repeat for ${hosts.join(", ")}, or select '*' for all.
  -g, --global        Install to user directories. The default is the current project.
  -y, --yes           Skip routine prompts. Occupied unmanaged paths still require --force.
      --copy          Make independent copies in distinct directories.
      --release ID    Install and pin this release at each selected destination.
                      Hosts sharing a destination share its pin. Ordinary updates skip it.
      --force         Replace occupied destinations. On update, advance a pin to the
                      latest release and save that pin only after a successful update.
`;

async function ask(question: string): Promise<string> {
	const io = createInterface({ input: process.stdin, output: process.stdout });
	try { return (await io.question(question)).trim(); } finally { io.close(); }
}
async function selectSkill(found: CatalogSkill[], yes: boolean): Promise<CatalogSkill> {
	if (found.length === 1) return found[0];
	if (!found.length) throw new Error("No matching skill is available in this workspace.");
	const choices = found.map((skill, index) => {
		const handle = skill.publisher?.handle?.replace(/^@/, "");
		const publisher = handle ? `@${handle}` : skill.publisher?.name || `Publisher ${skill.publisherId}`;
		const workspace = skill.organizationName || skill.organizationId;
		const labels = [skill.displayName, publisher, workspace, skill.sourcePath, skill.id];
		const label = stripVTControlCharacters(labels.filter(Boolean).join(" · "))
			.replace(/[\p{Cc}\u2028\u2029]+/gu, " ");
		return `${index + 1}. ${label}`;
	}).join("\n");
	if (yes || !process.stdin.isTTY) throw new Error(`Multiple skills match. Choose a catalog ID:\n${choices}`);
	console.log(choices);
	const choice = Number(await ask("Choose a skill number: "));
	if (!Number.isInteger(choice) || !found[choice - 1]) throw new Error("No skill selected.");
	return found[choice - 1];
}

function parseHosts(raw: string[]): Host[] {
	const selected = new Set<Host>();
	for (const value of raw) {
		if (value === "*") hosts.forEach(h => selected.add(h));
		else if (hosts.includes(value as Host)) selected.add(value as Host);
		else throw new Error(`Unknown host '${value}'. Choose ${hosts.join(", ")}.`);
	}
	return [...selected];
}
async function chooseHosts(local: Installations, yes: boolean): Promise<Host[]> {
	const detected = hosts.filter(h => {
		if (h === "antigravity") {
			const gemini = path.join(os.homedir(), ".gemini");
			return [process.env.AION_ANTIGRAVITY_SKILLS_DIR, path.join(gemini, "config", "skills"),
				path.join(gemini, "antigravity"), path.join(gemini, "antigravity-cli")]
				.some(dir => dir && existsSync(dir) && statSync(dir, { throwIfNoEntry: false })?.isDirectory());
		}
		const marker = { codex: ".codex", "claude-code": ".claude", deepagents: ".deepagents" }[h];
		return [local.dirs[h], path.join(process.cwd(), marker), path.join(os.homedir(), marker)].some(p => existsSync(p));
	});
	if (yes || !process.stdin.isTTY) {
		if (!detected.length) throw new Error("No host detected. Select one with --agent.");
		return detected;
	}
	for (const h of hosts) console.log(`${h} → ${local.dirs[h]}${detected.includes(h) ? " (detected)" : ""}`);
	const selected = await ask(`Select hosts separated by commas [${detected.join(",")}]: `);
	const result = selected ? parseHosts(selected.split(",").map(s => s.trim())) : detected;
	if (!result.length) throw new Error("Select at least one host.");
	return result;
}

export async function runSkills(argv: string[]): Promise<void> {
	const [action, ...rest] = argv;
	if (!action || [action, ...rest].some(arg => arg === "--help" || arg === "-h")) {
		console.log(help); return;
	}
	// Everything read from the arguments alone is checked here, before the catalog or
	// the installed skills are touched: what it rejects is a wrong command line.
	const skills = shellCommand("aio skills", "aion skills");
	const { values, selector, releaseId, requested } = readArguments(`${skills} --help`, () => {
		if (action !== "install" && action !== "update") throw new Error("Choose skills install or skills update.");
		const { values, positionals } = parseArgs({ args: rest, allowPositionals: true, options: {
			agent: { type: "string", short: "a", multiple: true }, global: { type: "boolean", short: "g" },
			yes: { type: "boolean", short: "y" }, copy: { type: "boolean" }, force: { type: "boolean" },
			release: { type: "string" }
		} });
		const selector = positionals[0]?.trim();
		if (selector === "") throw new Error("The skill name or ID cannot be blank.");
		if (positionals.length > 1) throw new Error(`${skills} ${action} takes one skill name or ID.`);
		if (action === "install" && selector === undefined) throw new Error(`${skills} install needs a skill name or ID.`);
		const releaseId = values.release?.toLowerCase();
		if (releaseId !== undefined && (action !== "install" || !uuid.test(releaseId))) throw new Error("--release requires install and a release UUID.");
		return { values, selector, releaseId, requested: parseHosts(values.agent || []) };
	});
	const local = new Installations(!!values.global);
	const yes = !!values.yes;
	const catalog = await connectCatalog();
	await local.run(async registry => {
		if (action === "install") {
			const skill = await selectSkill(await catalog.find(selector), yes);
			const chosen = requested.length ? requested : await chooseHosts(local, yes);
			await local.install(catalog, skill, releaseId ?? skill.releaseId, chosen, registry,
				{ force: !!values.force, copy: !!values.copy, pin: releaseId });
			await local.report(catalog, registry);
			return;
		}
		const installedSelector = selector?.toLowerCase();
		const field = installedSelector && uuid.test(installedSelector) ? "skillId" : "name";
		const matches = registry.locations.filter(row => row.origin === catalog.origin &&
			(!installedSelector || row[field] === installedSelector) &&
			(!requested.length || row.hosts.some(host => requested.includes(host))));
		const ids = [...new Set(matches.map(r => r.skillId))];
		if (selector && !ids.length) throw new Error("No matching installation in this scope.");
		if (selector && ids.length > 1) throw new Error(`Choose an installed skill ID: ${ids.join(", ")}`);
		if (!ids.length) console.log("No skills installed in this scope.");
		const unavailable: string[] = [];
		for (const id of ids) {
			const rows = matches.filter(r => r.skillId === id);
			const active = rows.flatMap(row => {
				const selected = row.hosts.filter(host => !requested.length || requested.includes(host));
				if (row.pin && !values.force) {
					console.log(`Skipped ${row.name} (${selected.join(", ")}), pinned to ${row.pin}.`);
					return [];
				}
				if (selected.some(host => local.dirs[host] !== row.directory)) {
					throw new Error(`Restore the configured host directory ${row.directory} before update.`);
				}
				return selected;
			});
			if (!active.length) continue;
			try {
				const skill = await selectSkill(await catalog.find(id), true);
				await local.install(catalog, skill, skill.releaseId, active, registry,
					{ force: !!values.force, copy: !!values.copy, advancePin: !!values.force });
			} catch (error) {
				if (!(error instanceof CatalogRequestError) || !error.unavailable) throw error;
				unavailable.push(`${rows[0].name} (${id}, ${error.label})`);
			}
		}
		await local.report(catalog, registry);
		if (unavailable.length) throw new Error(`Could not update: ${unavailable.join(", ")}.`);
	});
}
