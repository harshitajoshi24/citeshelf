/* Safe DOM rendering helpers, formatters, and toast notifications. */

export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatNumber(n) {
  return (Number(n) || 0).toLocaleString();
}

export function showToast(message, variant = "info") {
  const container = document.getElementById("toast-container");
  if (!container) return;

  const toast = document.createElement("div");
  toast.className = `toast ${variant}`;
  toast.textContent = message;
  container.appendChild(toast);

  window.setTimeout(() => {
    toast.remove();
  }, 3800);
}

/**
 * Render simple markdown-like assistant text safely with clickable [N] citation badges.
 */
export function renderCitedMarkdown(text, citations = []) {
  const citationMap = new Map(citations.map((c) => [String(c.index), c]));
  const lines = String(text || "").split("\n");
  const html = [];
  let inList = false;

  const inlineFormat = (raw) => {
    let out = escapeHtml(raw);
    out = out.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
    out = out.replace(/\[(\d+)\]/g, (match, idx) => {
      if (!citationMap.has(idx)) return match;
      return `<button type="button" class="citation-pill" data-citation-index="${idx}" title="Open source [${idx}]">[${idx}]</button>`;
    });
    return out;
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      if (inList) {
        html.push("</ul>");
        inList = false;
      }
      continue;
    }
    if (line.startsWith("- ")) {
      if (!inList) {
        html.push("<ul>");
        inList = true;
      }
      html.push(`<li>${inlineFormat(line.slice(2))}</li>`);
    } else {
      if (inList) {
        html.push("</ul>");
        inList = false;
      }
      html.push(`<p>${inlineFormat(line)}</p>`);
    }
  }
  if (inList) html.push("</ul>");
  return html.join("");
}
