import { defineConfig } from "vitest/config";

export default defineConfig({
	test: {
		// Ink reads CI once, when it is imported (is-in-ci), and in CI renders
		// only the final frame and leaves the cursor alone. The UI tests check
		// the frames and the cursor as a terminal shows them, so they run as on
		// a developer's terminal whatever the environment says.
		env: {
			CI: "false",
			CONTINUOUS_INTEGRATION: "false",
			// The chat appends what is submitted to a history file in the user's
			// configuration directory. Tests keep none, except those of the
			// history, which turn it on in a directory of their own.
			AION_CHAT_HISTORY: "0"
		},
		// The test files run one at a time. Run side by side on a CI runner,
		// the UI tests render later than they expect, and a worker can run out
		// of memory.
		fileParallelism: false
	}
});
