import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { runFiles } from "../src/files.js";
import * as auth from "../src/lib/workosAuth.js";

const workspace = "aa000000-0000-4000-8000-000000000001";
const second = "aa000000-0000-4000-8000-000000000002";
const owner = "aa000000-0000-4000-8000-000000000003";
const id = "aa000000-0000-4000-8000-000000000004";
const versionId = "aa000000-0000-4000-8000-000000000005";
const nextVersionId = "aa000000-0000-4000-8000-000000000006";
const origin = "http://localhost:8080";
let folder: string;
let file: string;
let active: string | null;
let accessToken: () => string;
let posts: Request[];
const candidate = { id, versionId, revision: 3, ownerName: "NFL Stats", byteSize: 10, createdAt: "2026-12-01T10:00:00Z" };
const empty = { candidates: [], retry: null, nextPageToken: null };
let lookups: Record<string, string>[];
let onLookup: (query: Record<string, string>) => Response;
let onPost: (request: Request) => Promise<Response>;

describe("files upload", () => {
	beforeEach(async () => {
		folder = await mkdtemp(path.join(tmpdir(), "aion-files-"));
		await mkdir(path.join(folder, "aion"));
		await writeFile(path.join(folder, "aion", "chat2.json"), JSON.stringify({ selectedEnvironment: "development" }));
		file = path.join(folder, "local.csv");
		await writeFile(file, "points\n42\n");
		vi.stubEnv("XDG_CONFIG_HOME", folder);
		active = workspace;
		posts = [];
		lookups = [];
		onLookup = () => Response.json(empty);
		accessToken = () => "login-" + active;
		vi.spyOn(auth, "getStoredAccessToken").mockImplementation(async () => accessToken());
		onPost = async request => {
			const params = new URL(request.url).searchParams;
			return Response.json({ id, versionId: request.method === "PUT" ? nextVersionId : versionId,
				revision: Number(params.get("expectedRevision") ?? 0) + 1,
				metadata: { retentionExpiresAt: params.get("retentionExpiresAt") } });
		};
		vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
			const request = new Request(input, init);
			expect(request.redirect).toBe("error");
			expect(request.headers.get("authorization")).toBe("Bearer " + accessToken());
			if (request.url === origin + "/api/graphql") {
				expect(request.method).toBe("POST");
				expect(request.headers.get("content-type")).toBe("application/json");
				const { query, variables } = await request.json();
				if (query.includes("query FileUploadOptions(")) {
					lookups.push(variables);
					const reply = onLookup(variables);
					if (!reply.ok) return reply;
					return Response.json({ data: { fileUploadOptions: await reply.json() } });
				}
				expect(variables.token).toBe(accessToken());
				return Response.json({ data: { login: { activeOrganizationId: active } } });
			}
			const url = new URL(request.url);
			expect(url.pathname).toBe(request.method === "PUT" ? "/files/" + id : "/files");
			posts.push(request);
			return onPost(request);
		});
	});
	afterEach(async () => {
		vi.restoreAllMocks();
		vi.unstubAllGlobals();
		vi.unstubAllEnvs();
		await rm(folder, { recursive: true, force: true });
	});

	it("uses the local basename and the active login on each upload, even after a workspace switch", async () => {
		for (const organization of [workspace, second]) {
			active = organization;
			const result = JSON.parse(await runFiles(["upload", file, "--json"]));
			const request = posts.at(-1)!;
			const params = new URL(request.url).searchParams;
			expect(params.get("organizationId")).toBe(organization);
			expect(params.get("purpose")).toBe("OrganizationArtifact");
			expect(params.has("agentIdentityId")).toBe(false);
			expect(params.has("retentionExpiresAt")).toBe(false);
			expect(params.get("byteSize")).toBe("10");
			const body = await request.formData();
			const metadata = body.get("metadata")!;
			expect(JSON.parse(typeof metadata === "string" ? metadata : await metadata.text())).toEqual({ fileName: "local.csv" });
			const part = body.get("file") as File;
			expect([part.name, part.type, await part.text()]).toEqual(["local.csv", "text/csv", "points\n42\n"]);
			expect(result).toEqual({ fileId: id, versionId, revision: 1, versionUrl: origin + "/files/" + id +
				"/versions/" + versionId + "/content", retentionExpiresAt: null });
		}
		expect(new URL(posts[0].url).searchParams.get("operationId")).not.toBe(new URL(posts[1].url).searchParams.get("operationId"));
	});

	it("sends the logical path and all tags before the bytes, with an explicit agent owner", async () => {
		const result = await runFiles(["upload", file, "--file-name", "reports\\nfl\\renamed.png", "--agent-identity-id", owner,
			"--tag", "nfl", "--tag", "sports", "--expires-at", "2099-01-01T10:30:00.123456+02:00"]);
		const request = posts[0];
		const params = new URL(request.url).searchParams;
		expect(params.get("agentIdentityId")).toBe(owner);
		expect(params.get("purpose")).toBe("AgentArtifact");
		expect(params.get("retentionExpiresAt")).toBe("2099-01-01T08:30:00.123456Z");
		expect(result).toContain(owner);
		const body = await request.formData();
		expect([...body.keys()]).toEqual(["metadata", "file"]);
		const meta = body.get("metadata")!;
		expect(JSON.parse(typeof meta === "string" ? meta : await meta.text())).toEqual({ fileName: "reports/nfl/renamed.png", tags: ["nfl", "sports"] });
		const part = body.get("file") as File;
		expect([part.name, part.type]).toEqual(["renamed.png", "text/csv"]);
	});

	it("uses the same fallback for an extensionless file on a retry with a different path spelling", async () => {
		await writeFile(path.join(folder, "json"), '{"points":42}');
		const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
		const originalDirectory = process.cwd();
		process.chdir(folder);
		try {
			for (const spelling of ["json", "./json", path.join(folder, "json")]) {
				const receipt = await runFiles(["upload", spelling, "--file-name", "report.json", "--operation-id", id, "--json"]);
				const part = (await posts.at(-1)!.formData()).get("file") as File;
				expect(part.type).toBe("application/octet-stream");
				expect(JSON.parse(receipt).fileId).toBe(id);
			}
		} finally {
			process.chdir(originalDirectory);
		}
		expect(warn).toHaveBeenCalledTimes(3);
		expect(warn).toHaveBeenCalledWith(expect.stringContaining("--media-type"));
	});

	it("accepts an explicit MIME type and warns only when it cannot infer one", async () => {
		const unknown = path.join(folder, "report.unknown-extension");
		await writeFile(unknown, "42");
		const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
		for (const [source, flags, expected] of [
			[file, [], "text/csv"],
			[file, ["--media-type", "text/plain"], "text/plain"],
			[unknown, ["--media-type", "application/json"], "application/json"],
			[unknown, [], "application/octet-stream"],
		] as const) {
			await runFiles(["upload", source, ...flags]);
			const part = (await posts.at(-1)!.formData()).get("file") as File;
			expect(part.type).toBe(expected);
		}
		expect(warn).toHaveBeenCalledOnce();
		expect(warn).toHaveBeenCalledWith(expect.stringContaining("application/octet-stream"));
	});

	it("reports an unknown result with a replayable ID and the resolved TTL, including unreadable receipts", async () => {
		const confirm = onPost;
		for (const fail of [async () => { throw new Error("connection lost"); }, async () => Response.json({ id }), async () => new Response(null, { status: 503 })]) {
			onPost = fail;
			const error = await runFiles(["upload", file, "--ttl", "7d"]).then(() => "", (cause: Error) => cause.message);
			const original = new URL(posts.at(-1)!.url).searchParams;
			const operationId = original.get("operationId")!;
			const expiry = original.get("retentionExpiresAt")!;
			expect(error).toContain("--operation-id " + operationId);
			expect(error).toContain("--expires-at " + expiry);
			onPost = confirm;
			await runFiles(["upload", file, "--operation-id", operationId, "--expires-at", expiry]);
			expect(new URL(posts.at(-1)!.url).searchParams.toString()).toBe(original.toString());
		}
	});

	it("replays a rejected upload with the same file bytes, receipt ID and expiry", async () => {
		const claims = Buffer.from(JSON.stringify({ sub: "u", org_id: workspace })).toString("base64url");
		const old = `header.${claims}.old`, fresh = `header.${claims}.new`;
		let current = old;
		accessToken = () => current;
		vi.mocked(auth.getStoredAccessToken).mockImplementation(async (_env, options) => {
			if (options?.forceRefresh) {
				expect(options.rejectedAccessToken).toBe(old);
				current = fresh;
			}
			return current;
		});
		const accept = onPost;
		const bytes: string[] = [];
		onPost = async request => {
			bytes.push(await ((await request.formData()).get("file") as File).text());
			return posts.length === 1 ? new Response(null, { status: 401 }) : accept(request);
		};
		await expect(runFiles(["upload", file, "--ttl", "4h", "--json"])).resolves.toContain(versionId);
		expect(posts.map(p => p.headers.get("Authorization"))).toEqual(["Bearer " + old, "Bearer " + fresh]);
		expect(bytes).toEqual(["points\n42\n", "points\n42\n"]);
		expect(posts[1].url).toBe(posts[0].url);
		expect(lookups).toHaveLength(1);
	});

	it("reports an active upload with its original retry parameters", async () => {
		onPost = async () => Response.json({ error: { code: "file_in_progress" } }, { status: 409 });
		const error = await runFiles(["upload", file, "--ttl", "7d"]).catch((cause: Error) => cause.message);
		const original = new URL(posts[0].url).searchParams;
		expect(error).toContain("still in progress");
		expect(error).toContain("--operation-id " + original.get("operationId"));
		expect(error).toContain("--expires-at " + original.get("retentionExpiresAt"));
	});

	it("distinguishes changed file contents from other upload conflicts", async () => {
		const retry = ["upload", file, "--operation-id", id, "--json"];
		onPost = async () => Response.json({ error: { code: "file_replay_content_mismatch" } }, { status: 409 });
		await expect(runFiles(retry)).rejects.toThrow("already used to upload different file contents");
		onPost = async () => new Response("Conflict", { status: 409 });
		await expect(runFiles(retry)).rejects.toThrow("Upload conflict (HTTP 409)");
	});

	it("offers every writable copy before transferring bytes, then replaces the selected revision", async () => {
		onLookup = query => Response.json(query.pageToken
			? { ...empty, candidates: [candidate] }
			: { ...empty, candidates: [{ ...candidate, id: second }], nextPageToken: "page2" });
		const pick = vi.fn(async (title: string, choices: string[]) => {
			expect(posts).toHaveLength(0);
			expect(title).toContain("reports/nfl/local.csv");
			expect(choices).toEqual([expect.stringContaining(second), expect.stringContaining(id), "Keep both"]);
			expect(choices[1]).toContain("NFL Stats · Agent Artifact");
			return 1;
		});
		const result = await runFiles(["upload", file, "--file-name", "reports/nfl/local.csv", "--agent-identity-id", owner], pick);
		expect(pick).toHaveBeenCalledOnce();
		expect(lookups[0]).toEqual({ organizationId: workspace, fileName: "reports/nfl/local.csv", agentIdentityId: owner });
		expect(lookups[1].pageToken).toBe("page2");
		expect(posts[0].method).toBe("PUT");
		const url = new URL(posts[0].url);
		expect(url.searchParams.get("expectedRevision")).toBe("3");
		expect(url.searchParams.get("expectedVersionId")).toBe(versionId);
		expect(url.searchParams.has("retentionExpiresAt")).toBe(false);
		expect(result).toContain("Replaced reports/nfl/local.csv");
	});

	it("requires a choice in scripts and JSON mode and checks explicit replacement eligibility", async () => {
		onLookup = () => Response.json({ ...empty, candidates: [candidate] });
		const pick = vi.fn(async () => 0);
		await expect(runFiles(["upload", file, "--json"], pick)).rejects.toThrow("--keep-both");
		expect(pick).not.toHaveBeenCalled();
		await expect(runFiles(["upload", file, "--replace", owner])).rejects.toThrow("same path, purpose and owner");
		await expect(runFiles(["upload", file, "--ttl", "1w", "--replace", id])).rejects.toThrow("keeps the existing expiry");
		await expect(runFiles(["upload", file], async () => { throw new Error("Upload cancelled."); })).rejects.toThrow("cancelled");
		expect(posts).toHaveLength(0);
		await runFiles(["upload", file, "--keep-both", "--json"]);
		await runFiles(["upload", file, "--replace", id, "--json"]);
		await runFiles(["upload", file], async () => 1);
		expect(posts.map(p => p.method)).toEqual(["POST", "PUT", "POST"]);
	});

	it("requires the next revision and a new version to confirm a replacement", async () => {
		onLookup = () => Response.json({ ...empty, candidates: [candidate] });
		for (const receipt of [{ versionId, revision: 4 }, { versionId: nextVersionId, revision: 3 }]) {
			onPost = async () => Response.json({ id, ...receipt, metadata: {} });
			await expect(runFiles(["upload", file, "--replace", id])).rejects.toThrow("could not be confirmed");
		}
	});

	it("recovers the original create or replacement after a lost reply without asking again", async () => {
		const args = ["upload", file, "--operation-id", second, "--json"];
		onLookup = () => Response.json({ ...empty, retry: { replacement: null } });
		await runFiles(args);
		await expect(runFiles([...args, "--replace", id])).rejects.toThrow("different upload choice");
		onLookup = () => Response.json({ ...empty, retry: { replacement: { fileId: id, expectedVersionId: versionId, expectedRevision: 2 } } });
		await expect(runFiles([...args, "--keep-both"])).rejects.toThrow("different upload choice");
		await runFiles(args);
		expect(lookups.every(query => query.operationId === second)).toBe(true);
		expect(posts.map(p => p.method)).toEqual(["POST", "PUT"]);
		expect(new URL(posts[1].url).searchParams.get("expectedRevision")).toBe("2");
		onPost = async () => new Response(null, { status: 409 });
		await expect(runFiles(args)).rejects.toThrow("Replacement conflict");
		expect(posts.at(-1)?.method).toBe("PUT");
	});

	it("stops when the lookup fails or returns invalid or looping results", async () => {
		for (const response of [() => new Response(null, { status: 503 }), () => Response.json({}),
			() => Response.json({ ...empty, candidates: [candidate], nextPageToken: "loop" })]) {
			onLookup = response;
			await expect(runFiles(["upload", file])).rejects.toThrow();
		}
		expect(posts).toHaveLength(0);
	});

	it("requires a confirmed workspace and reports a rejected upload", async () => {
		active = null;
		await expect(runFiles(["upload", file])).rejects.toThrow("active workspace");
		expect(posts).toHaveLength(0);
		active = workspace;
		for (const status of [403, 413]) {
			onPost = async () => new Response(null, { status });
			await expect(runFiles(["upload", file])).rejects.toThrow(String(status));
		}
	});

	it("rejects invalid local inputs and unsupported selectors before accessing credentials", async () => {
		for (const args of [["--ttl", "0h"], ["--ttl", "7d", "--expires-at", "2099-01-01T00:00Z"],
			["--expires-at", "2099-02-30T00:00Z"], ["--expires-at", "2099-01-01"], ["--expires-at", "2000-01-01T00:00Z"],
			["--file-name", "../outside"], ["--file-name", "C:\\outside"], ["--operation-id", "invalid"],
			["--media-type", ""], ["--media-type", "json"], ["--media-type", "text/plain; charset=utf-8"],
			["--replace", "bad"], ["--replace", id, "--keep-both"], ["--workspace", workspace], ["--purpose", "agent"]]) {
			await expect(runFiles(["upload", file, ...args])).rejects.toThrow();
		}
		await expect(runFiles(["upload", folder])).rejects.toThrow("regular file");
		await expect(runFiles(["upload", file + ".missing"])).rejects.toThrow();
		expect(auth.getStoredAccessToken).not.toHaveBeenCalled();
	});
});
