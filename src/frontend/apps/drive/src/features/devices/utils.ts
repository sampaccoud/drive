const DAY = 24 * 3600 * 1000;

/** How old the last sync is: "ok" within 6 days, "late" from 6, "silent" from 7. */
export const syncAge = (lastSync: string | null, now = Date.now()) => {
  if (!lastSync) {
    return "silent";
  }
  const days = (now - new Date(lastSync).getTime()) / DAY;
  return days >= 7 ? "silent" : days >= 6 ? "late" : "ok";
};
