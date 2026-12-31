# Incident Response & Reliability Runbook

Last reviewed: October 2026 | Owner: Platform SRE

## 1. Severity Definitions

**SEV-1 (Critical):** Complete service outage, data corruption, or authentication failure affecting more than 25% of active workspaces. Target acknowledgement time is 5 minutes, with continuous status page updates every 15 minutes until mitigation.

**SEV-2 (Major):** Significant latency degradation (p95 above 1,800 ms for 10 consecutive minutes) or ingestion queue stalls preventing document indexing. Target acknowledgement time is 15 minutes, with status updates every 30 minutes.

**SEV-3 (Minor):** Isolated feature regression, non-blocking UI defects, or elevated single-tenant retry rates with no data loss. Target acknowledgement time is 4 business hours.

---page---

## 2. Escalation & Containment Procedure

When an alert fires, the primary on-call engineer opens a dedicated incident channel, records the start timestamp in UTC, and assigns an Incident Commander (IC). Before attempting code fixes, prioritize containment: enable read-only mode for high-load ingestion workers, roll back the latest container digest if the error spike began within 20 minutes of deployment, or pause failing webhook consumers.

If the ingestion queue depth exceeds 500 pending jobs for more than 10 minutes, inspect worker thread saturation and verify SQLite WAL checkpoint size. Failed jobs automatically retry up to 3 times with bounded delay before moving to permanent failed state with the truncated error message saved for inspection.

---page---

## 3. Recovery Verification & Post-Incident Review

Before closing any SEV-1 or SEV-2 incident, verify three signals remain healthy for 15 continuous minutes: API `/api/ready` returns HTTP 200, error rate remains below 0.5%, and end-to-end query latency p95 stays under 700 ms.

Every SEV-1 and SEV-2 incident requires a blameless post-incident review published within 72 hours. Action items must include a concrete owner, due date, and regression test or alert threshold update.
