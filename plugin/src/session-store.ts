import crypto from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";

export type CallSessionStatus =
  | "queued"
  | "dialing"
  | "ringing"
  | "active"
  | "completed"
  | "failed";

export type ConsultMode = "off" | "guarded";

export interface PhoneDuty {
  active: boolean;
  dutyId: string;
  ownerName: string;
  briefing: string;
  activeFrom: string;
  activeUntil?: string;
  createdAt: string;
  updatedAt: string;
  deliverySessionKey?: string;
  deliveryRunId?: string;
  deliveryToolCallId?: string;
}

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
  direction?: "inbound" | "outbound";
  caller?: string;
  dutyId?: string;
  briefing?: string;
  consult?: {
    mode: ConsultMode;
    used?: boolean;
    count?: number;
    requestedAt?: string;
    completedAt?: string;
    prompt?: string;
    result?: unknown;
    error?: string;
  };
  delivery?: {
    sessionKey?: string;
    runId?: string;
    toolCallId?: string;
    registeredAt?: string;
    observedCompletedAt?: string;
    lastReason?: string;
    lastAttemptAt?: string;
    nextTurnInjection?: {
      enqueued: boolean;
      id?: string;
      sessionKey?: string;
      at: string;
      error?: string;
    };
    systemEvent?: {
      enqueued: boolean;
      id?: string;
      at: string;
      error?: string;
    };
    telegram?: {
      attempts: number;
      lastAttemptAt: string;
      sentAt?: string;
      messageId?: string;
      chatId?: string;
      threadId?: number;
      error?: string;
    };
  };
  result?: {
    success?: boolean;
    summary?: string;
    reservationTime?: string;
    alternativeOffered?: string;
    confirmationName?: string;
    callerName?: string;
    organization?: string;
    callbackNumber?: string;
    message?: string;
    error?: unknown;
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
  const tmp = `${file}.tmp-${process.pid}-${Date.now()}-${crypto.randomUUID()}`;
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

export function phoneDutyPath(sessionDir: string): string {
  return path.join(sessionDir, ".phone-duty");
}

export async function writePhoneDuty(sessionDir: string, duty: PhoneDuty): Promise<string> {
  await fs.mkdir(sessionDir, { recursive: true });
  const file = phoneDutyPath(sessionDir);
  const tmp = `${file}.tmp-${process.pid}-${Date.now()}-${crypto.randomUUID()}`;
  await fs.writeFile(tmp, `${JSON.stringify(duty, null, 2)}\n`, "utf8");
  await fs.rename(tmp, file);
  return file;
}

export async function readPhoneDuty(sessionDir: string, now: Date = new Date()): Promise<PhoneDuty | null> {
  const text = await fs.readFile(phoneDutyPath(sessionDir), "utf8").catch(() => "");
  if (!text.trim()) return null;
  let parsed: PhoneDuty;
  try {
    parsed = JSON.parse(text) as PhoneDuty;
  } catch {
    return null;
  }
  if (!parsed.active) return null;
  if (parsed.activeFrom && Date.parse(parsed.activeFrom) > now.getTime()) return null;
  if (parsed.activeUntil && Date.parse(parsed.activeUntil) <= now.getTime()) return null;
  return parsed;
}

export async function disablePhoneDuty(sessionDir: string): Promise<string> {
  const text = await fs.readFile(phoneDutyPath(sessionDir), "utf8").catch(() => "");
  let previous: Partial<PhoneDuty> = {};
  if (text.trim()) {
    try {
      previous = JSON.parse(text) as Partial<PhoneDuty>;
    } catch {
      previous = {};
    }
  }
  const now = new Date().toISOString();
  return writePhoneDuty(sessionDir, {
    active: false,
    dutyId: typeof previous.dutyId === "string" ? previous.dutyId : "disabled",
    ownerName: typeof previous.ownerName === "string" ? previous.ownerName : "Виталий",
    briefing: typeof previous.briefing === "string" ? previous.briefing : "",
    activeFrom: typeof previous.activeFrom === "string" ? previous.activeFrom : now,
    ...(typeof previous.activeUntil === "string" ? { activeUntil: previous.activeUntil } : {}),
    createdAt: typeof previous.createdAt === "string" ? previous.createdAt : now,
    updatedAt: now,
  });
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
