/* recording.jsx — shared media recording limit + elapsed ticker.

   The duration cap is the only real limit on a recording: the kiosk auto-stops at it
   and sends. The server's per-upload byte ceiling (MAX_UPLOAD_BYTES) is a separate,
   generous storage guard, never the binding constraint. */

export const MAX_RECORDING_SECONDS = 120;

/* Whole seconds between two timestamps (same clock), floored, never negative.
   Exported so the cap logic can be tested without React or a real clock. */
export function elapsedSeconds(startMs, nowMs) {
  return Math.max(0, Math.floor((nowMs - startMs) / 1000));
}

/* Seconds elapsed since `active` last became true; 0 whenever inactive. Measured off
   performance.now() — monotonic, so it stays accurate across wall-clock jumps and
   background throttling. */
export function useElapsedSeconds(active) {
  const [seconds, setSeconds] = React.useState(0);
  React.useEffect(() => {
    if (!active) { setSeconds(0); return; }
    const startMs = performance.now();
    setSeconds(0);
    const iv = setInterval(
      () => setSeconds(elapsedSeconds(startMs, performance.now())),
      1000,
    );
    return () => clearInterval(iv);
  }, [active]);
  return seconds;
}
