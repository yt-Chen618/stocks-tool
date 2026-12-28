(function () {
  async function fetchJson(url, options = {}) {
    const {
      timeoutMs = null,
      signal: providedSignal,
      headers: providedHeaders = {},
      ...requestOptions
    } = options;
    const controller = new AbortController();
    const signal = mergeAbortSignals(controller.signal, providedSignal);
    let timeoutId = null;
    if (timeoutMs !== null && timeoutMs !== undefined) {
      timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    }

    try {
      const response = await fetch(url, {
        ...requestOptions,
        headers: {
          "Content-Type": "application/json",
          ...providedHeaders,
        },
        signal,
      });

      if (!response.ok) {
        let detail = `Request failed: ${response.status}`;
        try {
          const payload = await response.json();
          if (payload?.detail) {
            detail = typeof payload.detail === "string" ? payload.detail : payload.detail.message || detail;
            const error = new Error(detail);
            error.status = response.status;
            error.code = payload.detail.code || payload.code || null;
            error.intentId = payload.detail.intent_id || payload.intent_id || null;
            error.retryable = payload.detail.retryable ?? payload.retryable;
            error.payload = payload;
            throw error;
          }
        } catch (error) {
          if (error?.name === "AbortError" || (error instanceof Error && error.status)) {
            throw error;
          }
          // Keep the status-based detail when the error payload is not JSON.
        }
        const error = new Error(detail);
        error.status = response.status;
        throw error;
      }

      // Retain the deadline until the body is consumed. Headers can arrive
      // even when a confirmed order response never finishes streaming.
      return await response.json();
    } catch (error) {
      if (error?.name === "AbortError" && timeoutMs !== null && timeoutMs !== undefined) {
        throw new Error(`Request timed out after ${Math.ceil(timeoutMs / 1000)}s.`);
      }
      throw error;
    } finally {
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
      }
    }
  }

  function mergeAbortSignals(...signals) {
    const activeSignals = signals.filter(Boolean);
    if (activeSignals.length === 0) {
      return undefined;
    }
    if (activeSignals.length === 1) {
      return activeSignals[0];
    }
    const controller = new AbortController();
    const abort = () => controller.abort();
    for (const signal of activeSignals) {
      if (signal.aborted) {
        controller.abort();
        return controller.signal;
      }
      signal.addEventListener("abort", abort, { once: true });
    }
    return controller.signal;
  }

  function decodeCursorPage(payload) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      throw new Error("Paged activity response did not match CursorPage contract.");
    }
    const { items, next_cursor: nextCursor, has_more: hasMore, limit } = payload;
    if (!Array.isArray(items) || !("next_cursor" in payload) || typeof hasMore !== "boolean" || !Number.isInteger(limit) || limit < 1 || limit > 100 || items.length > limit) {
      throw new Error("Paged activity response did not match CursorPage contract.");
    }
    if (nextCursor !== null && (typeof nextCursor !== "string" || !nextCursor.trim())) {
      throw new Error("Paged activity response returned an invalid next_cursor.");
    }
    if (hasMore && !nextCursor) {
      throw new Error("Paged activity response set has_more without next_cursor.");
    }
    return { items, cursor: nextCursor, hasMore, limit };
  }

  window.StocksToolApiClient = {
    fetchJson,
    mergeAbortSignals,
    decodeCursorPage,
  };
  window.fetchJson = fetchJson;
})();
