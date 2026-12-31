/* Split-screen document and PDF viewer with exact citation highlighting. */

import { apiRequest } from "./api.js";
import { escapeHtml, showToast } from "./ui.js";

export class SourceViewer {
  constructor(state) {
    this.state = state;
    this.docSelect = document.getElementById("viewer-doc-select");
    this.pageIndicator = document.getElementById("viewer-page-indicator");
    this.prevBtn = document.getElementById("btn-page-prev");
    this.nextBtn = document.getElementById("btn-page-next");
    this.modeTextBtn = document.getElementById("btn-mode-text");
    this.modePdfBtn = document.getElementById("btn-mode-pdf");
    this.downloadBtn = document.getElementById("btn-download-doc");
    this.body = document.getElementById("viewer-body");

    this.currentDoc = null;
    this.pages = [];
    this.pageNumber = 1;
    this.mode = "text";
    this.highlightQuote = "";

    this._bindEvents();
  }

  _bindEvents() {
    this.docSelect.addEventListener("change", () => {
      const docId = this.docSelect.value;
      if (docId) {
        this.openDocument(docId, 1, "");
      }
    });
    this.prevBtn.addEventListener("click", () => this.goToPage(this.pageNumber - 1));
    this.nextBtn.addEventListener("click", () => this.goToPage(this.pageNumber + 1));
    this.modeTextBtn.addEventListener("click", () => {
      this.mode = "text";
      this.render();
    });
    this.modePdfBtn.addEventListener("click", () => {
      this.mode = "pdf";
      this.render();
    });
  }

  syncDocumentOptions(documents) {
    const readyDocs = documents.filter((d) => d.status === "ready");
    if (!readyDocs.length) {
      this.docSelect.innerHTML = `<option value="">No indexed documents yet</option>`;
      return;
    }
    const previous = this.currentDoc?.id || "";
    this.docSelect.innerHTML = readyDocs
      .map(
        (d) =>
          `<option value="${escapeHtml(d.id)}" ${d.id === previous ? "selected" : ""}>${escapeHtml(d.title)} (${d.page_count}p)</option>`
      )
      .join("");
  }

  async openDocument(documentId, pageNumber = 1, highlightQuote = "") {
    const wsId = this.state.activeWorkspaceId;
    if (!wsId || !documentId) return;

    this.state.setViewerOpen(true);
    this.body.innerHTML = `<div class="empty-state">Loading source page...</div>`;

    try {
      const data = await apiRequest(`/api/workspaces/${wsId}/documents/${documentId}`);
      this.currentDoc = data.document;
      this.pages = data.pages || [];
      this.pageNumber = Math.min(Math.max(1, pageNumber), Math.max(1, this.pages.length));
      this.highlightQuote = highlightQuote || "";
      this.docSelect.value = documentId;

      if (this.currentDoc.extension !== ".pdf" && this.mode === "pdf") {
        this.mode = "text";
      }
      this.render();
    } catch (err) {
      this.body.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
      showToast(err.message, "error");
    }
  }

  goToPage(target) {
    if (!this.pages.length) return;
    const clamped = Math.min(Math.max(1, target), this.pages.length);
    if (clamped === this.pageNumber) return;
    this.pageNumber = clamped;
    this.highlightQuote = "";
    this.render();
  }

  render() {
    if (!this.currentDoc || !this.pages.length) {
      this.pageIndicator.textContent = "Page 0 / 0";
      this.prevBtn.disabled = true;
      this.nextBtn.disabled = true;
      this.modePdfBtn.hidden = true;
      if (this.downloadBtn) this.downloadBtn.hidden = true;
      this.body.innerHTML = `<div class="empty-state">Select a document or click any citation badge to inspect the exact source page.</div>`;
      return;
    }

    const total = this.pages.length;
    this.pageIndicator.textContent = `Page ${this.pageNumber} / ${total}`;
    this.prevBtn.disabled = this.pageNumber <= 1;
    this.nextBtn.disabled = this.pageNumber >= total;

    const wsId = this.state.activeWorkspaceId;
    if (this.downloadBtn) {
      this.downloadBtn.href = `/api/workspaces/${wsId}/documents/${this.currentDoc.id}/file`;
      this.downloadBtn.setAttribute("download", this.currentDoc.filename || "document");
      this.downloadBtn.hidden = false;
    }

    const isPdf = this.currentDoc.extension === ".pdf";
    this.modePdfBtn.hidden = !isPdf;
    this.modeTextBtn.classList.toggle("active", this.mode === "text");
    this.modePdfBtn.classList.toggle("active", this.mode === "pdf");

    if (this.mode === "pdf" && isPdf) {
      const src = `/api/workspaces/${wsId}/documents/${this.currentDoc.id}/file#page=${this.pageNumber}`;
      this.body.style.padding = "8px";
      this.body.innerHTML = `<iframe class="viewer-pdf-frame" src="${escapeHtml(src)}" title="${escapeHtml(this.currentDoc.title)}"></iframe>`;
      return;
    }

    this.body.style.padding = "16px";
    const page = this.pages.find((p) => p.page_number === this.pageNumber) || this.pages[0];
    const banner = this.highlightQuote
      ? `<div class="citation-banner"><strong>Matched citation · Page ${page.page_number}</strong></div>`
      : "";

    const renderedText = this._highlightText(page.text, this.highlightQuote);
    this.body.innerHTML = `${banner}<div class="page-paper">${renderedText}</div>`;

    const mark = this.body.querySelector("mark.citation-highlight");
    if (mark) {
      mark.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  _highlightText(pageText, quote) {
    const cleanQuote = String(quote || "").replace(/\.\.\.$/, "").trim();
    if (!cleanQuote) return escapeHtml(pageText);

    const lowerText = pageText.toLowerCase();
    const probe = cleanQuote.toLowerCase();
    let idx = lowerText.indexOf(probe);
    let matchLen = cleanQuote.length;

    // Whitespace-tolerant match for PDF line wraps and normalized spacing.
    if (idx === -1) {
      const words = cleanQuote.split(/\s+/).filter(Boolean).slice(0, 18);
      if (words.length >= 2) {
        const pattern = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+");
        try {
          const match = pageText.match(new RegExp(pattern, "i"));
          if (match && typeof match.index === "number") {
            idx = match.index;
            matchLen = match[0].length;
          }
        } catch {
          idx = -1;
        }
      }
    }

    // Fallback: match the leading ~80 chars if the ending differed.
    if (idx === -1 && probe.length > 40) {
      const shorter = probe.slice(0, Math.min(80, probe.length));
      idx = lowerText.indexOf(shorter);
      matchLen = shorter.length;
    }

    if (idx === -1) return escapeHtml(pageText);

    const before = escapeHtml(pageText.slice(0, idx));
    const match = escapeHtml(pageText.slice(idx, idx + matchLen));
    const after = escapeHtml(pageText.slice(idx + matchLen));
    return `${before}<mark class="citation-highlight">${match}</mark>${after}`;
  }
}
