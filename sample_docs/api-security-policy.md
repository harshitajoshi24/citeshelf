# API Security & Access Control Policy

Classification: Internal Engineering Standard | Version: 2.4

## 1. Authentication & Session Storage

All user passwords must be hashed using PBKDF2-HMAC-SHA256 with a unique 16-byte random salt and at least 210,000 iterations. Password verification must use constant-time comparison to prevent timing attacks.

Session tokens are generated with 256 bits of cryptographic entropy and transmitted in `HttpOnly`, `SameSite=Lax` cookies (with the `Secure` attribute enforced in production). Raw session tokens are never stored in the database; only their SHA-256 digest is persisted so read-only database exposure cannot hijack active sessions.

---page---

## 2. Workspace Role-Based Access Control (RBAC)

CiteShelf enforces strict tenant isolation across all queries, documents, and citations. Every API route verifies membership in the requested workspace before reading or writing records.

Three workspace roles are defined:
- **Owner:** Full control over workspace settings, member invitations, role changes, audit logs, documents, and queries. At least one owner must remain in every workspace.
- **Editor:** Can upload new documents, trigger ingestion, delete obsolete documents, and ask cited questions. Cannot invite members or modify roles.
- **Viewer:** Read-only access to indexed documents, page previews, citations, conversations, and usage metrics.

---page---

## 3. Upload Validation & Rate Limiting

Uploaded files are restricted to `.pdf`, `.md`, `.markdown`, and `.txt` formats with a default 25 MB size ceiling. File names are sanitized to eliminate path traversal segments, and PDF payloads undergo magic-header validation (`%PDF-`) before entering storage.

All API endpoints apply a sliding-window rate limit of 60 requests per minute per client IP. Streaming query routes apply a tighter limit of 20 requests per minute per user and enforce each workspace's daily token quota before invoking retrieval or generation.
