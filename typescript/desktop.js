import { setTimeout as sleep } from "node:timers/promises";
import { GaaraError } from "./index.js";
import { reading, waking } from "./create-options.js";

const path = "/desktop/actions";
const limit = 8 * 1024 ** 2;
const positive = n => Number.isSafeInteger(n) && n > 0;
const invalid = () => new GaaraError("invalid_request", "Check the desktop action and its arguments.");
const uncertain = code => new GaaraError(code, "The desktop action may have happened. Check the desktop before trying again.");

function settings(options = {}) {
  if (options === null || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(key => !["format", "max_width", "max_height"].includes(key))) throw invalid();
  const { format = "png", max_width = 1280, max_height = 720 } = options;
  if (!["png", "jpeg"].includes(format) || !positive(max_width) || !positive(max_height)) throw invalid();
  return { format, max_width, max_height };
}

function decode(picture, options) {
  const { width, height, screen_width, screen_height, format, data } = picture ?? {};
  const bad = new GaaraError("server_error", "Gaara returned an invalid screenshot.");
  if (![width, height, screen_width, screen_height].every(positive) ||
      width > Math.min(screen_width, options.max_width) || height > Math.min(screen_height, options.max_height) ||
      format !== options.format || typeof data !== "string" || data.length > 4 * Math.ceil(limit / 3)) throw bad;
  const bytes = Buffer.from(data, "base64");
  if (bytes.length > limit || bytes.toString("base64") !== data) throw bad;
  if (format === "png") {
    if (bytes.length < 57 || bytes.readBigUInt64BE() !== 0x89504e470d0a1a0an ||
        bytes.readUInt32BE(8) !== 13 || bytes.toString("latin1", 12, 16) !== "IHDR" ||
        bytes.readUInt32BE(16) !== width || bytes.readUInt32BE(20) !== height ||
        bytes.readBigUInt64BE(bytes.length - 8) !== 0x49454e44ae426082n) throw bad;
  } else if (bytes.length < 20 || bytes.readUInt16BE() !== 0xffd8 ||
      bytes.readUInt16BE(bytes.length - 2) !== 0xffd9) throw bad;
  return Object.freeze({ width, height, screen_width, screen_height, format, data: bytes });
}

export class Desktop {
  #request;
  #config;
  #reasons;
  #pictures = new WeakSet();

  constructor(request, config, reasons) {
    this.#request = request;
    this.#config = config;
    this.#reasons = reasons;
  }

  async #send(body, after) {
    const options = after === undefined ? undefined : settings(after);
    if (options) body.picture = options;
    const deadline = performance.now() + waking;
    const features = (await this.#config(performance.now() + reading))?.features;
    if (!Array.isArray(features) || !features.includes("desktop")) {
      throw new GaaraError("not_supported", "This server doesn't support the desktop.");
    }
    for (;;) {
      let result;
      try {
        result = await this.#request("POST", path, { body, deadline, maxJson: 12 * 1024 ** 2, replay: false });
      } catch (error) {
        if (!(error instanceof GaaraError)) throw uncertain("server_error");
        const { code, retry_after, limit } = error;
        if (code === "sandbox_busy" || code === "not_ready") {
          const delay = Math.max(50, (retry_after ?? 1) * 1000);
          if (performance.now() + delay < deadline) {
            await sleep(delay);
            if (performance.now() < deadline) continue;
          }
        }
        if (code === "desktop_starting") {
          const delay = Math.max(50, error.retry_after_ms ?? 1000);
          if (performance.now() + delay >= deadline) throw new GaaraError("timeout", "The desktop took too long to start.");
          await sleep(delay);
          continue;
        }
        if (["server_error", "server_unreachable", "timeout"].includes(code)) throw uncertain(code);
        // The server's error string could include typed text or a private URL.
        const message = {
          sandbox_busy: "This sandbox is busy. Please try again in a moment.",
          desktop_busy: "Someone has control of the desktop.",
          picture_too_large: "Request a picture under 8 MiB.",
          not_supported: "This sandbox has no desktop.",
        }[code] ?? this.#reasons.get(code) ?? "Gaara refused the desktop action.";
        throw new GaaraError(code, message, retry_after, limit);
      }
      if (body.action === "screenshot" || options) {
        let picture;
        try {
          picture = decode(result.picture, options ?? body);
        } catch (error) {
          if (body.action === "screenshot") throw error;
          throw uncertain("server_error");
        }
        this.#pictures.add(picture);
        if (body.action === "screenshot") return picture;
        result.picture = picture;
      }
      return result;
    }
  }

  async screenshot(options) { return this.#send({ action: "screenshot", ...settings(options) }); }

  #pointer(action, picture, args, after) {
    if (!this.#pictures.has(picture)) throw invalid();
    const { width, height } = picture;
    const inside = p => Array.isArray(p) && p.length === 2 && p.every((n, i) =>
      Number.isInteger(n) && n >= 0 && n < (i ? height : width));
    if (!(action === "drag" ? inside(args.from) && inside(args.to) : inside([args.x, args.y])) ||
        (action === "scroll" && ![args.dx, args.dy].every(Number.isSafeInteger)) ||
        ("button" in args && !["left", "middle", "right"].includes(args.button))) throw invalid();
    return this.#send({ action, width, height, ...args }, after);
  }

  async click(picture, x, y, button = "left", after) {
    return this.#pointer("click", picture, { x, y, button }, after);
  }
  async double_click(picture, x, y, button = "left", after) {
    return this.#pointer("double_click", picture, { x, y, button }, after);
  }
  async drag(picture, from, to, after) {
    if (!Array.isArray(from) || !Array.isArray(to)) throw invalid();
    return this.#pointer("drag", picture, { from: [...from], to: [...to] }, after);
  }
  async move(picture, x, y, after) {
    return this.#pointer("move", picture, { x, y }, after);
  }
  async scroll(picture, x, y, dx, dy, after) {
    return this.#pointer("scroll", picture, { x, y, dx, dy }, after);
  }
  async type(text, after) {
    if (typeof text !== "string" || !text.isWellFormed() || [...text].length > 10000) throw invalid();
    return this.#send({ action: "type", text }, after);
  }
  async key(keys, after) {
    if (typeof keys !== "string" || !keys || !keys.isWellFormed()) throw invalid();
    return this.#send({ action: "key", keys }, after);
  }
  async windows(after) {
    const result = await this.#send({ action: "windows" }, after);
    const { windows = [] } = result;
    if (!Array.isArray(windows) || !windows.every(title => typeof title === "string")) {
      throw new GaaraError("server_error", "Gaara returned an invalid window list.");
    }
    return { ...result, windows };
  }
  async open_url(url, after) {
    if (typeof url !== "string" || !/^https?:\/\//i.test(url) || !URL.canParse(url)) throw invalid();
    return this.#send({ action: "open_url", url }, after);
  }
}
