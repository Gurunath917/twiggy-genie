import { describe, expect, it } from "vitest";
import { parseGenieSseFrame } from "../api/chat";
import {
  consumeSseStream,
  createSseFrameParser,
  SseProtocolError,
  type RawSseFrame,
} from "../api/sse";

function makeByteStream(chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(chunk);
      }
      controller.close();
    },
  });
}

describe("SSE frame parser and runtime validators", () => {
  it("handles fragmented frames, multiple events per chunk, comments, and blank keep-alives", () => {
    const parser = createSseFrameParser();
    const collected: RawSseFrame[] = [
      ...parser.push(": keep-alive\n\nevent: message_de"),
      ...parser.push('lta\ndata: {"text":"Hel'),
      ...parser.push('lo"}\n\n\nevent: done\ndata: {"turn_id":"t1","tool_calls":0,"outcome":"final_answer","response_mode":"general"}\n\n'),
      ...parser.finish(),
    ];

    expect(collected).toEqual([
      { event: "message_delta", data: '{"text":"Hello"}' },
      {
        event: "done",
        data: '{"turn_id":"t1","tool_calls":0,"outcome":"final_answer","response_mode":"general"}',
      },
    ]);
  });

  it("decodes split multi-byte UTF-8 characters (₹) accurately across chunks", async () => {
    const encoder = new TextEncoder();
    const full = encoder.encode('event: message_delta\ndata: {"text":"Subtotal ₹343 for dosa"}\n\n');
    const rupeeIndex = full.indexOf(0xe2);
    expect(rupeeIndex).toBeGreaterThan(0);

    // Split straight through the 3-byte UTF-8 sequence for ₹ (0xE2 0x82 0xB9).
    const chunks = [
      full.slice(0, rupeeIndex + 1),
      full.slice(rupeeIndex + 1, rupeeIndex + 2),
      full.slice(rupeeIndex + 2),
    ];

    const frames: RawSseFrame[] = [];
    await consumeSseStream(makeByteStream(chunks), {
      onFrame: (frame) => frames.push(frame),
    });

    expect(frames).toHaveLength(1);
    const parsed = parseGenieSseFrame(frames[0]);
    expect(parsed).toEqual({
      kind: "event",
      event: { type: "message_delta", data: { text: "Subtotal ₹343 for dosa" } },
    });
  });

  it("supports CRLF, split CR+LF boundaries, and multiline data fields", () => {
    const parser = createSseFrameParser();
    const frames: RawSseFrame[] = [
      ...parser.push("event: message_delta\r"),
      ...parser.push("\ndata: line1\r\ndata: line2\r"),
      ...parser.push(""),
      ...parser.push("\n\r\n"),
      ...parser.finish(),
    ];
    expect(frames).toEqual([{ event: "message_delta", data: "line1\nline2" }]);
  });

  it("discards unterminated trailing frames at EOF instead of committing partial JSON", async () => {
    const encoder = new TextEncoder();
    const frames: RawSseFrame[] = [];
    await consumeSseStream(
      makeByteStream([encoder.encode('event: cart_updated\ndata: {"version":2')]),
      { onFrame: (f) => frames.push(f) },
    );
    expect(frames).toEqual([]);
  });

  it("enforces bounded line and event-data buffer limits", () => {
    const parser = createSseFrameParser({ maxLineChars: 32, maxEventDataChars: 40 });
    expect(() => parser.push(`data: ${"x".repeat(40)}\n`)).toThrow(SseProtocolError);

    const dataParser = createSseFrameParser({ maxLineChars: 100, maxEventDataChars: 20 });
    dataParser.push("data: 123456789012\n");
    expect(() => dataParser.push("data: 123456789012\n")).toThrow(SseProtocolError);
  });

  it("rejects malformed JSON, invalid commerce payloads, and ignores unknown events safely", () => {
    expect(parseGenieSseFrame({ event: "done", data: "{not-json" })).toEqual({
      kind: "invalid",
      eventName: "done",
      reason: "malformed_json",
    });

    expect(parseGenieSseFrame({ event: "mystery_event", data: '{"ok":true}' })).toEqual({
      kind: "unknown",
      eventName: "mystery_event",
    });

    // Reject cart_updated with invalid veg_type or negative subtotal
    expect(
      parseGenieSseFrame({
        event: "cart_updated",
        data: JSON.stringify({
          restaurant: { id: "R001", name: "Hub", is_open: true },
          items: [
            {
              dish_id: "D0001",
              name: "Dosa",
              quantity: 1,
              unit_price: 200,
              veg_type: "vegan",
              allergens: [],
              violations: [],
            },
          ],
          subtotal: 200,
          warnings: [],
          version: 1,
        }),
      }),
    ).toEqual({
      kind: "invalid",
      eventName: "cart_updated",
      reason: "invalid_payload",
    });

    // Reject confirmation_created with bad fingerprint
    expect(
      parseGenieSseFrame({
        event: "confirmation_created",
        data: JSON.stringify({
          confirmation_id: "c9f01234-5678-4abc-9def-0123456789ab",
          order_fingerprint: "short",
          consent_url: "/orders/confirm/x",
          expires_at: "2026-12-25T12:00:00Z",
          expires_in_seconds: 300,
          total_amount: 500,
          eta_minutes: 25,
          eta_source: "city_centroid",
          eta_is_estimated: true,
          items: [{ dish_id: "D0001", quantity: 1, unit_price: 500 }],
          requires_second_confirmation: false,
          warnings: [],
        }),
      }),
    ).toEqual({
      kind: "invalid",
      eventName: "confirmation_created",
      reason: "invalid_payload",
    });

    // Reject done with unknown response_mode
    expect(
      parseGenieSseFrame({
        event: "done",
        data: JSON.stringify({
          turn_id: "t1",
          tool_calls: 0,
          outcome: "final_answer",
          response_mode: "trust_me",
        }),
      }),
    ).toEqual({
      kind: "invalid",
      eventName: "done",
      reason: "invalid_payload",
    });
  });

  it("aborts cleanly and cancels the underlying stream reader", async () => {
    const controller = new AbortController();
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      cancel() {
        cancelled = true;
      },
    });
    const promise = consumeSseStream(stream, {
      signal: controller.signal,
      onFrame: () => {},
    });
    controller.abort();
    await expect(promise).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelled).toBe(true);
  });
});
