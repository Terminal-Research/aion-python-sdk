---
name: public-readme
description: >-
  Decides what goes on the SDK's two package pages and keeps the SDK's internals off them: the root README.md (the
  PyPI page of aionto-sdk) and libs/aion-chat-ui/README.md (the npm page of @terminal-research/aion). Use it before
  every edit of either file, however small - one sentence, a table row, a badge, a link, a comment in a code
  block - and when a code change makes either file stale, when reviewing or auditing them, or when asked whether
  something belongs in a README. Not for subpackage READMEs, docs/development/ or docstrings.
---

# Public README

`README.md` and `libs/aion-chat-ui/README.md` are package pages: PyPI and npm show them to people who have not
installed anything yet. They are public documentation, so they are a contract with agent developers, the people who
connect an agent or a client to Aion. A sentence about how the SDK works inside binds us to that implementation,
turns wrong unnoticed when the implementation changes, and publishes what is not meant for the outside. A package
page is also frozen with each release: a wrong sentence stays on PyPI and npm until the next version.

"Public documentation" in the `AGENTS.md` of `aion-docs-mintlify` is the rule this skill applies to these two files.
Read it before the first edit. Where the two disagree, that `AGENTS.md` wins.

## Scope

Exactly two files: `README.md` and `libs/aion-chat-ui/README.md`.

Subpackage READMEs (`src/aion/**/README.md`), `docs/development/`, the other Markdown files of `libs/aion-chat-ui`
and docstrings describe internals on purpose. They follow this repository's `AGENTS.md`; do not cut them with this
skill.

## The test

> If the next version changed this, would an agent developer have to change their code or configuration?
> If not, it is internal and stays off the page.

Apply it to every sentence, table cell and code comment you add or change. A person at a terminal is a reader too:
the commands they type, the scripts that call `aio`, and what a command prints for them are their code.

## External: it may be on the page

- What to install: the package, its extras, the Python and Node.js versions it runs on.
- What to call or run: commands, options, public imports and their arguments.
- What to configure, with its default: `aion.yaml` fields, environment variables a reader sets.
- What comes back: output, exit codes, states and events.
- Errors, and what to do about each one.
- What the reader's own code must do: return the graph uncompiled, read the reply from standard output.
- Limits the reader's code must respect.

## Internal: leave it out

- Tables, the event journal, polling, caches, queues, thread pools and their sizes.
- Retry and restart schedules, intervals, connections and sessions the SDK keeps open.
- Internal headers, log lines and warnings.
- Private classes and attributes, which module, library or library mode does the work, how the `aion.*` subpackages
  and the two packages build on each other.
- How the packages are built, bundled, tested and released.

A fact about internals stays only when the reader needs it to act: that some `aion` commands run a Node.js client
stays, because it tells the reader when to install Node.js; how that client is bundled does not.

## Observable is not enough

A reader can measure an interval or count retries. That does not make it a contract. A number stays only as:

- a setting (`AION_SHUTDOWN_TIMEOUT`);
- the default of a setting (`25`);
- a limit the reader's code must respect, a supported version included (Python 3.12, Node.js 22).

Any other number goes. Say what the reader sees without it ("a few times", "in time"), or delete the sentence.

## What a package page is for

A package page takes a reader from "what is this" to a first run, then hands over to docs.aion.to. In this order:

1. **What the package is.** One short paragraph in terms of what the reader gets. No claims ("powerful", "seamless",
   "for free"): name the thing instead.
2. **How to install it.** Supported versions, the install command, the extras and what each is for.
3. **The smallest example that runs.** One complete path from an empty directory to a result the reader can see,
   with that result stated. Other frameworks and deployment targets are links.
4. **Where to go next.** Links to the docs.aion.to pages that own the detail, then changelog, contributing, license.

It may also carry:

- badges for the version, the supported runtimes, the docs and the license;
- a short index of the package's surface, one line each and linked to its docs page: the commands of `aio`, the
  extras of `aionto-sdk`;
- for a command-line tool, one short example per main use, because the page is where people learn what it does;
- what a first run fails without: an account, a sign-in, credentials.

It does not carry these, even when they are true and external. Link to the page that owns them:

- reference: complete lists of options, fields, environment variables, exit codes or error codes;
- a guide to one feature among many, or a second example of something the first one showed;
- history: "now", "previously", "no longer", "new in". Changes between versions go in `CHANGELOG.md`;
- maintainer matters, beyond one link to the development guide under "Contributing".

When a section grows past what a first run needs, the detail belongs on docs.aion.to (a change in
`aion-docs-mintlify`, through that repository's skills) and the README keeps a link.

## Whose text it is

The cuts and rewrites of this skill apply to your own text and to the text of whoever asked for the change, usually
the `git config user.name` of the checkout. Text by another author is kept:

- it stays word for word, even where this skill would cut it or say it differently;
- a block of it may move to where the order of the page wants it, and a name in it may become a link;
- its wording changes only where a statement is untrue, and then to the shortest true one.

Its author knows why a sentence is there, and a request to tidy a page is not a request to rewrite what someone else
wrote on it. When such text fails the test, or its example does not run as written, leave it unchanged and say so in
the pull request description, so its author or the requester decides.

## This repository's rules for the two files

- Keep them short (`AGENTS.md`, "Documentation ownership").
- Use absolute links: PyPI and npm do not resolve relative ones. Repository files are
  `https://github.com/Terminal-Research/aion-python-sdk/blob/main/...`, docs are `https://docs.aion.to/...`. Check
  that each link you add or change opens.
- Examples run as written: real import paths, public attributes only. Run every command and code block you add or
  change, in an empty directory with the package installed the way the README says.
- Describe the release the file ships with, checked against its code, not against other pages.
- State a fact once. What docs.aion.to or the other README already says gets a link, not a copy.
- A README edit goes in the same pull request as the code change that causes it. It gets a `CHANGELOG.md` line only
  when it corrects something a reader relied on.

## Procedure

1. **Before editing**, read the whole file: a package page is short enough, and a new sentence often repeats or
   contradicts one already there.
2. **Before cutting or rewriting** existing lines, check who wrote them, on the branch the change starts from:

   ```bash
   git blame -w -M -C <base branch> -- README.md libs/aion-chat-ui/README.md
   ```

   Lines by another author follow "Whose text it is": keep them, move them at most, and note what fails the test.
3. **While writing**, keep the test in mind. When a fact seems useful but fails it, ask what the reader does with it
   and write that instead.
4. **Before each commit**, go through the staged diff of both files sentence by sentence. For each added or changed
   sentence, name the External item it serves and the job of the page it does (what it is, install, first run,
   where next). If it has neither, cut it, or move it to docs.aion.to and link. Check every number against
   "Observable is not enough". Fix the neighbours of a cut so nothing dangles. A search can point at candidates, but
   every hit needs the test, not a reflex:

   ```bash
   git diff --cached -U0 -- README.md libs/aion-chat-ui/README.md | grep '^+' | grep -inE \
     'journal|poll|cache|queue|thread|retr(y|ies)|backoff|interval|seconds?|logs?|logged|header|a2a-sdk|Aion-[A-Z]|bundl'
   ```

5. **In the pull request description**, add a table with one row per sentence you weighed: every sentence removed or
   rewritten, and every kept sentence that holds a number or names a mechanism. Say which blocks of another author
   moved and where, and list what of theirs fails the test. Rows look like this:

   | File | Sentence | Kept or removed | Reason under the test |
   | --- | --- | --- | --- |
   | `README.md` | "Node.js 22+ - only for `aion chat`…, which run the bundled terminal client" | Kept | A supported version, and when the reader needs it |
   | `libs/aion-chat-ui/README.md` | "The history keeps the latest 500 entries." | Rewritten: "…keeps your latest entries." | A number that is not a setting; `AION_CHAT_HISTORY=0` is the setting |
