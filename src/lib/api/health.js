import { getApiBaseUrl } from "./config";

/** Check NovaFlow API health (browser-direct first on deployed hosts, Next proxy fallback for local dev). */
export async function checkBackendHealth() {
  const apiUrl = getApiBaseUrl().replace(/\/$/, "");
  const isLocalHost =
    typeof window !== "undefined" &&
    (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1");

  for (let attempt = 0; attempt < 3; attempt += 1) {
    if (typeof window !== "undefined" && !isLocalHost) {
      try {
        const direct = await fetch(`${apiUrl}/health`, {
          cache: "no-store",
          signal: AbortSignal.timeout(18_000),
        });
        const data = await direct.json().catch(() => ({}));
        if (data.status_code === 200 || data.data?.status === "ok" || data.status === "ok" || data.service === "novaflow-api") {
          return { ok: true, apiUrl };
        }
      } catch {
        /* retry */
      }
    }

    try {
      const res = await fetch("/api/health", {
        cache: "no-store",
        signal: AbortSignal.timeout(15_000),
      });
      const data = await res.json().catch(() => ({}));
      if (data.ok === true) {
        return { ok: true, apiUrl: data.apiUrl || apiUrl };
      }
    } catch {
      /* retry */
    }

    if (typeof window !== "undefined" && isLocalHost) {
      try {
        const direct = await fetch(`${apiUrl}/health`, {
          cache: "no-store",
          signal: AbortSignal.timeout(12_000),
        });
        const data = await direct.json().catch(() => ({}));
        if (data.status_code === 200 || data.data?.status === "ok" || data.status === "ok" || data.service === "novaflow-api") {
          return { ok: true, apiUrl };
        }
      } catch {
        /* retry */
      }
    }

    if (attempt < 2) {
      await new Promise((r) => setTimeout(r, 1500 * (attempt + 1)));
    }
  }

  return { ok: false, apiUrl };
}
