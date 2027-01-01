/**
 * Acceptance harness for the GeminiDock pi extension (Phase 2).
 *
 * Loads `extensions/index.ts` through pi's own jiti, captures the registered tool,
 * and calls its `execute()` directly with a fake `pi-gemini` on PATH. This proves
 * the mapping, the `onUpdate` stream, process-group abort, non-blocking background
 * dispatch, skill drift guard, and skill YAML frontmatter without a model, a live
 * Gemini dispatch, or Accessibility.
 *
 * Run:  node pi-subagent/tests/test_extension_harness.mjs
 */
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const extensionPath = path.join(here, "..", "extensions", "index.ts");
const fakeDir = path.join(here, "fake-bin");

// Shadow the real `pi-gemini` with the fake for every spawned CLI.
process.env.PATH = `${fakeDir}${path.delimiter}${process.env.PATH ?? ""}`;

/** Locate pi's node_modules so the extension's host imports resolve as they do at runtime. */
function findPiNodeModules() {
	if (process.env.PI_NODE_MODULES) return process.env.PI_NODE_MODULES;

	// Managed install: ~/.pi/agent/install/current-version names the release.
	const agentDir = process.env.PI_CODING_AGENT_DIR || path.join(os.homedir(), ".pi", "agent");
	const currentFile = path.join(agentDir, "install", "current-version");
	if (fs.existsSync(currentFile)) {
		const version = fs.readFileSync(currentFile, "utf8").trim();
		const managed = path.join(agentDir, "install", "releases", version, "node_modules");
		if (fs.existsSync(path.join(managed, "jiti", "lib", "jiti.mjs"))) return managed;
	}

	// Fallback: walk up from the real `pi` entry point.
	const piBin = execFileSync("which", ["pi"], { encoding: "utf8" }).trim();
	let dir = path.dirname(fs.realpathSync(piBin));
	while (dir !== path.dirname(dir)) {
		if (fs.existsSync(path.join(dir, "jiti", "lib", "jiti.mjs"))) return dir;
		dir = path.dirname(dir);
	}
	throw new Error("could not find pi's node_modules; set PI_NODE_MODULES");
}

const piModules = findPiNodeModules();
const { createJiti } = await import(path.join(piModules, "jiti", "lib", "jiti.mjs"));
const jiti = createJiti(import.meta.url, {
	alias: {
		"@earendil-works/pi-coding-agent": path.join(piModules, "@earendil-works/pi-coding-agent/dist/index.js"),
		"@earendil-works/pi-agent-core": path.join(piModules, "@earendil-works/pi-agent-core/dist/index.js"),
		typebox: path.join(piModules, "typebox", "build", "index.mjs"),
	},
});

const extension = await jiti.import(extensionPath);

function createMockPi() {
	const registered = { tools: [], commands: [], events: [] };
	const eventHandlers = new Map();
	const sent = [];
	const sentOptions = [];
	const sentMessages = [];
	const notices = [];
	const pi = {
		registerTool: (tool) => registered.tools.push(tool),
		registerCommand: (name, options) => registered.commands.push({ name, options }),
		on: (event, handler) => {
			registered.events.push(event);
			if (!eventHandlers.has(event)) eventHandlers.set(event, []);
			eventHandlers.get(event).push(handler);
		},
		sendUserMessage: (text, options) => {
			sent.push(text);
			sentOptions.push(options);
		},
		sendMessage: (message, options) => {
			sentMessages.push({ message, options });
		},
	};
	return { pi, registered, eventHandlers, sent, sentOptions, sentMessages, notices };
}

const mainHost = createMockPi();
extension.default(mainHost.pi);
const { registered, sent, sentOptions, sentMessages, notices } = mainHost;

const failures = [];
function check(name, condition, detail = "") {
	const status = condition ? "PASS" : "FAIL";
	console.log(`  [${status}] ${name}${detail ? ` - ${detail}` : ""}`);
	if (!condition) failures.push(name);
}

function tempDir() {
	return fs.mkdtempSync(path.join(os.tmpdir(), "gemini-ext-harness-"));
}

async function waitFor(predicate, timeoutMs = 4000, pollMs = 20) {
	const deadline = Date.now() + timeoutMs;
	while (Date.now() < deadline) {
		if (predicate()) return true;
		await new Promise((resolve) => setTimeout(resolve, pollMs));
	}
	return predicate();
}

const gemini = registered.tools.find((tool) => tool.name === "gemini");
const command = registered.commands.find((entry) => entry.name === "gemini");

console.log("Registered:");
console.log(`  tools:    ${registered.tools.map((t) => `${t.name}(exposure=${t.exposure})`).join(", ")}`);
console.log(`  commands: ${registered.commands.map((c) => c.name).join(", ")}`);
console.log(`  events:   ${registered.events.join(", ")}`);

console.log("\nSchema and registration:");
check("gemini tool registered", Boolean(gemini));
check("exposure is direct", gemini?.exposure === "direct", String(gemini?.exposure));
check(
	"exactly the eight parameters from the design",
	JSON.stringify(Object.keys(gemini?.parameters.properties ?? {}).sort()) ===
		JSON.stringify(["background", "chat", "deliverable", "edits", "model", "new_chat", "paths", "task"]),
	Object.keys(gemini?.parameters.properties ?? {}).join(","),
);
check("task is required", JSON.stringify(gemini?.parameters.required ?? []) === JSON.stringify(["task"]));
check("no promptGuidelines", gemini?.promptGuidelines === undefined);
check("no promptSnippet", gemini?.promptSnippet === undefined);
check(
	"description carries a purpose clause, not only args",
	typeof gemini?.description === "string" && /delegate/i.test(gemini.description),
);
check("/gemini command registered", Boolean(command));

console.log("\n/gemini command behaviour:");
if (command) {
	const commandCtx = { ui: { notify: (message) => notices.push(message) } };
	await command.options.handler("", commandCtx);
	check("empty args show usage", notices.length === 1 && /Usage/.test(notices[0]), notices.join("|"));
	await command.options.handler("research the pi extension API", commandCtx);
	check("args are forwarded to a user turn", sent.length === 1 && sent[0].includes("research the pi extension API"), sent[0]);
	check("the forwarded turn names the gemini tool", sent[0].includes("gemini tool"), sent[0]);
	check("the forwarded turn loads the skill first", sent[0].startsWith("/skill:gemini "), sent[0]);
	check("the skill command is expanded", sentOptions[0]?.expandPromptTemplates === true, JSON.stringify(sentOptions[0]));
}

const teamCommand = registered.commands.find((entry) => entry.name === "gemini-team");
check("/gemini-team command registered", Boolean(teamCommand));

console.log("\n/gemini-team command behaviour:");
if (teamCommand) {
	const commandCtx = { ui: { notify: (message) => notices.push(message) } };
	notices.length = 0;
	sent.length = 0;
	sentOptions.length = 0;
	await teamCommand.options.handler("", commandCtx);
	check("empty args show usage", notices.length === 1 && /Usage/.test(notices[0]), notices.join("|"));
	await teamCommand.options.handler("build the feature", commandCtx);
	check("args are forwarded to a user turn", sent.length === 1 && sent[0].includes("build the feature"), sent[0]);
	check("the forwarded turn loads the team skill", sent[0].startsWith("/skill:gemini-team "), sent[0]);
	check("the forwarded turn states the user asked for the team", sent[0].includes("deliberately invoked /gemini-team"), sent[0]);
	check("the forwarded turn says not to do the work itself", sent[0].includes("instead of doing the work yourself"), sent[0]);
	check("the team skill command is expanded", sentOptions[0]?.expandPromptTemplates === true, JSON.stringify(sentOptions[0]));
}

function makeCtx(cwd, sessionIdOrGetter = "session-1") {
	const getSessionId =
		typeof sessionIdOrGetter === "function" ? sessionIdOrGetter : () => sessionIdOrGetter;
	return { cwd, sessionManager: { getSessionId } };
}

/** Run the tool with a fake CLI mode and return { result, updates, argv }. */
async function runTool({ mode, params, cwd, signal, env = {}, sleep, tool = gemini, ctx }) {
	process.env.FAKE_MODE = mode;
	for (const [key, value] of Object.entries(env)) process.env[key] = value;
	if (sleep !== undefined) process.env.FAKE_SLEEP = String(sleep);

	const updates = [];
	const result = await tool.execute(
		"toolcall-1",
		params,
		signal,
		(partial) => updates.push(partial),
		ctx ?? makeCtx(cwd),
	);
	const argvLog = process.env.FAKE_ARGV_LOG;
	const argv = argvLog && fs.existsSync(argvLog) ? fs.readFileSync(argvLog, "utf8").trim() : "";
	return { result, updates, argv };
}

async function scenarioMap() {
	console.log("\n1. Mapping a `done` Outcome and the immediate onUpdate:");
	const dir = tempDir();
	const argvLog = path.join(dir, "argv.log");
	const { result, updates, argv } = await runTool({
		mode: "done",
		params: {
			task: "Summarise the README",
			deliverable: "A one-page summary",
			paths: ["README.md", "docs"],
			model: "default",
		},
		cwd: dir,
		env: { FAKE_ARGV_LOG: argvLog, FAKE_RESULT_PATH: path.join(dir, "result.md") },
	});

	check("result is not an error", result.isError !== true);
	check("status is done in details", result.details?.status === "done", String(result.details?.status));
	check("text names the status", result.content[0]?.text?.startsWith("gemini: done"), result.content[0]?.text?.split("\n")[0]);
	check("text carries the CLI message", result.content[0]?.text?.includes("task finished"));
	check("text carries result.md content", result.content[0]?.text?.includes("All good."));
	check("text carries the result path", result.content[0]?.text?.includes(path.join(dir, "result.md")));
	check("onUpdate streamed", updates.length >= 1, `${updates.length} update(s)`);
	check(
		"first update is the dispatch phase",
		updates[0]?.details?.phase === "dispatching",
		String(updates[0]?.details?.phase),
	);

	check("argv uses run --json", /^run\b/.test(argv) && argv.includes("--json"), argv);
	check("argv passes --dir <cwd>", argv.includes(`--dir ${dir}`), argv);
	check("argv passes the task", argv.includes("--task Summarise the README"), argv);
	check("argv passes the deliverable", argv.includes("--deliverable A one-page summary"), argv);
	check("argv repeats --path", argv.includes("--path README.md") && argv.includes("--path docs"), argv);
	check("model=default omits --model", !argv.includes("--model"), argv);
	check("argv passes the pi session id", argv.includes("--session-id session-1"), argv);
	check("no new_chat means no --new-chat flag", !argv.includes("--new-chat"), argv);
	check("text names the chat and that it is new", result.content[0]?.text?.includes("chat c-1 (new chat for this session)"), result.content[0]?.text);

	// chat and edits reach the CLI.
	const named = await runTool({
		mode: "done",
		params: { task: "Continue the plan", chat: "sidebar.conversation.c_42", edits: true },
		cwd: dir,
		env: { FAKE_ARGV_LOG: argvLog },
	});
	check("chat is passed as --chat", named.argv.includes("--chat sidebar.conversation.c_42"), named.argv);
	check("edits is passed as --edits", named.argv.includes("--edits"), named.argv);

	// new_chat=true asks the CLI for a fresh chat.
	const second = await runTool({
		mode: "done",
		params: { task: "Another task", new_chat: true },
		cwd: dir,
		env: { FAKE_ARGV_LOG: argvLog },
	});
	check("new_chat=true passes --new-chat", second.argv.includes("--new-chat"), second.argv);
	check("new_chat still passes the session id", second.argv.includes("--session-id session-1"), second.argv);
}

async function scenarioError() {
	console.log("\n2. Mapping an `error` Outcome:");
	const dir = tempDir();
	const { result } = await runTool({
		mode: "error",
		params: { task: "will fail", model: "Neon" },
		cwd: dir,
		env: { FAKE_ARGV_LOG: path.join(dir, "argv.log") },
	});
	check("result is an error", result.isError === true);
	check("text names the error status", result.content[0]?.text?.includes("gemini: error"));
	check("text carries the CLI message", result.content[0]?.text?.includes("session error"));
	check("retryable is surfaced", result.content[0]?.text?.includes("retryable: yes"));
	check("details keep retryable", result.details?.retryable === true);
}

async function scenarioProgress() {
	console.log("\n3. Streaming periodic progress on a slow call:");
	const dir = tempDir();
	const { result, updates } = await runTool({
		mode: "slow",
		sleep: 4,
		params: { task: "slow task" },
		cwd: dir,
		env: { FAKE_ARGV_LOG: path.join(dir, "argv.log") },
	});
	check("slow call still maps to done", result.details?.status === "done");
	check("more than one update streamed", updates.length >= 2, `${updates.length} update(s)`);
	check(
		"a running-phase update was streamed",
		updates.some((u) => u.details?.phase === "running"),
		updates.map((u) => u.details?.phase).join(","),
	);
	check(
		"elapsed time advances",
		updates.some((u) => typeof u.details?.elapsedMs === "number" && u.details.elapsedMs > 0),
	);
	check(
		"a CLI stderr progress line reaches onUpdate",
		updates.some((u) => (u.content?.[0]?.text ?? "").includes("needs attention")),
		updates.map((u) => u.content?.[0]?.text ?? "").join(" | "),
	);
}

function processAlive(pid) {
	try {
		process.kill(pid, 0);
		return true;
	} catch {
		return false;
	}
}

async function scenarioAbort() {
	console.log("\n4. Abort kills the CLI's process group:");
	const dir = tempDir();
	const pidFile = path.join(dir, "fake.pid");
	const sigLog = path.join(dir, "sig.log");
	const controller = new AbortController();

	process.env.FAKE_MODE = "trap";
	process.env.FAKE_PID_FILE = pidFile;
	process.env.FAKE_SIG_LOG = sigLog;

	const updates = [];
	const pending = gemini.execute("toolcall-abort", { task: "long task" }, controller.signal, (partial) => updates.push(partial), makeCtx(dir));

	// Wait for the fake to publish its own and its child's PID.
	const parentPidFile = `${pidFile}.parent`;
	const childPidFile = `${pidFile}.child`;
	await waitFor(() => fs.existsSync(parentPidFile) && fs.existsSync(childPidFile), 5000, 25);
	const parentPid = Number(fs.readFileSync(parentPidFile, "utf8").trim());
	const childPid = Number(fs.readFileSync(childPidFile, "utf8").trim());
	check("fake CLI started with a child", parentPid > 0 && childPid > 0, `parent=${parentPid} child=${childPid}`);

	controller.abort();
	const result = await pending;

	check("aborted result is an error", result.isError === true);
	check("aborted text says cancelled", result.content[0]?.text?.includes("cancelled"), result.content[0]?.text);

	// The group SIGKILL may need a moment to be reaped.
	await waitFor(() => !processAlive(parentPid) && !processAlive(childPid), 3000, 25);
	check("CLI parent process is gone", !processAlive(parentPid), `pid=${parentPid}`);
	check("CLI child process is gone", !processAlive(childPid), `pid=${childPid}`);

	const sigLogText = fs.existsSync(sigLog) ? fs.readFileSync(sigLog, "utf8") : "";
	check("SIGTERM was trapped, so SIGKILL did the cleanup", sigLogText.includes("term-parent"), sigLogText.trim() || "(no trap log)");
}

async function scenarioFailures() {
	console.log("\n5. CLI failure paths:");
	const dir = tempDir();

	// Spawn error: no pi-gemini on PATH.
	const savedPath = process.env.PATH;
	process.env.PATH = "/usr/bin:/bin";
	const spawnFailure = await gemini.execute("toolcall-nocli", { task: "x" }, undefined, undefined, makeCtx(dir));
	process.env.PATH = savedPath;
	check("missing CLI is an error", spawnFailure.isError === true);
	check("missing CLI text names the binary", spawnFailure.content[0]?.text?.includes("pi-gemini"), spawnFailure.content[0]?.text);

	// No JSON on stdout.
	const garbage = await runTool({
		mode: "garbage",
		params: { task: "x" },
		cwd: dir,
		env: { FAKE_ARGV_LOG: path.join(dir, "argv.log") },
	});
	check("non-JSON stdout is an error", garbage.result.isError === true);
	check("non-JSON text explains the missing outcome", garbage.result.content[0]?.text?.includes("No JSON outcome"), garbage.result.content[0]?.text);
}

async function scenarioSkillDrift() {
	console.log("\n6. Skill drift guard (the skill must not invent tool arguments):");
	const skillPath = path.join(here, "..", "skills", "gemini", "SKILL.md");
	check("the skill exists", fs.existsSync(skillPath), skillPath);
	if (!fs.existsSync(skillPath)) return;
	const skill = fs.readFileSync(skillPath, "utf8");

	// Every schema parameter must be documented by the skill in backticks.
	for (const name of Object.keys(gemini.parameters.properties)) {
		const re = new RegExp("`" + name + "(?:[:`\\s])");
		check(`the skill names the ${name} parameter`, re.test(skill));
	}

	// The skill must not name an argument the schema lacks. A backticked lowercase
	// identifier (hyphens included) is the shape a parameter is written in, so anything
	// outside the schema and the known non-parameter terms is a drift signal.
	const known = new Set([
		...Object.keys(gemini.parameters.properties),
		"gemini",
		"gemini-app-run",
		"gemini-ax-helper",
		"prepare-pool",
		"codemode",
		"gh",
		"ssh",
		"curl",
	]);
	const mentioned = [...new Set([...skill.matchAll(/`([a-z][a-z0-9_-]*)`/g)].map((match) => match[1]))];
	const unknown = mentioned.filter((name) => !known.has(name));
	check("the skill names no argument outside the schema", unknown.length === 0, unknown.join(","));
}

/**
 * Zero-dependency YAML frontmatter validator for SKILL.md files.
 *
 * Enforces: opening and closing `---`, block-scalar indentation tracking,
 * indented `- ` sequence items, balanced quoted/flow scalars, no unquoted
 * colon-whitespace / trailing-colon in plain scalars, and non-empty top-level
 * `name` and `description`.
 */
function parseFrontmatter(markdown) {
	const lines = markdown.split(/\r?\n/);
	if (lines.length === 0 || !/^---\s*$/.test(lines[0])) {
		return { ok: false, error: "missing opening --- delimiter" };
	}
	let closeIndex = -1;
	for (let i = 1; i < lines.length; i++) {
		if (/^---\s*$/.test(lines[i])) {
			closeIndex = i;
			break;
		}
	}
	if (closeIndex === -1) {
		return { ok: false, error: "missing closing --- delimiter" };
	}

	const fields = {};
	let inBlockScalar = false;
	let blockIndent = 0;
	let blockKey = "";
	let blockLines = [];

	const flushBlock = () => {
		if (inBlockScalar && blockKey && blockIndent === 0) {
			fields[blockKey] = blockLines.join("\n").trim();
		}
		inBlockScalar = false;
		blockIndent = 0;
		blockKey = "";
		blockLines = [];
	};

	const validateScalar = (rawValue, lineNo) => {
		const value = rawValue.trim();
		if (!value) return { ok: true, parsed: "" };

		if (value.startsWith('"')) {
			let escaped = false;
			let closedAt = -1;
			for (let i = 1; i < value.length; i++) {
				const ch = value[i];
				if (escaped) {
					escaped = false;
					continue;
				}
				if (ch === "\\") {
					escaped = true;
					continue;
				}
				if (ch === '"') {
					closedAt = i;
					break;
				}
			}
			if (closedAt === -1) return { ok: false, error: `line ${lineNo}: unclosed double quote` };
			const trailing = value.slice(closedAt + 1).trim();
			if (trailing && !trailing.startsWith("#")) {
				return { ok: false, error: `line ${lineNo}: stray trailing text after double quote` };
			}
			return { ok: true, parsed: value.slice(1, closedAt) };
		}

		if (value.startsWith("'")) {
			let closedAt = -1;
			for (let i = 1; i < value.length; i++) {
				if (value[i] === "'") {
					if (value[i + 1] === "'") {
						i++;
						continue;
					}
					closedAt = i;
					break;
				}
			}
			if (closedAt === -1) return { ok: false, error: `line ${lineNo}: unclosed single quote` };
			const trailing = value.slice(closedAt + 1).trim();
			if (trailing && !trailing.startsWith("#")) {
				return { ok: false, error: `line ${lineNo}: stray trailing text after single quote` };
			}
			return { ok: true, parsed: value.slice(1, closedAt).replace(/''/g, "'") };
		}

		if (value.startsWith("[") || value.startsWith("{")) {
			const open = value[0];
			const close = open === "[" ? "]" : "}";
			let depth = 0;
			for (let i = 0; i < value.length; i++) {
				if (value[i] === open) depth++;
				else if (value[i] === close) depth--;
				if (depth < 0) return { ok: false, error: `line ${lineNo}: unbalanced flow collection` };
			}
			if (depth !== 0) return { ok: false, error: `line ${lineNo}: unclosed flow collection` };
			return { ok: true, parsed: value };
		}

		if (/:\s|:$/.test(value)) {
			return { ok: false, error: `line ${lineNo}: unquoted colon in plain scalar` };
		}
		return { ok: true, parsed: value };
	};

	for (let i = 1; i < closeIndex; i++) {
		const line = lines[i];
		const lineNo = i + 1;

		if (inBlockScalar) {
			if (/^\s*$/.test(line)) {
				blockLines.push("");
				continue;
			}
			const indent = line.match(/^ */)[0].length;
			if (indent > blockIndent) {
				blockLines.push(line.slice(blockIndent + 1));
				continue;
			}
			flushBlock();
		}

		if (/^\s*$/.test(line) || /^\s*#/.test(line)) continue;

		const seqMatch = line.match(/^\s*-\s+(.*)$/);
		if (seqMatch) {
			const checkSeq = validateScalar(seqMatch[1], lineNo);
			if (!checkSeq.ok) return checkSeq;
			continue;
		}

		const mapMatch = line.match(/^( *)([A-Za-z0-9_-]+)\s*:(.*)$/);
		if (!mapMatch) {
			return { ok: false, error: `line ${lineNo}: expected key: value mapping` };
		}
		const indent = mapMatch[1].length;
		const key = mapMatch[2];
		const rawVal = mapMatch[3].trim();

		if (/^[|>][+-]?$/.test(rawVal)) {
			inBlockScalar = true;
			blockIndent = indent;
			blockKey = key;
			blockLines = [];
			continue;
		}

		const scalar = validateScalar(rawVal, lineNo);
		if (!scalar.ok) return scalar;
		if (indent === 0) fields[key] = scalar.parsed;
	}
	flushBlock();

	if (typeof fields.name !== "string" || !fields.name.trim()) {
		return { ok: false, error: "missing or empty top-level name" };
	}
	if (typeof fields.description !== "string" || !fields.description.trim()) {
		return { ok: false, error: "missing or empty top-level description" };
	}
	return { ok: true, fields };
}

function scenarioSkillFrontmatter() {
	console.log("\n7. Skill YAML frontmatter validation:");
	const geminiSkillPath = path.join(here, "..", "skills", "gemini", "SKILL.md");
	const teamSkillPath = path.join(here, "..", "skills", "gemini-team", "SKILL.md");

	const geminiRes = parseFrontmatter(fs.readFileSync(geminiSkillPath, "utf8"));
	check("gemini SKILL.md frontmatter parses cleanly", geminiRes.ok === true, geminiRes.error ?? "");
	check("gemini SKILL.md name is gemini", geminiRes.fields?.name === "gemini", String(geminiRes.fields?.name));
	check("gemini SKILL.md has non-empty description", Boolean(geminiRes.fields?.description?.trim()));

	const teamRes = parseFrontmatter(fs.readFileSync(teamSkillPath, "utf8"));
	check("gemini-team SKILL.md frontmatter parses cleanly", teamRes.ok === true, teamRes.error ?? "");
	check("gemini-team SKILL.md name is gemini-team", teamRes.fields?.name === "gemini-team", String(teamRes.fields?.name));
	check("gemini-team SKILL.md has non-empty description", Boolean(teamRes.fields?.description?.trim()));

	// The four role prompt files sit beside the team skill, one per role.
	for (const role of ["consultant", "executor", "challenger", "verifier"]) {
		const rolePath = path.join(here, "..", "skills", "gemini-team", "roles", `${role}.md`);
		const text = fs.existsSync(rolePath) ? fs.readFileSync(rolePath, "utf8").trim() : "";
		check(`gemini-team ships roles/${role}.md`, text.length > 0, rolePath);
	}

	// Finding 2 regression: unquoted colon-space in description fails; quoted form passes.
	const unquotedBad = "---\nname: gemini\ndescription: Use when a task can run unattended (with edits: true).\n---\n";
	const quotedGood = '---\nname: gemini\ndescription: "Use when a task can run unattended (with edits: true)."\n---\n';
	check("unquoted (with edits: true) in description fails", parseFrontmatter(unquotedBad).ok === false);
	check("quoted (with edits: true) in description passes", parseFrontmatter(quotedGood).ok === true);

	// Block scalar and YAML sequence support.
	const blockAndSeq =
		"---\nname: demo\ndescription: >-\n  Allows colons: inside block scalars\n  across lines.\ntags:\n  - alpha\n  - beta\n---\n";
	check("block scalar and sequence items parse cleanly", parseFrontmatter(blockAndSeq).ok === true);

	// Negative sanity checks.
	check("missing name fails", parseFrontmatter("---\ndescription: ok\n---\n").ok === false);
	check("missing description fails", parseFrontmatter("---\nname: ok\n---\n").ok === false);
	check("missing closing --- fails", parseFrontmatter("---\nname: ok\ndescription: ok\n").ok === false);
}

async function scenarioBackground() {
	console.log("\n8. Non-blocking background dispatch:");
	const savedWaitMs = process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS;
	const dir = tempDir();

	try {
		// 8.1, 8.2, 8.3: Immediate return with taskId/convId, onUpdate stops, follow-up arrives.
		sentMessages.length = 0;
		process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = "5000";
		const t0 = Date.now();
		const bgRun = await runTool({
			mode: "bg-slow",
			sleep: 0.4,
			params: { task: "run in background", background: true },
			cwd: dir,
			env: { FAKE_ARGV_LOG: path.join(dir, "argv-bg1.log"), FAKE_RESULT_PATH: path.join(dir, "bg-result.md") },
		});
		const elapsed = Date.now() - t0;
		const updatesAtReturn = bgRun.updates.length;

		check("background returns immediately (< 500ms)", elapsed < 500, `${elapsed}ms`);
		check("background result is not an error", bgRun.result.isError !== true);
		check("background details.status is running", bgRun.result.details?.status === "running", String(bgRun.result.details?.status));
		check("background details.background is true", bgRun.result.details?.background === true);
		check("background details carry taskId and convId", bgRun.result.details?.taskId === "t-bg-1" && bgRun.result.details?.convId === "c-bg-1", JSON.stringify(bgRun.result.details));
		check("background text names task and chat ids", bgRun.result.content[0]?.text?.includes("task t-bg-1, chat c-bg-1"), bgRun.result.content[0]?.text);

		const gotFollowUp = await waitFor(() => sentMessages.length >= 1, 3000);
		check("follow-up arrives via pi.sendMessage", gotFollowUp);
		check("onUpdate stopped at handoff", bgRun.updates.length === updatesAtReturn, `${updatesAtReturn} -> ${bgRun.updates.length}`);
		const msg1 = sentMessages[0];
		check(
			"follow-up options use deliverAs followUp + triggerTurn true",
			msg1?.options?.deliverAs === "followUp" && msg1?.options?.triggerTurn === true,
			JSON.stringify(msg1?.options),
		);
		check(
			"follow-up payload has customType gemini-result and display true",
			msg1?.message?.customType === "gemini-result" && msg1?.message?.display === true,
			JSON.stringify(msg1?.message),
		);
		check(
			"follow-up content matches blocking outcomeText format",
			Boolean(
				msg1?.message?.content?.startsWith("gemini: done (exit 0)") &&
					msg1?.message?.content?.includes("background done") &&
					msg1?.message?.content?.includes("task t-bg-1, chat c-bg-1 (new chat for this session)") &&
					msg1?.message?.content?.includes("Background done."),
			),
			msg1?.message?.content,
		);

		// 8.4: Turn abort AFTER handoff does not kill background task; follow-up still arrives.
		sentMessages.length = 0;
		const postAbortController = new AbortController();
		const postAbortRun = await runTool({
			mode: "bg-slow",
			sleep: 0.4,
			params: { task: "post-handoff abort", background: true },
			cwd: dir,
			signal: postAbortController.signal,
		});
		check("post-handoff abort run handed off", postAbortRun.result.details?.status === "running");
		postAbortController.abort();
		check("follow-up still arrives after post-handoff abort", await waitFor(() => sentMessages.length >= 1, 3000));

		// 8.5: Fast error before handoff returns inline with zero follow-ups.
		sentMessages.length = 0;
		const fastErr = await runTool({
			mode: "error",
			params: { task: "fast error", background: true },
			cwd: dir,
		});
		await new Promise((resolve) => setTimeout(resolve, 100));
		check("fast error before handoff returns inline error", fastErr.result.isError === true);
		check("fast error sends zero follow-ups", sentMessages.length === 0, `sent=${sentMessages.length}`);

		// 8.6: Session chats (--chat, --session-id) pass through on background: true.
		sentMessages.length = 0;
		const bgChatArgvLog = path.join(dir, "argv-bg-chat.log");
		await runTool({
			mode: "bg-slow",
			sleep: 0.2,
			params: { task: "continue chat in background", chat: "c-pass", background: true },
			cwd: dir,
			env: { FAKE_ARGV_LOG: bgChatArgvLog },
		});
		await waitFor(() => sentMessages.length >= 1, 3000);
		const bgChatArgv = fs.readFileSync(bgChatArgvLog, "utf8").trim();
		check(
			"background passes --chat and --session-id",
			bgChatArgv.includes("--chat c-pass") && bgChatArgv.includes("--session-id session-1"),
			bgChatArgv,
		);

		// 8.7: Probe-timeout handoff omits ids initially, then delivers follow-up with t-2/c-2.
		sentMessages.length = 0;
		process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = "150";
		const probeRun = await runTool({
			mode: "slow",
			sleep: 0.5,
			params: { task: "probe timeout", background: true },
			cwd: dir,
		});
		check(
			"probe-timeout handoff returns running without ids",
			probeRun.result.details?.status === "running" &&
				probeRun.result.details?.taskId === undefined &&
				probeRun.result.details?.convId === undefined,
			JSON.stringify(probeRun.result.details),
		);
		check(
			"probe-timeout text notes dispatch in progress",
			probeRun.result.content[0]?.text?.includes("Dispatch is still in progress"),
			probeRun.result.content[0]?.text,
		);
		const probeFollowUp = await waitFor(() => sentMessages.length >= 1, 3000);
		check(
			"probe-timeout follow-up carries t-2 and c-2",
			probeFollowUp &&
				sentMessages[0]?.message?.details?.taskId === "t-2" &&
				sentMessages[0]?.message?.details?.convId === "c-2",
			JSON.stringify(sentMessages[0]?.message?.details),
		);

		// 8.8: Late error, blocked, and non-JSON after handoff all deliver via pi.sendMessage.
		process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = "5000";
		for (const [mode, expectedStatus, needle] of [
			["bg-error", "error", "late session error"],
			["bg-blocked", "blocked", "waiting for confirmation"],
			["bg-garbage", "error", "No JSON outcome"],
		]) {
			sentMessages.length = 0;
			const lateRun = await runTool({
				mode,
				sleep: 0.25,
				params: { task: `late ${mode}`, background: true },
				cwd: dir,
			});
			check(`${mode} handed off`, lateRun.result.details?.status === "running");
			const delivered = await waitFor(() => sentMessages.length >= 1, 3000);
			check(
				`${mode} delivers follow-up with ${expectedStatus}`,
				delivered &&
					sentMessages[0]?.message?.details?.status === expectedStatus &&
					sentMessages[0]?.message?.content?.includes(needle),
				sentMessages[0]?.message?.content,
			);
		}

		// 8.9: Turn abort BEFORE handoff kills parent + child and delivers zero follow-ups.
		sentMessages.length = 0;
		process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = "5000";
		const preAbortPid = path.join(dir, "pre-abort.pid");
		const preAbortController = new AbortController();
		process.env.FAKE_MODE = "trap";
		process.env.FAKE_PID_FILE = preAbortPid;
		process.env.FAKE_SIG_LOG = path.join(dir, "pre-abort-sig.log");
		const preAbortPending = gemini.execute(
			"toolcall-pre-abort",
			{ task: "pre-handoff abort", background: true },
			preAbortController.signal,
			undefined,
			makeCtx(dir),
		);
		await waitFor(() => fs.existsSync(`${preAbortPid}.parent`) && fs.existsSync(`${preAbortPid}.child`), 5000, 25);
		const preParent = Number(fs.readFileSync(`${preAbortPid}.parent`, "utf8").trim());
		const preChild = Number(fs.readFileSync(`${preAbortPid}.child`, "utf8").trim());
		preAbortController.abort();
		const preAbortRes = await preAbortPending;
		await waitFor(() => !processAlive(preParent) && !processAlive(preChild), 3000, 25);
		await new Promise((resolve) => setTimeout(resolve, 100));
		check("pre-handoff abort returns cancelled error", preAbortRes.isError === true && preAbortRes.content[0]?.text?.includes("cancelled"));
		check("pre-handoff abort kills parent and child", !processAlive(preParent) && !processAlive(preChild));
		check("pre-handoff abort sends zero follow-ups", sentMessages.length === 0, `sent=${sentMessages.length}`);

		// 8.10: Cross-session suppression drops follow-up when session changes in flight.
		sentMessages.length = 0;
		let activeSessionId = "session-origin";
		const crossRun = await runTool({
			mode: "bg-slow",
			sleep: 0.35,
			params: { task: "cross-session", background: true },
			cwd: dir,
			ctx: makeCtx(dir, () => activeSessionId),
		});
		check("cross-session run handed off", crossRun.result.details?.status === "running");
		activeSessionId = "session-other";
		await new Promise((resolve) => setTimeout(resolve, 600));
		check("cross-session switch suppresses follow-up", sentMessages.length === 0, `sent=${sentMessages.length}`);

		// 8.11: session_shutdown isolation on a fresh extension instance.
		const freshHost = createMockPi();
		extension.default(freshHost.pi);
		const freshGemini = freshHost.registered.tools.find((tool) => tool.name === "gemini");
		const shutdownHandlers = freshHost.eventHandlers.get("session_shutdown") ?? [];
		process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = "150";
		const shutPid = path.join(dir, "shutdown.pid");
		process.env.FAKE_MODE = "trap";
		process.env.FAKE_PID_FILE = shutPid;
		process.env.FAKE_SIG_LOG = path.join(dir, "shutdown-sig.log");
		const shutRun = await freshGemini.execute(
			"toolcall-shutdown",
			{ task: "shutdown bg", background: true },
			undefined,
			undefined,
			makeCtx(dir, "session-fresh"),
		);
		check("fresh instance background run handed off", shutRun.details?.status === "running");
		await waitFor(() => fs.existsSync(`${shutPid}.parent`) && fs.existsSync(`${shutPid}.child`), 5000, 25);
		const shutParent = Number(fs.readFileSync(`${shutPid}.parent`, "utf8").trim());
		const shutChild = Number(fs.readFileSync(`${shutPid}.child`, "utf8").trim());
		for (const handler of shutdownHandlers) handler();
		await waitFor(() => !processAlive(shutParent) && !processAlive(shutChild), 3000, 25);
		await new Promise((resolve) => setTimeout(resolve, 100));
		check("session_shutdown kills background parent and child", !processAlive(shutParent) && !processAlive(shutChild));
		check("session_shutdown delivers zero follow-ups", freshHost.sentMessages.length === 0, `sent=${freshHost.sentMessages.length}`);
	} finally {
		if (savedWaitMs === undefined) delete process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS;
		else process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS = savedWaitMs;
	}
}

await scenarioMap();
await scenarioError();
await scenarioProgress();
await scenarioAbort();
await scenarioFailures();
await scenarioSkillDrift();
scenarioSkillFrontmatter();
await scenarioBackground();

console.log(`\n${failures.length === 0 ? "ALL PASS" : `${failures.length} FAILURE(S)`}: ${failures.join(", ")}`);
process.exit(failures.length === 0 ? 0 : 1);
