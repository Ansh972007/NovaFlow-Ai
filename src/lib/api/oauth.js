import { getApiBaseUrl } from "./config";
import client from "./client";

export async function getOAuthProviders() {
  try {
    const res = await client.get("/auth/oauth/providers");
    if (Array.isArray(res)) return res;
    if (Array.isArray(res?.data)) return res.data;
    if (Array.isArray(res?.data?.data)) return res.data.data;
    return [];
  } catch {
    try {
      const base = getApiBaseUrl().replace(/\/+$/, "");
      const direct = await fetch(`${base}/api/v1/auth/oauth/providers`, { cache: "no-store" });
      const json = await direct.json();
      if (Array.isArray(json)) return json;
      if (Array.isArray(json?.data)) return json.data;
      return [];
    } catch {
      return [];
    }
  }
}

async function fetchWithWakeRetry(url, { maxWaitMs = 55_000, onStatus } = {}) {
  const deadline = Date.now() + maxWaitMs;
  let attempt = 0;

  while (Date.now() < deadline) {
    attempt += 1;
    try {
      const res = await fetch(url, {
        cache: "no-store",
        signal: AbortSignal.timeout(15_000),
      });
      const text = await res.text().catch(() => "");
      let json = null;
      try {
        json = text ? JSON.parse(text) : null;
      } catch {
        json = null;
      }

      // Render cold-start / proxy wake-up returns 502/503/504 HTML
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        if (onStatus) onStatus("Waking up server…");
        await new Promise((r) => setTimeout(r, 3000));
        continue;
      }
      return { ok: res.ok, status: res.status, json };
    } catch {
      if (onStatus) onStatus(attempt > 1 ? "Still waking up server…" : "Connecting to server…");
      await new Promise((r) => setTimeout(r, 2500));
    }
  }
  throw new Error("Server took too long to wake up. Please wait a moment and try again.");
}

export async function startOAuthLogin(provider, { onStatus } = {}) {
  const base = getApiBaseUrl().replace(/\/+$/, "");
  const returnTo = typeof window !== "undefined" && window.location?.origin ? window.location.origin : "";
  const query = returnTo ? `?return_to=${encodeURIComponent(returnTo)}` : "";

  if (onStatus) onStatus("Connecting to Google…");
  const res = await fetchWithWakeRetry(`${base}/api/v1/auth/oauth/${provider}/url${query}`, {
    onStatus,
  });

  const payload = res.json?.data || res.json;
  if (res.ok && payload?.url && (!res.json?.status_code || res.json.status_code === 200)) {
    window.location.href = payload.url;
    return;
  }

  // Older backend without /url endpoint (FastAPI returns {"detail": "Not Found"})
  if (res.status === 404 && res.json?.detail === "Not Found") {
    window.location.href = `${base}/api/v1/auth/oauth/${provider}/start${query}`;
    return;
  }

  const msg =
    res.json?.status_message ||
    res.json?.detail ||
    `Unable to start ${provider} sign-in (${res.status}).`;
  throw new Error(msg);
}

