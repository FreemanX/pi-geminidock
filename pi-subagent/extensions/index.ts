/**
 * GeminiDock extension for pi: the `gemini` tool and the `/gemini` command.
 *
 * The tool spawns the `pi-gemini` CLI, which prints one JSON `Outcome` on stdout
 * (design section 3.2). The extension maps that outcome to the model-facing tool
 * result and streams elapsed-time progress through `onUpdate`, so a multi-minute
 * dispatch does not look hung (design section 8.2). With `background: true` it
 * returns right after dispatch and delivers the finished outcome later via
 * `pi.sendMessage`. On abort it terminates the CLI's process group, so a
 * cancelled blocking turn leaves no dispatch running.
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
/** Default pre-handoff probe window for `background: true` dispatches. */
const DEFAULT_BG_DISPATCH_WAIT_MS = 10_000;

const DISPATCH_TASK_RE = /\btask\s+([A-Za-z0-9_-]+)\s+dispatched\b/;
const DISPATCH_CONV_RE = /\bconversation=([^\s,)]+)/;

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
	background?: boolean;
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
	background?: boolean;
}

interface CliResult {
	code: number | null;
	stdout: string;
	stderr: string;
	aborted: boolean;
	spawnError?: Error;
}

interface FormattedOutcome {
	text: string;
	details: GeminiDetails;
	isError: boolean;
}

interface SessionManagerLike {
	getSessionId?: () => string;
}

type KillHandler = (signal: NodeJS.Signals) => void;

interface RunContext {
	cwd: string;
	sessionId: string;
	sessionManager?: SessionManagerLike;
	activeKillHandlers: Set<KillHandler>;
	isShuttingDown: () => boolean;
	deliverFollowUp: (formatted: FormattedOutcome) => void;
}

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
	background: Type.Optional(
		Type.Boolean({
			description:
				"Return as soon as the task is dispatched and deliver the outcome later as a follow-up message. Default: false (wait for completion).",
		}),
	),
});

export default function geminiExtension(pi: ExtensionAPI) {
	/**
	 * Kill functions for CLI process groups that are still alive. Isolated per
	 * extension instance and invoked on `session_shutdown`, so quitting pi cannot
	 * orphan a dispatch that outlived the turn.
	 */
	const activeKillHandlers = new Set<KillHandler>();
	let sessionShuttingDown = false;

	const deliverFollowUp = (formatted: FormattedOutcome) => {
		try {
			const maybePromise = pi.sendMessage(
				{
					customType: "gemini-result",
					content: formatted.text,
					display: true,
					details: formatted.details,
				},
				{ deliverAs: "followUp", triggerTurn: true },
			) as unknown;
			if (maybePromise && typeof (maybePromise as Promise<unknown>).catch === "function") {
				(maybePromise as Promise<unknown>).catch(() => {});
			}
		} catch {
			// Swallow late delivery errors so background completion cannot crash pi.
		}
	};

	const geminiTool = defineTool({
		name: "gemini",
		label: "Gemini",
		description:
			"Delegate a task to the local Gemini.app agent and return its result. It is a full agent on " +
			"this Mac: research, writing, data and document work (PDF, Office, CSV), charts and HTML " +
			"reports, image generation and editing, music and speech, Google Workspace, code review, " +
			"and local shell commands. Project files are read-only by default; pass `edits: true` to " +
			"allow scoped edits in the project. It runs unattended and is slow - a call can take " +
			"minutes - so pass `background: true` to return right after dispatch and receive the " +
			"outcome later as a follow-up message. Pass a brief in `task`; it can also save files " +
			"(an image, a chart) beside its result and name the path. A session runs up to 4 chats at " +
			"once; pass `chat` to continue a specific chat or `new_chat` for a fresh one.",
		exposure: "direct",
		parameters: geminiParameters,
		async execute(_toolCallId, params, signal, onUpdate, ctx) {
			const sessionManager = ctx.sessionManager as SessionManagerLike | undefined;
			const sessionId = sessionManager?.getSessionId?.() ?? "";
			const runCtx: RunContext = {
				cwd: ctx.cwd,
				sessionId,
				sessionManager,
				activeKillHandlers,
				isShuttingDown: () => sessionShuttingDown,
				deliverFollowUp,
			};
			if (params.background) {
				return runGeminiBackground(params, signal, onUpdate, runCtx);
			}
			return runGemini(params, signal, onUpdate, runCtx);
		},
	});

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
		sessionShuttingDown = true;
		for (const kill of activeKillHandlers) kill("SIGKILL");
		activeKillHandlers.clear();
	});
}

function bgDispatchWaitMs(): number {
	const raw = process.env.PI_GEMINI_BG_DISPATCH_WAIT_MS;
	const parsed = raw ? Number(raw) : NaN;
	return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_BG_DISPATCH_WAIT_MS;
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
	runCtx: RunContext,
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
		cli = await spawnCli(
			buildArgs(params, runCtx.cwd, runCtx.sessionId),
			runCtx.cwd,
			signal,
			runCtx.activeKillHandlers,
			(line) => {
				const cleaned = line.replace(/^\[gemini-app-run\]\s*/, "");
				note = cleaned;
				if (isAttentionLine(cleaned)) attentionNote = cleaned;
				else if (attentionNote && clearsAttentionLine(cleaned)) attentionNote = "";
				const elapsedMs = Date.now() - startedAt;
				emit(progressText(elapsedMs, currentNote()), { status: "running", phase: "running", elapsedMs });
			},
		);
	} finally {
		clearInterval(progress);
	}

	const formatted = formatCliOutcome(cli, Date.now() - startedAt);
	return toToolResult(formatted);
}

/**
 * Spawn the CLI for a non-blocking dispatch (`background: true`).
 *
 * Streams `onUpdate` only during the pre-handoff probe, hands off as soon as
 * dispatch stderr reports `task <id> dispatched` or the probe timer expires,
 * detaches the turn's `AbortSignal`, and delivers the final outcome later via
 * `pi.sendMessage`.
 */
function runGeminiBackground(
	params: GeminiParams,
	signal: AbortSignal | undefined,
	onUpdate: AgentToolUpdateCallback<GeminiDetails> | undefined,
	runCtx: RunContext,
): Promise<AgentToolResult<GeminiDetails>> {
	const startedAt = Date.now();
	const args = buildArgs(params, runCtx.cwd, runCtx.sessionId);
	const originSessionId = runCtx.sessionId;
	const waitMs = bgDispatchWaitMs();

	return new Promise((resolve) => {
		let resolved = false;
		let handedOff = false;
		let exited = false;
		let aborted = false;
		let updatesStopped = false;
		let killTimer: ReturnType<typeof setTimeout> | undefined;
		let probeTimer: ReturnType<typeof setTimeout> | undefined;
		let stdout = "";
		let stderr = "";
		let stderrPending = "";
		let dispatchedTaskId = "";
		let dispatchedConvId = "";

		const emit = (text: string, details: GeminiDetails) => {
			if (updatesStopped) return;
			onUpdate?.({ content: [{ type: "text", text }], details });
		};

		const isAttentionLine = (text: string) => /needs[- ]attention|waiting for confirmation/i.test(text);
		const clearsAttentionLine = (text: string) =>
			/allowed tool|dispatched|complete|working|sent|still finishing/i.test(text);
		let note = "";
		let attentionNote = "";
		const currentNote = () => attentionNote || note;

		emit("gemini: dispatching", { status: "running", phase: "dispatching", background: true, elapsedMs: 0 });
		const progress = setInterval(() => {
			const elapsedMs = Date.now() - startedAt;
			emit(progressText(elapsedMs, currentNote()), {
				status: "running",
				phase: "running",
				background: true,
				elapsedMs,
			});
		}, PROGRESS_INTERVAL_MS);

		const stopUpdates = () => {
			updatesStopped = true;
			clearInterval(progress);
		};

		const resolveOnce = (result: AgentToolResult<GeminiDetails>) => {
			if (resolved) return;
			resolved = true;
			resolve(result);
		};

		let child: ChildProcess;
		try {
			child = spawn(CLI_BIN, args, {
				cwd: runCtx.cwd,
				shell: false,
				detached: true,
				stdio: ["ignore", "pipe", "pipe"],
			});
		} catch (error) {
			stopUpdates();
			const formatted = formatCliOutcome(
				{ code: null, stdout, stderr, aborted, spawnError: toError(error) },
				Date.now() - startedAt,
				{ background: true },
			);
			resolveOnce(toToolResult(formatted));
			return;
		}

		const killGroup: KillHandler = (sig: NodeJS.Signals) => killProcessGroup(child, sig);

		const abortProcess = () => {
			if (handedOff || exited) return;
			aborted = true;
			if (probeTimer) clearTimeout(probeTimer);
			stopUpdates();
			killGroup("SIGTERM");
			killTimer = setTimeout(() => {
				if (!exited) killGroup("SIGKILL");
			}, KILL_GRACE_MS);
		};

		const handoff = () => {
			if (handedOff || resolved || aborted) return;
			handedOff = true;
			if (probeTimer) clearTimeout(probeTimer);
			stopUpdates();
			signal?.removeEventListener("abort", abortProcess);

			const elapsedMs = Date.now() - startedAt;
			const details: GeminiDetails = {
				status: "running",
				phase: "running",
				background: true,
				elapsedMs,
			};
			if (dispatchedTaskId) details.taskId = dispatchedTaskId;
			if (dispatchedConvId) details.convId = dispatchedConvId;

			const ids: string[] = [];
			if (dispatchedTaskId) ids.push(`task ${dispatchedTaskId}`);
			if (dispatchedConvId) ids.push(`chat ${dispatchedConvId}`);
			const detailLine =
				ids.length > 0
					? ids.join(", ")
					: "Dispatch is still in progress; task and chat ids will be included in the follow-up message.";

			resolveOnce({
				content: [
					{
						type: "text",
						text:
							"gemini: running (background)\n" +
							`${detailLine}\n` +
							"The task is running in the background; its result will arrive as a follow-up message when it finishes.",
					},
				],
				details,
				isError: false,
			});
		};

		const onStderrLine = (line: string) => {
			const taskMatch = DISPATCH_TASK_RE.exec(line);
			if (taskMatch && !dispatchedTaskId) dispatchedTaskId = taskMatch[1];
			const convMatch = DISPATCH_CONV_RE.exec(line);
			if (convMatch && !dispatchedConvId) dispatchedConvId = convMatch[1];

			if (!handedOff && taskMatch) {
				handoff();
				return;
			}
			if (updatesStopped) return;

			const cleaned = line.replace(/^\[gemini-app-run\]\s*/, "");
			note = cleaned;
			if (isAttentionLine(cleaned)) attentionNote = cleaned;
			else if (attentionNote && clearsAttentionLine(cleaned)) attentionNote = "";
			const elapsedMs = Date.now() - startedAt;
			emit(progressText(elapsedMs, currentNote()), {
				status: "running",
				phase: "running",
				background: true,
				elapsedMs,
			});
		};

		let completed = false;
		const finishChild = (cli: CliResult) => {
			if (completed) return;
			completed = true;
			if (killTimer) clearTimeout(killTimer);
			if (probeTimer) clearTimeout(probeTimer);
			stopUpdates();
			signal?.removeEventListener("abort", abortProcess);
			runCtx.activeKillHandlers.delete(killGroup);

			const elapsedMs = Date.now() - startedAt;
			if (!handedOff) {
				const formatted = formatCliOutcome(cli, elapsedMs, {
					background: true,
					fallbackTaskId: dispatchedTaskId || undefined,
					fallbackConvId: dispatchedConvId || undefined,
				});
				resolveOnce(toToolResult(formatted));
				return;
			}

			if (runCtx.isShuttingDown()) return;
			if (originSessionId && (runCtx.sessionManager?.getSessionId?.() ?? "") !== originSessionId) {
				return;
			}
			try {
				const formatted = formatCliOutcome(cli, elapsedMs, {
					background: true,
					fallbackTaskId: dispatchedTaskId || undefined,
					fallbackConvId: dispatchedConvId || undefined,
				});
				runCtx.deliverFollowUp(formatted);
			} catch {
				// Never let late background delivery crash pi.
			}
		};

		runCtx.activeKillHandlers.add(killGroup);

		child.stdout?.on("data", (data: Buffer) => {
			stdout += data.toString();
		});
		child.stderr?.on("data", (data: Buffer) => {
			const text = data.toString();
			stderr += text;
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
			const tail = stderrPending.trim();
			stderrPending = "";
			if (tail) onStderrLine(tail);
			finishChild({ code, stdout, stderr, aborted });
		});
		child.on("error", (error) => {
			finishChild({ code: null, stdout, stderr, aborted, spawnError: toError(error) });
		});

		probeTimer = setTimeout(() => handoff(), waitMs);

		if (signal) {
			if (signal.aborted) abortProcess();
			else signal.addEventListener("abort", abortProcess, { once: true });
		}
	});
}

function formatCliOutcome(
	cli: CliResult,
	elapsedMs: number,
	opts?: { background?: boolean; fallbackTaskId?: string; fallbackConvId?: string },
): FormattedOutcome {
	const bgField = opts?.background ? { background: true } : {};

	if (cli.aborted) {
		return {
			text: "gemini: cancelled",
			details: { status: "cancelled", ...bgField, elapsedMs },
			isError: true,
		};
	}

	if (cli.spawnError) {
		return {
			text: `gemini: error\nFailed to run ${CLI_BIN}: ${cli.spawnError.message}`,
			details: { status: "error", ...bgField, elapsedMs },
			isError: true,
		};
	}

	const outcome = parseOutcome(cli.stdout);
	if (!outcome) {
		const detail = cli.stderr.trim();
		const suffix = detail ? `\n${detail}` : "";
		const details: GeminiDetails = {
			status: "error",
			...bgField,
			exitCode: cli.code ?? undefined,
			elapsedMs,
		};
		if (opts?.fallbackTaskId) details.taskId = opts.fallbackTaskId;
		if (opts?.fallbackConvId) details.convId = opts.fallbackConvId;
		return {
			text: `gemini: error\nNo JSON outcome from ${CLI_BIN} (exit ${cli.code ?? "?"}).${suffix}`,
			details,
			isError: true,
		};
	}

	return {
		text: outcomeText(outcome),
		details: {
			status: outcome.status,
			phase: "finished",
			...bgField,
			elapsedMs,
			taskId: outcome.task_id || opts?.fallbackTaskId,
			convId: outcome.conv_id || opts?.fallbackConvId,
			resultPath: outcome.result_path ?? undefined,
			exitCode: outcome.exit_code,
			retryable: outcome.retryable,
		},
		isError: outcome.status === "error",
	};
}

function toToolResult(formatted: FormattedOutcome): AgentToolResult<GeminiDetails> {
	return {
		content: [{ type: "text", text: formatted.text }],
		details: formatted.details,
		isError: formatted.isError,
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
	activeKillHandlers: Set<KillHandler>,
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

		const killGroup: KillHandler = (sig: NodeJS.Signals) => killProcessGroup(child, sig);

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
