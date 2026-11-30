import React from "react";
import { render } from "ink-testing-library";
import Yoga from "yoga-layout";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { ChatSession } from "../src/components/ChatSession.js";
import type { TranscriptEntry } from "../src/components/MessageBubble.js";

// Ink frees the layout node of every element it removes, and a render that
// reads the size of a freed node reads released memory: any number, up to a
// size so large that the frame is never finished. The layout calls below are
// Ink's own, so the nodes they pass are the ones a render later reads; a node
// counts as freed with its whole subtree.
type LayoutNode = object;
type Method = (this: LayoutNode, ...args: unknown[]) => unknown;

const prototype = Object.getPrototypeOf(Yoga.Node.create()) as Record<string, Method>;
const originals = new Map<string, Method>();
const children = new WeakMap<LayoutNode, Set<LayoutNode>>();
const freed = new WeakSet<LayoutNode>();
const freedReads: string[] = [];

function patch(name: string, replacement: (original: Method) => Method): void {
	const original = prototype[name];
	originals.set(name, original);
	prototype[name] = replacement(original);
}

function markFreed(node: LayoutNode): void {
	freed.add(node);
	for (const child of children.get(node) ?? []) markFreed(child);
}

beforeAll(() => {
	patch("insertChild", (original) => function (child, ...rest) {
		const known = children.get(this) ?? new Set<LayoutNode>();
		known.add(child as LayoutNode);
		children.set(this, known);
		return original.call(this, child, ...rest);
	});
	patch("removeChild", (original) => function (child) {
		children.get(this)?.delete(child as LayoutNode);
		return original.call(this, child);
	});
	patch("freeRecursive", (original) => function () {
		markFreed(this);
		return original.call(this);
	});
	patch("free", (original) => function () {
		freed.add(this);
		return original.call(this);
	});
	for (const name of ["getComputedWidth", "getComputedHeight"]) {
		patch(name, (original) => function (...args) {
			if (freed.has(this)) freedReads.push(name);
			return original.apply(this, args);
		});
	}
});

afterAll(() => {
	for (const [name, original] of originals) prototype[name] = original;
});

describe("ChatSession scrollback", () => {
	it("keeps the scrollback mounted when the conversation empties, so no render reads a freed layout", () => {
		const entry: TranscriptEntry = { id: "user-1", role: "user", body: "question", isFinalized: true };
		const session = (entries: TranscriptEntry[]) => (
			<ChatSession
				entries={entries}
				discoveredCount={1}
				sourceCount={1}
				requestMode="send-message"
				responseMode="message-output"
			/>
		);

		const app = render(session([entry]));
		app.rerender(session([]));
		app.rerender(session([]));

		expect(freedReads).toEqual([]);
		app.unmount();
	});
});
