/**
 * GeminiDock extension for pi: the `gemini` tool and the `/gemini` command.
 *
 * The tool spawns the `pi-gemini` CLI, which prints one JSON `Outcome` on stdout
 * (design section 3.2). The extension maps that outcome to the model-facing tool
 * result and streams elapsed-time progress through `onUpdate`, so a multi-minute
 * dispatch does not look hung (design section 8.2). On abort it terminates the
 * CLI's process group, so a cancelled turn leaves no dispatch running.
 *
 * The discipline that tells the agent when to reach for this tool lives in the
 * `gemini` skill, not in `promptGuidelines` (design section 10). The description
 * below carries only the purpose clause and the arguments.
 */
import { spawn, type ChildProcess } from "node:child_process";
import type { AgentToolResult, AgentToolUpdateCallback } from "@earendil-works/pi-agent-core";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

/** The CLI installed by `install.sh`; resolved through `PATH` so tests can shadow it. */
const CLI_BIN = "pi-gemini";
/** How often elapsed-time progress is streamed while the CLI runs. */
const PROGRESS_INTERVAL_MS = 3000;
/** Grace between SIGTERM and SIGKILL when aborting the CLI's process group. */
const KILL_GRACE_MS = 2000;

/** The `Outcome` fields the CLI's `run --json` prints (design section 3.1). */
interface Outcome {
	status: "done" | "partial" | "blocked" | "running" | "error";
	task_id?: string;
	conv_id?: string;
	result_path?: string | null;
	result?: string;
	exit_code?: number;
	message?: string;
	retryable?: boolean;
	isolation?: unknown;
	chat_action?: string;
}

/** Details kept on the tool result; the same shape is used for partial updates. */
interface GeminiDetails {
	status: string;
	phase?: "dispatching" | "running" | "finished";
	elapsedMs?: number;
	taskId?: string;
	convId?: string;
	resultPath?: string;
	exitCode?: number;
	retryable?: boolean;
}

interface GeminiParams {
	task: string;
	deliverable?: string;
	paths?: string[];
	model?: string;
	new_chat?: boolean;
	chat?: string;
	edits?: boolean;
}

interface CliResult {
	code: number | null;
	stdout: string;
	stderr: string;
	aborted: boolean;
	spawnError?: Error;
}

/**
 * Kill functions for CLI process groups that are still alive. Registered while a
 * child runs and invoked on `session_shutdown`, so quitting pi cannot orphan a
 * dispatch that outlived the turn.
 */
const activeKillHandlers = new Set<(signal: NodeJS.Signals) => void>();

const geminiParameters = Type.Object({
	task: Type.String({
		description: "The goal. A brief, not a one-line query: Gemini is an agent that plans and reads files.",
	}),
	deliverable: Type.Optional(
		Type.String({ description: "What the finished work must contain, and how it will be judged." }),
	),
	paths: Type.Optional(
		Type.Array(Type.String(), { description: "Paths Gemini may read. Everything else is out of bounds." }),
	),
	model: Type.Optional(Type.String({ description: "default, or a Gemini model name." })),
	new_chat: Type.Optional(
		Type.Boolean({
			description: "Start a new Gemini chat for a new task instead of continuing this session's chat.",
		}),
	),
	chat: Type.Optional(
		Type.String({ description: "Continue this chat id (one of this session's chats) instead of the most recent free one." }),
	),
	edits: Type.Optional(
		Type.Boolean({ description: "Let Gemini change files in the project. Default: it leaves them alone." }),
	),
});

const geminiTool = defineTool({
	name: "gemini",
	label: "Gemini",
	description:
		"Delegate a task to the local Gemini.app agent and return its result. It is a full agent on " +
		"this Mac: research, writing, data and document work (PDF, Office, CSV), charts and HTML " +
		"reports, image generation and editing, music and speech, Google Workspace, code review, " +
		"and local shell commands. Project files are read-only by default; pass `edits: true` to " +
		"allow scoped edits in the project. It runs unattended and is slow - a call can take " +
		"minutes - so send work that can proceed in the background. Pass a brief in `task`; it can " +
		"also save files (an image, a chart) beside its result and name the path. A session runs up " +
		"to 4 chats at once; pass `chat` to continue a specific chat or `new_chat` for a fresh one.",
	exposure: "direct",
	parameters: geminiParameters,
	async execute(_toolCallId, params, signal, onUpdate, ctx) {
		const sessionId = ctx.sessionManager?.getSessionId?.() ?? "";
		return runGemini(params, signal, onUpdate, ctx.cwd, sessionId);
	},
});

export default function geminiExtension(pi: ExtensionAPI) {
	pi.registerTool(geminiTool);

	pi.registerCommand("gemini", {
		description: "Delegate a task to the local Gemini agent through the gemini tool",
		handler: async (args, ctx) => {
			const task = args.trim();
			if (!task) {
				ctx.ui.notify("Usage: /gemini <task>", "error");
				return;
			}
			// Expand /skill:gemini so the turn starts with the skill body already in
			// context: the agent reads the discipline before it writes the brief.
			pi.sendUserMessage(
				`/skill:gemini Use the gemini tool to delegate this task to the local Gemini agent:\n\n${task}`,
				{ expandPromptTemplates: true },
			);
		},
	});

	pi.on("session_shutdown", () => {
		for (const kill of activeKillHandlers) kill("SIGKILL");
		activeKillHandlers.clear();
	});
}

/**
 * Spawn the CLI, map its outcome, and return the model-facing result.
 *
 * `cwd` is the project directory handed to the CLI as `--dir`; it is also the
 * folder whose link confines Gemini's filesystem access.
 */
async function runGemini(
	params: GeminiParams,
	signal: AbortSignal | undefined,
	onUpdate: AgentToolUpdateCallback<GeminiDetails> | undefined,
	cwd: string,
	sessionId = "",
): Promise<AgentToolResult<GeminiDetails>> {
	const startedAt = Date.now();
	const emit = (text: string, details: GeminiDetails) => {
		onUpdate?.({ content: [{ type: "text", text }], details });
	};

	emit("gemini: dispatching", { status: "running", phase: "dispatching", elapsedMs: 0 });

	// The last progress line from gemini-app-run, with a sticky confirmation warning
	// so routine status lines do not overwrite a waiting-for-confirmation alert.
	const isAttentionLine = (text: string) => /needs[- ]attention|waiting for confirmation/i.test(text);
	const clearsAttentionLine = (text: string) =>
		/allowed tool|dispatched|complete|working|sent|still finishing/i.test(text);
	let note = "";
	let attentionNote = "";
	const currentNote = () => attentionNote || note;
	const progress = setInterval(() => {
		const elapsedMs = Date.now() - startedAt;
		emit(progressText(elapsedMs, currentNote()), { status: "running", phase: "running", elapsedMs });
	}, PROGRESS_INTERVAL_MS);

	let cli: CliResult;
	try {
		cli = await spawnCli(buildArgs(params, cwd, sessionId), cwd, signal, (line) => {
			const cleaned = line.replace(/^\[gemini-app-run\]\s*/, "");
			note = cleaned;
			if (isAttentionLine(cleaned)) attentionNote = cleaned;
			else if (attentionNote && clearsAttentionLine(cleaned)) attentionNote = "";
			const elapsedMs = Date.now() - startedAt;
			emit(progressText(elapsedMs, currentNote()), { status: "running", phase: "running", elapsedMs });
		});
	} finally {
		clearInterval(progress);
	}

	const elapsedMs = Date.now() - startedAt;

	if (cli.aborted) {
		return {
			content: [{ type: "text", text: "gemini: cancelled" }],
			details: { status: "cancelled", elapsedMs },
			isError: true,
		};
	}

	if (cli.spawnError) {
		return {
			content: [
				{ type: "text", text: `gemini: error\nFailed to run ${CLI_BIN}: ${cli.spawnError.message}` },
			],
			details: { status: "error", elapsedMs },
			isError: true,
		};
	}

	const outcome = parseOutcome(cli.stdout);
	if (!outcome) {
		const detail = cli.stderr.trim();
		const suffix = detail ? `\n${detail}` : "";
		return {
			content: [
				{
					type: "text",
					text: `gemini: error\nNo JSON outcome from ${CLI_BIN} (exit ${cli.code ?? "?"}).${suffix}`,
				},
			],
			details: { status: "error", exitCode: cli.code ?? undefined, elapsedMs },
			isError: true,
		};
	}

	return {
		content: [{ type: "text", text: outcomeText(outcome) }],
		details: {
			status: outcome.status,
			phase: "finished",
			elapsedMs,
			taskId: outcome.task_id,
			convId: outcome.conv_id,
			resultPath: outcome.result_path ?? undefined,
			exitCode: outcome.exit_code,
			retryable: outcome.retryable,
		},
		isError: outcome.status === "error",
	};
}

/** Build the `pi-gemini run` argument vector from the tool parameters. */
function buildArgs(params: GeminiParams, cwd: string, sessionId = ""): string[] {
	const args = ["run", "--dir", cwd, "--task", params.task];
	if (params.deliverable) args.push("--deliverable", params.deliverable);
	for (const path of params.paths ?? []) args.push("--path", path);
	if (params.model && params.model !== "default") args.push("--model", params.model);
	if (params.new_chat) args.push("--new-chat");
	if (params.chat) args.push("--chat", params.chat);
	if (params.edits) args.push("--edits");
	if (sessionId) args.push("--session-id", sessionId);
	args.push("--json");
	return args;
}

/** Kill the CLI's process group, falling back to the process itself. */
function killProcessGroup(child: ChildProcess, sig: NodeJS.Signals): void {
	if (child.pid === undefined) return;
	try {
		process.kill(-child.pid, sig);
	} catch {
		try {
			child.kill(sig);
		} catch {
			// Already gone; nothing left to kill.
		}
	}
}

/**
 * Run the CLI in its own process group and resolve when it closes.
 *
 * The group (`detached: true`, then `kill(-pid)`) is what makes abort reliable:
 * the CLI's own children die with it. A CLI that traps SIGTERM gets SIGKILL
 * after a short grace period, so abort never returns with a process still up.
 */
function spawnCli(
	args: string[],
	cwd: string,
	signal: AbortSignal | undefined,
	onStderrLine?: (line: string) => void,
): Promise<CliResult> {
	return new Promise((resolve) => {
		let settled = false;
		let exited = false;
		let killTimer: ReturnType<typeof setTimeout> | undefined;
		let stdout = "";
		let stderr = "";
		let stderrPending = "";
		let aborted = false;

		let child: ChildProcess;
		try {
			child = spawn(CLI_BIN, args, {
				cwd,
				shell: false,
				detached: true,
				stdio: ["ignore", "pipe", "pipe"],
			});
		} catch (error) {
			resolve({ code: null, stdout, stderr, aborted, spawnError: toError(error) });
			return;
		}

		const killGroup = (sig: NodeJS.Signals) => killProcessGroup(child, sig);

		const finish = (result: CliResult) => {
			if (settled) return;
			settled = true;
			if (killTimer) clearTimeout(killTimer);
			signal?.removeEventListener("abort", abortProcess);
			activeKillHandlers.delete(killGroup);
			resolve(result);
		};

		const abortProcess = () => {
			if (settled || exited) return;
			aborted = true;
			killGroup("SIGTERM");
			killTimer = setTimeout(() => {
				if (!settled && !exited) killGroup("SIGKILL");
			}, KILL_GRACE_MS);
		};

		activeKillHandlers.add(killGroup);

		child.stdout?.on("data", (data: Buffer) => {
			stdout += data.toString();
		});
		child.stderr?.on("data", (data: Buffer) => {
			const text = data.toString();
			stderr += text;
			if (!onStderrLine) return;
			stderrPending += text;
			const lines = stderrPending.split(/\r?\n/);
			stderrPending = lines.pop() ?? "";
			for (const line of lines) {
				const trimmed = line.trim();
				if (trimmed) onStderrLine(trimmed);
			}
		});
		child.on("exit", () => {
			exited = true;
		});
		child.on("close", (code) => {
			if (onStderrLine) {
				const tail = stderrPending.trim();
				stderrPending = "";
				if (tail) onStderrLine(tail);
			}
			finish({ code, stdout, stderr, aborted });
		});
		child.on("error", (error) => finish({ code: null, stdout, stderr, aborted, spawnError: toError(error) }));

		if (!signal) return;
		if (signal.aborted) abortProcess();
		else signal.addEventListener("abort", abortProcess, { once: true });
	});
}

/** Parse the single `Outcome` JSON object the CLI prints, tolerating a trailing line. */
function parseOutcome(stdout: string): Outcome | undefined {
	const text = stdout.trim();
	if (!text) return undefined;

	const whole = tryParseOutcome(text);
	if (whole) return whole;

	const lines = text.split(/\r?\n/);
	for (let index = lines.length - 1; index >= 0; index--) {
		const line = lines[index].trim();
		if (!line) continue;
		const parsed = tryParseOutcome(line);
		if (parsed) return parsed;
	}
	return undefined;
}

function tryParseOutcome(text: string): Outcome | undefined {
	try {
		const value = JSON.parse(text) as unknown;
		if (value && typeof value === "object" && typeof (value as Outcome).status === "string") {
			return value as Outcome;
		}
	} catch {
		// Not JSON; the caller falls back to the next line.
	}
	return undefined;
}

/** How the chat is described after its id. */
function chatActionNote(action: string | undefined): string {
	if (action === "new") return " (new chat for this session)";
	if (action === "reused") return " (this session's chat)";
	return "";
}

/** The `task ..., chat ...` line, or "" when the outcome names neither. */
function idLine(outcome: Outcome): string {
	const ids: string[] = [];
	if (outcome.task_id) ids.push(`task ${outcome.task_id}`);
	if (outcome.conv_id) ids.push(`chat ${outcome.conv_id}${chatActionNote(outcome.chat_action)}`);
	return ids.join(", ");
}

/** Render the outcome as the model-facing tool text. */
function outcomeText(outcome: Outcome): string {
	const exit = typeof outcome.exit_code === "number" ? ` (exit ${outcome.exit_code})` : "";
	const lines: string[] = [`gemini: ${outcome.status}${exit}`];
	if (outcome.message) lines.push(outcome.message);
	const ids = idLine(outcome);
	if (ids) lines.push(ids);
	if (outcome.result_path) lines.push(`result: ${outcome.result_path}`);
	if (outcome.retryable) lines.push("retryable: yes");
	if (outcome.result) lines.push("", outcome.result);
	return lines.join("\n");
}

function progressText(elapsedMs: number, note: string): string {
	const base = `gemini: running (${formatDuration(elapsedMs)})`;
	return note ? `${base} - ${note}` : base;
}

function formatDuration(ms: number): string {
	const totalSeconds = Math.round(ms / 1000);
	if (totalSeconds < 60) return `${totalSeconds}s`;
	const minutes = Math.floor(totalSeconds / 60);
	const seconds = totalSeconds % 60;
	return `${minutes}m${String(seconds).padStart(2, "0")}s`;
}

function toError(value: unknown): Error {
	return value instanceof Error ? value : new Error(String(value));
}
