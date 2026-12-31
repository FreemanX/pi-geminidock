/**
 * Acceptance harness for the GeminiDock pi extension (Phase 2).
 *
 * Loads `extensions/index.ts` through pi's own jiti, captures the registered tool,
 * and calls its `execute()` directly with a fake `pi-gemini` on PATH. This proves
 * the mapping, the `onUpdate` stream, and process-group abort without a model, a
 * live Gemini dispatch, or Accessibility.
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
const registered = { tools: [], commands: [], events: [] };
const sent = [];
const sentOptions = [];
const notices = [];
const pi = {
	registerTool: (tool) => registered.tools.push(tool),
	registerCommand: (name, options) => registered.commands.push({ name, options }),
	on: (event) => registered.events.push(event),
	sendUserMessage: (text, options) => {
		sent.push(text);
		sentOptions.push(options);
	},
};
extension.default(pi);

const failures = [];
function check(name, condition, detail = "") {
	const status = condition ? "PASS" : "FAIL";
	console.log(`  [${status}] ${name}${detail ? ` - ${detail}` : ""}`);
	if (!condition) failures.push(name);
}

function tempDir() {
	return fs.mkdtempSync(path.join(os.tmpdir(), "gemini-ext-harness-"));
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
	"exactly the seven parameters from the design",
	JSON.stringify(Object.keys(gemini?.parameters.properties ?? {}).sort()) ===
		JSON.stringify(["chat", "deliverable", "edits", "model", "new_chat", "paths", "task"]),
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

function makeCtx(cwd) {
	return { cwd, sessionManager: { getSessionId: () => "session-1" } };
}

/** Run the tool with a fake CLI mode and return { result, updates, argv }. */
async function runTool({ mode, params, cwd, signal, env = {}, sleep }) {
	process.env.FAKE_MODE = mode;
	for (const [key, value] of Object.entries(env)) process.env[key] = value;
	if (sleep !== undefined) process.env.FAKE_SLEEP = String(sleep);

	const updates = [];
	const result = await gemini.execute(
		"toolcall-1",
		params,
		signal,
		(partial) => updates.push(partial),
		makeCtx(cwd),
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
	const deadline = Date.now() + 5000;
	while (Date.now() < deadline && !(fs.existsSync(parentPidFile) && fs.existsSync(childPidFile))) {
		await new Promise((resolve) => setTimeout(resolve, 25));
	}
	const parentPid = Number(fs.readFileSync(parentPidFile, "utf8").trim());
	const childPid = Number(fs.readFileSync(childPidFile, "utf8").trim());
	check("fake CLI started with a child", parentPid > 0 && childPid > 0, `parent=${parentPid} child=${childPid}`);

	controller.abort();
	const result = await pending;

	check("aborted result is an error", result.isError === true);
	check("aborted text says cancelled", result.content[0]?.text?.includes("cancelled"), result.content[0]?.text);

	// The group SIGKILL may need a moment to be reaped.
	let parentAlive = true;
	let childAlive = true;
	for (let i = 0; i < 40 && (parentAlive || childAlive); i++) {
		parentAlive = processAlive(parentPid);
		childAlive = processAlive(childPid);
		if (parentAlive || childAlive) await new Promise((resolve) => setTimeout(resolve, 25));
	}
	check("CLI parent process is gone", !parentAlive, `pid=${parentPid}`);
	check("CLI child process is gone", !childAlive, `pid=${childPid}`);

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

await scenarioMap();
await scenarioError();
await scenarioProgress();
await scenarioAbort();
await scenarioFailures();
await scenarioSkillDrift();

console.log(`\n${failures.length === 0 ? "ALL PASS" : `${failures.length} FAILURE(S)`}: ${failures.join(", ")}`);
process.exit(failures.length === 0 ? 0 : 1);
