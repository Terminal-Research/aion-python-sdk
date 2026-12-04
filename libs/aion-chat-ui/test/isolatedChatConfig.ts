import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { vi } from "vitest";

/** Give an auth test its own saved login and settings directory. */
export async function isolateChatConfig(): Promise<() => Promise<void>> {
	const directory = await mkdtemp(path.join(tmpdir(), "aio-chat-config-"));
	vi.stubEnv("XDG_CONFIG_HOME", directory);
	return async () => {
		vi.unstubAllEnvs();
		await rm(directory, { recursive: true, force: true });
	};
}
