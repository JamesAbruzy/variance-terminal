import { describe, expect, it } from "vitest";
import { FEED_WORD, feedStatus, serverEventAgeMs } from "./feedStatus";

describe("FEED_WORD", () => {
  it("never uses 'live', which is reserved for the trading mode", () => {
    expect(FEED_WORD).toEqual({ green: "connected", amber: "stale", red: "offline" });
    for (const word of Object.values(FEED_WORD)) expect(word).not.toMatch(/live/i);
  });
});

describe("feedStatus", () => {
  const now = 1_000_000;

  it("is red whenever the socket is not open", () => {
    expect(feedStatus("closed", now - 100, now)).toBe("red");
    expect(feedStatus("connecting", now - 100, now)).toBe("red");
    expect(feedStatus("closed", null, now)).toBe("red");
  });

  it("is green while the last heartbeat is under 3 s old", () => {
    expect(feedStatus("open", now, now)).toBe("green");
    expect(feedStatus("open", now - 2999, now)).toBe("green");
  });

  it("turns amber at exactly 3 s and stays amber after", () => {
    expect(feedStatus("open", now - 3000, now)).toBe("amber");
    expect(feedStatus("open", now - 60_000, now)).toBe("amber");
  });

  it("is amber when open but no heartbeat has arrived yet", () => {
    expect(feedStatus("open", null, now)).toBe("amber");
  });
});

describe("serverEventAgeMs", () => {
  it("adds the server-side age to the time since we received the message", () => {
    const age = serverEventAgeMs(
      "2026-10-09T12:00:03.000Z", // event
      "2026-10-09T12:00:05.000Z", // server time in the same message (2 s later)
      10_000, // received at (browser clock)
      11_500, // now (browser clock): 1.5 s later
    );
    expect(age).toBe(3500);
  });

  it("ignores a browser clock that is hours off from the server", () => {
    // Browser clock is wildly different from the server's; only differences are used.
    const age = serverEventAgeMs("2026-10-09T12:00:04.000Z", "2026-10-09T12:00:05.000Z", 5, 5);
    expect(age).toBe(1000);
  });

  it("returns null when anything is missing", () => {
    expect(serverEventAgeMs(null, "2026-10-09T12:00:05.000Z", 1, 2)).toBeNull();
    expect(serverEventAgeMs("2026-10-09T12:00:05.000Z", null, 1, 2)).toBeNull();
    expect(
      serverEventAgeMs("2026-10-09T12:00:05.000Z", "2026-10-09T12:00:05.000Z", null, 2),
    ).toBeNull();
    expect(serverEventAgeMs("garbage", "2026-10-09T12:00:05.000Z", 1, 2)).toBeNull();
  });
});
