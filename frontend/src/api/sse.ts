/**
 * Pure, bounded Server-Sent Events (SSE) parser for Fetch ReadableStream bodies.
 *
 * Implements standard SSE framing:
 * - Streaming UTF-8 decoding with final flush (handles split multi-byte characters).
 * - LF, CRLF, and CR line endings, including CR split across chunk boundaries.
 * - Multiple events per chunk and partial frames spanning multiple chunks.
 * - Multiline `data:` fields concatenated with `\n`.
 * - Comment lines (`: keep-alive`) and blank keep-alive frames ignored.
 * - Bounded line and event-data buffers to prevent unbounded memory growth.
 * - Never swallows malformed frames or fabricates completion events.
 */

export const MAX_SSE_LINE_CHARS = 256_000;
export const MAX_SSE_EVENT_DATA_CHARS = 256_000;

export interface RawSseFrame {
  event: string;
  data: string;
  id?: string;
}

export type SseProtocolErrorCode = "STREAM_TOO_LARGE" | "MALFORMED_STREAM";

export class SseProtocolError extends Error {
  readonly code: SseProtocolErrorCode;

  constructor(code: SseProtocolErrorCode, message: string) {
    super(message);
    this.name = "SseProtocolError";
    this.code = code;
  }
}

export interface SseFrameParser {
  push: (chunkText: string) => RawSseFrame[];
  finish: () => RawSseFrame[];
}

export function createSseFrameParser(options?: {
  maxLineChars?: number;
  maxEventDataChars?: number;
}): SseFrameParser {
  const maxLineChars = options?.maxLineChars ?? MAX_SSE_LINE_CHARS;
  const maxEventDataChars = options?.maxEventDataChars ?? MAX_SSE_EVENT_DATA_CHARS;

  let lineBuffer = "";
  let pendingCR = false;
  let eventName = "";
  let dataLines: string[] = [];
  let dataSize = 0;
  let eventId: string | undefined;

  const dispatchFrame = (out: RawSseFrame[]) => {
    if (dataLines.length === 0) {
      // Reset fields even when there is no data payload (keep-alive / event-only frame).
      eventName = "";
      eventId = undefined;
      dataSize = 0;
      return;
    }
    const frame: RawSseFrame = {
      event: eventName || "message",
      data: dataLines.join("\n"),
    };
    if (eventId !== undefined) {
      frame.id = eventId;
    }
    out.push(frame);
    eventName = "";
    dataLines = [];
    dataSize = 0;
    eventId = undefined;
  };

  const processLine = (line: string, out: RawSseFrame[]) => {
    if (line === "") {
      dispatchFrame(out);
      return;
    }
    // Comment / keep-alive line
    if (line.startsWith(":")) {
      return;
    }
    const colonIdx = line.indexOf(":");
    const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      eventName = value;
    } else if (field === "data") {
      const added = dataLines.length === 0 ? value.length : value.length + 1;
      if (dataSize + added > maxEventDataChars) {
        throw new SseProtocolError(
          "STREAM_TOO_LARGE",
          "The assistant stream exceeded the maximum allowed event size.",
        );
      }
      dataLines.push(value);
      dataSize += added;
    } else if (field === "id") {
      if (!value.includes("\u0000")) {
        eventId = value;
      }
    }
    // `retry` and unknown fields are safely ignored per SSE specification.
  };

  const push = (chunkText: string): RawSseFrame[] => {
    const out: RawSseFrame[] = [];
    let i = 0;

    if (pendingCR && chunkText.length > 0) {
      pendingCR = false;
      if (chunkText[0] === "\n") {
        i = 1;
      }
      // Note: the CR itself already terminated the preceding line before returning.
    }

    for (; i < chunkText.length; i += 1) {
      const ch = chunkText[i];
      if (ch === "\n") {
        processLine(lineBuffer, out);
        lineBuffer = "";
      } else if (ch === "\r") {
        processLine(lineBuffer, out);
        lineBuffer = "";
        if (i + 1 < chunkText.length) {
          if (chunkText[i + 1] === "\n") {
            i += 1;
          }
        } else {
          pendingCR = true;
        }
      } else {
        if (lineBuffer.length + 1 > maxLineChars) {
          throw new SseProtocolError(
            "STREAM_TOO_LARGE",
            "The assistant stream exceeded the maximum allowed line size.",
          );
        }
        lineBuffer += ch;
      }
    }

    return out;
  };

  const finish = (): RawSseFrame[] => {
    const out: RawSseFrame[] = [];
    pendingCR = false;
    if (lineBuffer.length > 0) {
      // Incomplete trailing line with no blank terminator: do NOT dispatch unless
      // a complete field+blank-line terminated frame was already queued.
      // Per SSE spec, a trailing buffered event without a blank line is discarded
      // on EOF (and our caller marks missing `done` as incomplete/uncertain).
      lineBuffer = "";
    }
    if (dataLines.length > 0) {
      // Unterminated frame at EOF — discard safely so partial JSON is never committed.
      eventName = "";
      dataLines = [];
      dataSize = 0;
      eventId = undefined;
    }
    return out;
  };

  return { push, finish };
}

export interface ConsumeSseStreamOptions {
  signal?: AbortSignal;
  maxLineChars?: number;
  maxEventDataChars?: number;
  onFrame: (frame: RawSseFrame) => void;
}

/**
 * Consume a ReadableStream<Uint8Array> using streaming UTF-8 decoding and SSE framing.
 * Always releases the reader lock and cancels cleanly on abort or protocol error.
 */
export async function consumeSseStream(
  body: ReadableStream<Uint8Array>,
  options: ConsumeSseStreamOptions,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: false });
  const parser = createSseFrameParser({
    maxLineChars: options.maxLineChars,
    maxEventDataChars: options.maxEventDataChars,
  });

  const onAbort = () => {
    void reader.cancel().catch(() => {});
  };

  if (options.signal) {
    if (options.signal.aborted) {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
      throw new DOMException("The stream was aborted.", "AbortError");
    }
    options.signal.addEventListener("abort", onAbort, { once: true });
  }

  try {
    while (true) {
      if (options.signal?.aborted) {
        throw new DOMException("The stream was aborted.", "AbortError");
      }
      const { value, done } = await reader.read();
      if (options.signal?.aborted) {
        throw new DOMException("The stream was aborted.", "AbortError");
      }
      if (done) break;
      if (value && value.byteLength > 0) {
        const text = decoder.decode(value, { stream: true });
        if (text) {
          for (const frame of parser.push(text)) {
            options.onFrame(frame);
          }
        }
      }
    }

    if (options.signal?.aborted) {
      throw new DOMException("The stream was aborted.", "AbortError");
    }

    const tail = decoder.decode();
    if (tail) {
      for (const frame of parser.push(tail)) {
        options.onFrame(frame);
      }
    }
    for (const frame of parser.finish()) {
      options.onFrame(frame);
    }
  } catch (err) {
    void reader.cancel().catch(() => {});
    throw err;
  } finally {
    if (options.signal) {
      options.signal.removeEventListener("abort", onAbort);
    }
    try {
      reader.releaseLock();
    } catch {
      // Reader may already be released or errored.
    }
  }
}
