import { randomUUID } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, expect, it, vi } from "vitest";
import { AccountRequests } from "../src/lib/accountRequests.js";
import { SkillCatalog } from "../src/skills/catalog.js";
import { Installations } from "../src/skills/installations.js";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.restoreAllMocks(); });

it.each(["refreshed", "expired", "API key"] as const)(
	"handles a 401 for a saved installation report with a %s credential", async mode => {
		const directory = await mkdtemp(path.join(tmpdir(), "aion-report-"));
		try {
			vi.stubEnv("XDG_STATE_HOME", directory);
			const origin = "https://api.example.test";
			const claims = Buffer.from(JSON.stringify({ sub: "user", org_id: "team" })).toString("base64url");
			const old = `hdr.${claims}.old`, fresh = `hdr.${claims}.new`;
			const refresh = vi.fn(async () => fresh);
			const credential = mode === "API key" ? "user-key" : new AccountRequests(old, refresh);
			const catalog = new SkillCatalog(origin, credential, "reporter", "team");
			const store = new Installations(true);
			const pending = { skillId: randomUUID(), releaseId: randomUUID(), operationId: randomUUID(),
				occurredAt: new Date().toISOString(), reporter: "reporter", origin, workspace: "team" };
			const file = path.join(store.stateDir, "installations.json");
			const variables: unknown[] = [];
			const bearers: (string | null)[] = [];
			vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
				expect(url).toBe(origin + "/api/graphql");
				const request = JSON.parse(String(init.body));
				expect(request.query).toMatch(/mutation ReportSkillInstallation\(/);
				variables.push(request.variables);
				bearers.push(new Headers(init.headers).get("Authorization"));
				return variables.length === 2 && mode === "refreshed" ? Response.json({ data: { reportSkillInstallation: true } })
					: new Response(null, { status: 401 });
			});
			const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
			await store.run(async () => { await writeFile(file, JSON.stringify({ version: 2, locations: [], pending: [pending] })); });
			await store.run(registry => store.report(catalog, registry));
			const saved = JSON.parse(await readFile(file, "utf8"));
			expect(saved.pending).toEqual(mode === "refreshed" ? [] : [pending]);
			if (mode === "API key") {
				expect(bearers).toEqual(["Bearer user-key"]);
				expect(refresh).not.toHaveBeenCalled();
				expect(warn).toHaveBeenCalledWith(expect.stringContaining("Check AION_USER_API_KEY"));
			} else {
				expect(refresh).toHaveBeenCalledTimes(1);
				expect(bearers).toEqual(["Bearer " + old, "Bearer " + fresh]);
				expect(variables[1]).toEqual(variables[0]);
				if (mode === "expired") expect(warn).toHaveBeenCalledWith(expect.stringContaining("\n\n  aio login"));
				else expect(warn).not.toHaveBeenCalled();
			}
		} finally { await rm(directory, { recursive: true, force: true }); }
	}
);
