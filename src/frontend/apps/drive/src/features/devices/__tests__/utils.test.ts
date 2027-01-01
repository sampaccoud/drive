import { syncAge } from "../utils";

describe("syncAge", () => {
  const now = new Date("2026-12-27T12:00:00Z").getTime();
  const daysAgo = (days: number) =>
    new Date(now - days * 24 * 3600 * 1000).toISOString();

  it("is ok within 6 days, late from 6, silent from 7 or never", () => {
    expect(syncAge(daysAgo(0.1), now)).toBe("ok");
    expect(syncAge(daysAgo(6.2), now)).toBe("late");
    expect(syncAge(daysAgo(7), now)).toBe("silent");
    expect(syncAge(null, now)).toBe("silent");
  });
});
