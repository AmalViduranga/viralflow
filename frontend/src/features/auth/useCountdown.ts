import { useCallback, useEffect, useRef, useState } from "react";

/**
 * Whole-second countdown timer for HTTP 429 Retry-After cooldowns.
 */
export function useRetryCountdown() {
  const [remainingSeconds, setRemainingSeconds] = useState(0);

  useEffect(() => {
    if (remainingSeconds <= 0) {
      return;
    }

    const timerId = globalThis.setInterval(() => {
      setRemainingSeconds((prev) => (prev > 1 ? prev - 1 : 0));
    }, 1000);

    return () => {
      globalThis.clearInterval(timerId);
    };
  }, [remainingSeconds]);

  const startCountdown = useCallback((seconds: number | null | undefined) => {
    if (typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0) {
      setRemainingSeconds(Math.ceil(seconds));
    }
  }, []);

  const resetCountdown = useCallback(() => {
    setRemainingSeconds(0);
  }, []);

  return {
    remainingSeconds,
    isCoolingDown: remainingSeconds > 0,
    startCountdown,
    resetCountdown,
  };
}

/**
 * Fires `onExpire` asynchronously when a server-issued MFA challenge timestamp elapses.
 */
export function useChallengeExpiration(
  expiresAtIso: string | null | undefined,
  onExpire: () => void,
) {
  const onExpireRef = useRef(onExpire);

  useEffect(() => {
    onExpireRef.current = onExpire;
  }, [onExpire]);

  useEffect(() => {
    if (!expiresAtIso) {
      return;
    }

    const expiresAtMs = Date.parse(expiresAtIso);
    if (Number.isNaN(expiresAtMs)) {
      return;
    }

    const delayMs = Math.max(0, expiresAtMs - Date.now());
    const timeoutId = globalThis.setTimeout(() => {
      onExpireRef.current();
    }, delayMs);

    return () => {
      globalThis.clearTimeout(timeoutId);
    };
  }, [expiresAtIso]);
}
