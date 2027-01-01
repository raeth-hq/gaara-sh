import { GaaraError } from "./index.js";

const modes = ["standby", "always-on"];
const [standby, always] = modes;
const instant = "instant"; // No longer offered. A sandbox made before can still have it.
const min = 1, max = 1440, defaultIdle = 5;
const minutes = n => Number.isInteger(n) && n >= min && n <= max;
const unsupported = () => new GaaraError("not_supported", "This server doesn't support that pause mode.");

export function setting(mode, idleMinutes) {
  if (mode === "always") mode = always;
  if (![instant, ...modes].includes(mode)) throw new GaaraError("invalid_request", "Choose a mode: " + modes.join(" or ") + ".");
  if (idleMinutes !== undefined && (mode !== standby || !minutes(idleMinutes))) {
    throw new GaaraError("invalid_request", `Only ${standby} accepts idleMinutes, a whole number from ${min} to ${max}.`);
  }
  if (mode === instant) {
    process.emitWarning(`Instant is no longer available. Your sandbox uses Standby and pauses after ${defaultIdle} quiet minutes.`);
    mode = standby;
  }
  return mode === standby ? { mode, idle_minutes: idleMinutes ?? defaultIdle } : { mode };
}

export async function available(transport, asked, config) {
  const { features, pause_modes } = config ?? await transport.config();
  const supported = pause_modes === undefined
    ? Array.isArray(features) && features.includes("modes")
    : Array.isArray(pause_modes) && pause_modes.includes(asked.mode);
  if (!supported) throw unsupported();
}

function label(box) {
  if (![instant, ...modes].includes(box?.mode)) return;
  if (box.mode !== standby) return box.mode;
  if (minutes(box.idle_minutes)) return `${standby} (${box.idle_minutes} min)`;
}

export function verify(box, asked, name) {
  if (!asked || (box.mode === asked.mode && box.idle_minutes === asked.idle_minutes)) return;
  const current = label(box);
  const what = current ? "is set to " + current : "has no confirmed pause mode";
  throw new GaaraError("server_error", `${box.name || name || box.id} ${what}. You asked for ${label(asked)}.`);
}

export async function change(transport, path, info, asked) {
  await available(transport, asked);
  const valid = data => data?.id === info.id && label(data);
  try {
    const data = await transport.request("PATCH", path, { body: asked, replay: false });
    if (valid(data)) return data;
  } catch (error) {
    if (!["server_error", "server_unreachable", "timeout"].includes(error.code)) throw error;
  }
  // The PATCH may have taken effect. Only a fresh read can confirm it.
  const actual = await transport.request("GET", path);
  if (!valid(actual)) throw new GaaraError("server_error", "Gaara couldn't confirm the pause mode.");
  return actual;
}
