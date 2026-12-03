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
const origin = "http://localhost:8080";
let folder: string;
let file: string;
let active: string | null;
let posts: Request[];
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
		vi.spyOn(auth, "getStoredAccessToken").mockImplementation(async () => "login-" + active);
		onPost = async request => Response.json({ id, versionId, revision: 1, metadata: {
			retentionExpiresAt: new URL(request.url).searchParams.get("retentionExpiresAt")
		} });
		vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
			const request = new Request(input, init);
			expect(request.redirect).toBe("error");
			expect(request.headers.get("authorization")).toBe("Bearer login-" + active);
			if (request.url === origin + "/api/graphql") {
				expect((await request.json()).variables.token).toBe("login-" + active);
				return Response.json({ data: { login: { activeOrganizationId: active } } });
			}
			expect(new URL(request.url).pathname).toBe("/files");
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
		const result = await runFiles(["upload", file, "--file-name", "reports\\nfl\\renamed.csv", "--agent-identity-id", owner,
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
		expect(JSON.parse(typeof meta === "string" ? meta : await meta.text())).toEqual({ fileName: "reports/nfl/renamed.csv", tags: ["nfl", "sports"] });
		expect((body.get("file") as File).name).toBe("renamed.csv");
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

	it("distinguishes changed file contents from other upload conflicts", async () => {
		const retry = ["upload", file, "--operation-id", id, "--json"];
		onPost = async () => Response.json({ error: { code: "file_replay_content_mismatch" } }, { status: 409 });
		await expect(runFiles(retry)).rejects.toThrow("already used to upload different file contents");
		onPost = async () => new Response("Conflict", { status: 409 });
		await expect(runFiles(retry)).rejects.toThrow("Upload conflict (HTTP 409)");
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
			["--workspace", workspace], ["--purpose", "agent"]]) {
			await expect(runFiles(["upload", file, ...args])).rejects.toThrow();
		}
		await expect(runFiles(["upload", folder])).rejects.toThrow("regular file");
		await expect(runFiles(["upload", file + ".missing"])).rejects.toThrow();
		expect(auth.getStoredAccessToken).not.toHaveBeenCalled();
	});
});
