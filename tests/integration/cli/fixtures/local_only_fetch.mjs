// Loaded into the packaged CLI with --import: a request for any host other than
// 127.0.0.1 fails, so a test reaches its local server only - no control plane,
// no guest session, no keychain record outside the test.
const localFetch = globalThis.fetch;

globalThis.fetch = async (input, init) => {
  const url = new URL(new Request(input, init).url);
  if (url.hostname !== "127.0.0.1") {
    throw new Error(`Unexpected external request in CLI test: ${url.origin}`);
  }
  return localFetch(input, init);
};
