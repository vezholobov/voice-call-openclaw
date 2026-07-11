import fs from "node:fs/promises";
import path from "node:path";

export type CallSessionStatus =
  | "queued"
  | "dialing"
  | "ringing"
  | "active"
  | "completed"
  | "failed";

export interface CallSession {
  callId: string;
  to: string;
  from: string;
  task: string;
  status: CallSessionStatus;
  createdAt: string;
  updatedAt?: string;
  providerCallId?: string;
  contactName?: string;
  restaurantName?: string;
  language?: string;
  constraints?: string[];
  transcript?: Array<{ speaker: "assistant" | "callee" | "system"; text: string; at: string }>;
  instructions?: string;
  result?: {
    success?: boolean;
    summary?: string;
    reservationTime?: string;
    alternativeOffered?: string;
    confirmationName?: string;
    error?: string;
  };
}

function assertSafeCallId(callId: string): void {
  if (!/^[0-9a-fA-F-]{36}$/.test(callId)) {
    throw new Error(`invalid callId for session file: ${callId}`);
  }
}

export function callSessionPath(sessionDir: string, callId: string): string {
  assertSafeCallId(callId);
  return path.join(sessionDir, `${callId}.json`);
}

export async function writeCallSession(sessionDir: string, session: CallSession): Promise<string> {
  assertSafeCallId(session.callId);
  await fs.mkdir(sessionDir, { recursive: true });
  const file = callSessionPath(sessionDir, session.callId);
  const tmp = `${file}.tmp-${process.pid}-${Date.now()}`;
  await fs.writeFile(tmp, `${JSON.stringify(session, null, 2)}\n`, "utf8");
  await fs.rename(tmp, file);
  return file;
}

export async function readCallSession(sessionDir: string, callId: string): Promise<CallSession> {
  const file = callSessionPath(sessionDir, callId);
  return JSON.parse(await fs.readFile(file, "utf8")) as CallSession;
}

export async function patchCallSession(
  sessionDir: string,
  callId: string,
  patch: Partial<CallSession>,
): Promise<CallSession> {
  const current = await readCallSession(sessionDir, callId);
  const updated: CallSession = {
    ...current,
    ...patch,
    callId: current.callId,
    updatedAt: new Date().toISOString(),
  };
  await writeCallSession(sessionDir, updated);
  return updated;
}

export function buildRestaurantCallTask(params: {
  task: string;
  contactName?: string;
  restaurantName?: string;
  language?: string;
  constraints?: string[];
}): string {
  const lines = [
    "Ты голосовой агент, ведущий реальный телефонный разговор.",
    "Не говори, что ты автоответчик. Не воспроизводи заготовку; слушай собеседника и отвечай по смыслу.",
    `Задача: ${params.task}`,
  ];
  if (params.restaurantName) lines.push(`Организация: ${params.restaurantName}`);
  if (params.contactName) lines.push(`Представляйся от имени/для: ${params.contactName}`);
  if (params.language) lines.push(`Язык разговора: ${params.language}`);
  if (params.constraints?.length) {
    lines.push("Ограничения и предпочтения:");
    for (const item of params.constraints) lines.push(`- ${item}`);
  }
  lines.push(
    "Если желаемое время занято — предложи ближайшие разумные альтернативы и согласуй одну.",
    "В конце кратко подтверди результат и заверши звонок.",
  );
  return lines.join("\n");
}
