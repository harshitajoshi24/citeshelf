/* Thin API client with consistent error handling and SSE stream parser. */

export async function apiRequest(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  const init = {
    credentials: "same-origin",
    ...options,
    headers,
  };

  if (options.body && !(options.body instanceof FormData) && typeof options.body !== "string") {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }

  const response = await fetch(url, init);
  const contentType = response.headers.get("content-type") || "";
  const isJson = contentType.includes("application/json");
  const data = isJson ? await response.json().catch(() => null) : null;

  if (!response.ok) {
    const detail = data?.detail || `Request failed (${response.status})`;
    const err = new Error(detail);
    err.status = response.status;
    throw err;
  }
  return data;
}

export async function streamQuery(url, payload, handlers = {}, signal = undefined) {
  const response = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });

  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const err = new Error(data?.detail || `Stream failed (${response.status})`);
    err.status = response.status;
    throw err;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    let splitIndex;
    while ((splitIndex = buffer.indexOf("\n\n")) !== -1) {
      const rawBlock = buffer.slice(0, splitIndex).trim();
      buffer = buffer.slice(splitIndex + 2);
      if (!rawBlock) continue;

      let eventType = "message";
      let dataLine = "";
      for (const line of rawBlock.split("\n")) {
        if (line.startsWith("event:")) {
          eventType = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLine += line.slice(5).trim();
        }
      }
      if (!dataLine) continue;

      let parsed;
      try {
        parsed = JSON.parse(dataLine);
      } catch {
        continue;
      }

      if (eventType === "meta" && handlers.onMeta) handlers.onMeta(parsed);
      else if (eventType === "token" && handlers.onToken) handlers.onToken(parsed);
      else if (eventType === "done" && handlers.onDone) handlers.onDone(parsed);
      else if (eventType === "error" && handlers.onError) handlers.onError(parsed);
    }
  }
}
