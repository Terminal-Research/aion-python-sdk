import { afterEach, describe, expect, it } from "vitest";

import {
	formatHint,
	hintSummary,
	newGuestSessionHint,
	setHintPlace,
	shellCommand,
	signInHint,
	workspaceHint
} from "../src/lib/hints.js";
import { browserPageMessage, loginTarget } from "../src/lib/loginOutput.js";

const PYTHON = { AION_CHAT_CREDENTIAL_HELPER: "[\"python\"]" };

afterEach(() => {
	setHintPlace("terminal");
	delete process.env.AION_CHAT_CREDENTIAL_HELPER;
});

describe("formatHint", () => {
	it("puts each command on its own indented line after the reason", () => {
		expect(formatHint("Apply the migrations with", ["aion db migrate"])).toBe(
			"Apply the migrations with:\n\n  aion db migrate"
		);
	});

	it("lists several commands and ends with a note", () => {
		expect(formatHint("Start a new one", ["/session new a", "/session new b"], "History stays behind.")).toBe(
			"Start a new one:\n\n  /session new a\n  /session new b\n\nHistory stays behind."
		);
	});
});

describe("hintSummary", () => {
	it("keeps the reason of a hint as one sentence", () => {
		expect(hintSummary("Authentication failed. Sign in again:\n\n  aio login")).toBe("Authentication failed. Sign in again.");
	});

	it("leaves other messages alone", () => {
		expect(hintSummary("Aion Control Plane did not respond.")).toBe("Aion Control Plane did not respond.");
	});
});

describe("commands by place and launcher", () => {
	it("names the npm command in a terminal", () => {
		expect(signInHint("Sign in")).toBe("Sign in:\n\n  aio login");
		expect(workspaceHint("Choose")).toBe("Choose:\n\n  aio workspace");
	});

	it("names the Python command when the Python package started the CLI", () => {
		expect(shellCommand("aio login", "aion chat login", PYTHON)).toBe("aion chat login");
		Object.assign(process.env, PYTHON);
		expect(signInHint("Sign in")).toBe("Sign in:\n\n  aion chat login");
		expect(workspaceHint("Choose")).toBe("Choose:\n\n  aion workspace");
	});

	it("names the slash command inside the chat, whoever started it", () => {
		Object.assign(process.env, PYTHON);
		setHintPlace("chat");
		expect(signInHint("Sign in")).toBe("Sign in:\n\n  /login");
		expect(workspaceHint("Choose")).toBe("Choose:\n\n  /workspace");
		expect(newGuestSessionHint("Start a new one", "Note.")).toBe("Start a new one:\n\n  /session new <source-key>\n\nNote.");
	});

	it("replaces a guest session with the one-shot command in a terminal", () => {
		expect(newGuestSessionHint("Start a new one", "Note.")).toBe(
			'Start a new one:\n\n  aio run --new-session --url <endpoint> "your message"\n\nNote.'
		);
	});
});

describe("login output", () => {
	it("names the environment by its address", () => {
		expect(loginTarget("staging")).toBe("https://app-staging.aion.to");
		expect(loginTarget("development", "http://localhost:8081")).toBe("http://localhost:8081");
	});

	it("always prints the link to the page", () => {
		expect(browserPageMessage("the sign-in page", "https://example.test/device", true)).toBe(
			"Opening the sign-in page in your browser. If it did not open, go to:\n\n  https://example.test/device"
		);
		expect(browserPageMessage("the sign-in page", "https://example.test/device", false)).toBe(
			"Open the sign-in page in your browser:\n\n  https://example.test/device"
		);
	});
});
