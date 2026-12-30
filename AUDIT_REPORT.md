# Application Audit Report

**Project:** Task & File Attachment Tracker API  
**Audit date:** 4 December 2026  
**Scope:** Source, tests, configuration, container, Nginx, IAM policy, GitHub Actions, dependency pins, and local data directory in this workspace. This is a static review; I did not run the application, its tests, a live AWS deployment, or a complete dependency scanner. No live AWS account, deployed host, or configured GitHub secrets were available for inspection.

## Executive summary

This is a compact FastAPI backend for task CRUD and file attachments. It supports a local JSON/disk mode and an AWS mode using DynamoDB and S3. It includes a Docker image, Nginx reverse proxy config, an IAM policy template, and a GitHub Actions workflow.

There is **no product UI** in this repository: no HTML/templates, frontend source, or usable JavaScript app. Swagger UI at `/docs` is the only included browser interface. The API has no authentication or authorization, so anyone who can reach it can read, change, upload to, and delete all tasks. For a public deployment, treat this as the first blocker.

**Highest-priority work:**

1. Add authentication and per-user authorization before exposing the API.
2. Upgrade the upload parsing stack: installed `python-multipart 0.0.20` and `starlette 0.41.3` are affected by current denial-of-service advisories relevant to multipart uploads.
3. Enforce request size limits before fully buffering/parsing uploads; validate file content, not just the client MIME header.
4. Repair attachment lifecycle consistency and make S3 deletion failures visible.
5. Connect the documented CloudWatch logging path and secure the public transport with HTTPS.
6. Add a real UI, API client integration, and production-grade pagination/search.

## What exists

| Area | Current implementation |
|---|---|
| API | FastAPI routes for health, task CRUD, attachment upload, and download URL generation |
| Models | Pydantic schemas; task status is `todo`, `in_progress`, or `done` |
| Local persistence | One JSON file for task metadata and files on local disk |
| AWS persistence | DynamoDB table keyed by `task_id`; S3 for attachment objects |
| Deployment | Python 3.12 slim Docker image, Nginx reverse proxy, EC2 instructions |
| CI/CD | GitHub Actions runs pytest and Docker build; main-branch push deploys over SSH |
| Tests | API lifecycle, validation, local attachment flow, and mocked AWS error/decimal behavior |

## Endpoint inventory

| Method and path | Purpose and behavior |
|---|---|
| `GET /health` | Returns `status`, storage mode, and region. It does not test DynamoDB or S3 connectivity. |
| `POST /tasks` | Creates a task. Requires title (1–120 chars); description defaults empty (up to 1,000 chars); status defaults to `todo`. Returns 201. |
| `GET /tasks` | Returns every task, sorted newest first. No pagination, filtering, or search. |
| `GET /tasks/{task_id}` | Reads one task; 404 if missing. |
| `PATCH /tasks/{task_id}` | Updates title, description, and/or status. Empty updates return 400; missing task returns 404. |
| `DELETE /tasks/{task_id}` | Deletes a task and attempts to remove its attachment. Returns 204. S3 delete failures are currently swallowed, so this may leave orphan files while returning success. |
| `POST /tasks/{task_id}/attachment` | Uploads a PDF, PNG, JPEG, or TXT based on declared MIME type; 5 MiB default max. Returns the updated task. |
| `GET /tasks/{task_id}/attachment` | Returns a short-lived S3 presigned URL or local download path. 404 if task/file is missing. |
| `GET /local-files/{key:path}` | Local-only file response. Hidden from OpenAPI; unavailable in AWS mode. It has no auth. |
| `GET /docs`, `GET /redoc`, `GET /openapi.json` | FastAPI-generated documentation/schema, exposed by default. |

Common error mapping is 400/404/413/415 for client conditions and 502 for backend errors. Backend exception text is included in 502 responses and may reveal AWS/service details.

## Security and vulnerability findings

### Critical for public use: no authentication or ownership checks

All task and attachment endpoints are unauthenticated. There is no user identity, owner field, authorization dependency, or tenant boundary. A caller can list all tasks, retrieve task details, change or delete any task, attach files, and obtain download URLs. Random UUIDs are not an access-control mechanism. Add identity and owner scoping before public access.

### High: vulnerable upload dependencies

The installed environment resolves:

- `python-multipart 0.0.20` from the direct pin in `requirements.txt`
- `starlette 0.41.3` as FastAPI's installed transitive dependency

The OSV/PyPI advisory database reports multipart denial-of-service issues that affect these versions. In particular, python-multipart versions before 0.0.26 have a multipart preamble/epilogue CPU exhaustion issue, and versions before 0.0.27 have unbounded part-header parsing. This app exposes an unauthenticated multipart upload endpoint. Upgrade to a currently patched release and re-audit the full resolved dependency tree. [python-multipart CVE-2026-40347](https://osv.dev/vulnerability/PYSEC-2026-3038), [python-multipart CVE-2026-42561](https://osv.dev/vulnerability/PYSEC-2026-3039)

Starlette versions through 0.47.1 also have a multipart large-file parsing denial-of-service issue. This application accepts multipart uploads up to 5 MiB by default, so the affected parser path is relevant. Upgrade to a patched Starlette release compatible with the chosen FastAPI version. [Starlette CVE-2025-54121](https://osv.dev/vulnerability/PYSEC-2026-1941)

Other current python-multipart advisories include a negative Content-Length memory buffering issue (fixed upstream in 0.0.31), quadratic query-string parsing (fixed in 0.0.30), and Content-Disposition parameter smuggling (fixed in 0.0.30). The query-string issue is conditional because this API currently uses multipart for uploads and does not define URL-encoded form endpoints. A full dependency scanner should confirm the final package set and applicable advisories. [CVE-2026-53540](https://osv.dev/vulnerability/CVE-2026-53540), [CVE-2026-53539](https://osv.dev/vulnerability/CVE-2026-53539), [CVE-2026-53537](https://osv.dev/vulnerability/CVE-2026-53537)

I could not run `pip-audit`: it is not installed in the project environment. These findings come from matching the installed/pinned versions to the advisories linked above, not from a completed automated scan.

### High: upload limits happen after buffering

The route calls `await file.read()` and only then checks `len(content)`. The 5 MiB check does not prevent the app from reading an arbitrarily large request into memory. The proxy's 6 MiB body limit offers some protection only when traffic must pass through that Nginx config; it does not protect direct/local exposure or malformed multipart parser work. Enforce request limits at the ingress and stream to bounded storage, rejecting excess data while reading.

### High: no real file validation

The allow-list trusts `UploadFile.content_type`, which is supplied by the client. It does not inspect magic bytes or parse the file. A non-image or executable payload can be uploaded while claiming `image/png` or `application/pdf`. Verify signatures/format, use safe download headers, consider malware scanning, and keep objects private.

### High: HTTP-only public ingress

Nginx listens on port 80 and the documented EC2 security group allows public HTTP. Presigned URLs and task data can be exposed over cleartext transport. Add HTTPS with managed certificates and redirect HTTP to HTTPS; ensure the cloud security group and DNS/TLS setup match.

### Medium: local file key containment check uses a string prefix

`LocalAttachmentStorage._resolve_key` checks `str(target).startswith(str(uploads_dir))`. A sibling path whose name begins with the uploads directory name can satisfy this test after traversal (for example, an `uploads-...` sibling). Use a path-relative containment check or an equivalent resolved-path boundary check. The route is only intended for local mode, but local mode can still be exposed by running the app on a reachable interface.

### Medium: service error detail is returned to clients

Storage exceptions are converted to HTTP 502 with their text. AWS error messages and backend details should be logged server-side with a correlation ID; return a generic client response.

### Medium: secrets and deployment supply chain

No hardcoded AWS access keys or passwords were found in the reviewed source/config files. `.env` is ignored, while `.env.example` uses placeholders. The workflow uses long-lived SSH key material in GitHub secrets, and actions are referenced by mutable version tags rather than immutable commit SHAs. Restrict workflow permissions, pin third-party actions to reviewed SHAs, prefer short-lived deployment credentials where feasible, and protect the deploy environment/branch.

### Conditional: file-serving range-header advisory

Starlette CVE-2025-62727 affects Starlette's `FileResponse` Range parsing. The current local download route returns a plain `Response`, and S3 downloads go directly to S3, so this specific vulnerable code path was not identified in this app. Keep it in the dependency re-audit because a later switch to `FileResponse`/static serving could expose it. [CVE-2025-62727](https://osv.dev/vulnerability/CVE-2025-62727)

## Data consistency and backend issues

- **Replacement leaks old objects:** each upload uses `tasks/{task_id}/{sanitized_filename}`. Uploading a different filename changes task metadata but does not delete the prior object. Reusing the same name silently overwrites it.
- **Partial upload can orphan objects:** S3 upload happens before DynamoDB metadata update. If DynamoDB fails, the object remains without a task reference.
- **Delete reports success when S3 cleanup fails:** `S3AttachmentStorage.delete` catches and logs errors without raising; the API still deletes the task and returns 204.
- **Delete/attach races:** the route reads a task, deletes the object, then deletes the row as separate operations. Concurrent uploads/deletes can leave stale metadata or files; no transactional workflow/reconciliation exists.
- **Local JSON is not safe for concurrent writers:** requests read and rewrite the whole JSON file without locking or atomic replacement. Concurrent writes can lose updates or corrupt the file.
- **Unbounded DynamoDB scan:** `GET /tasks` scans the entire table, paginates internally, loads all results, and sorts in memory. This increases latency/cost and cannot scale. Add a queryable index and paginated API contract.
- **Missing domain operations:** no explicit attachment delete/detach endpoint, no task ownership, no bulk operation, no search/filter/sort/pagination, and no upload status/retry/reconciliation flow.

## What is not connected or is incomplete

1. **No application UI:** no frontend app, templates, or API integration. The user-facing browser experience is Swagger only.
2. **CORS is not configured:** a separate-origin frontend cannot call the API from a browser until controlled CORS origins/methods/headers are configured.
3. **CloudWatch is claimed but not wired:** README architecture and IAM policy mention CloudWatch, but the GitHub Actions `docker run` command does not set Docker's `awslogs` driver/options, nor does the app configure a CloudWatch handler. The log permissions therefore appear unused.
4. **AWS resources are manual:** no Terraform/CDK/CloudFormation files provision VPC, EC2, S3, DynamoDB, role, bucket protections, TLS, or alarms. The IAM JSON has account and bucket placeholders.
5. **Health is not readiness:** `/health` returns success without touching DynamoDB/S3, so it cannot tell deployment or load balancers that dependencies are broken.
6. **No verified deployment state:** the workflow assumes an EC2 host, checkout directory, Docker, Nginx, and `/home/ubuntu/.env` already exist. These prerequisites are manual.
7. **No rollback/zero-downtime deployment:** workflow stops/removes the old container before starting the new one. A failed start leaves the service down.
8. **No dependency/security job:** CI runs tests and image build, but no vulnerability scan, lint/type/security scan, SBOM, image scan, or automated dependency update is configured.
9. **No production telemetry/operations:** no readiness probe, metrics, tracing, alarms, backup/restore plan, retention policy, or object lifecycle policy is present in repo config.

## Hard-coded values and configuration

| Value | Current location/use | Suggested next step |
|---|---|---|
| `ap-south-1` | config default, example env, test fixtures, IAM ARN region | Keep one environment setting; generate/validate IAM ARN from deployment variables. |
| `Tasks` | DynamoDB default, example env, IAM table ARN, README | Configure once and provision through IaC. |
| 5 MiB upload limit | config default/example env | Centralize and make ingress, parser, and application limits agree. |
| 60-second URL expiry | config default/example env | Validate allowed range at startup and configure by environment. |
| Allowed MIME list/status values | routes/models | Domain rules; okay as constants, but verify actual file formats and document API contract. |
| Local storage directory `.local_data` | config default | Configure per environment and ensure it is persistent/private where needed. |
| Nginx HTTP port 80 and upstream 127.0.0.1:8000 | infra/nginx.conf | Deployment-specific; parameterize or document and add TLS. |
| CI branch `main`, EC2 path, container name, ports | workflow | Use protected deployment environments and explicit environment config. |
| AWS bucket/account placeholders | IAM policy | Must be replaced before deployment; avoid wildcarding the whole account. |
| Runtime image `python:3.12-slim` | Dockerfile | Pin image digest/rebuild cadence and scan OS packages. |
| Documentation title/version | app/main.py | Update versioning as releases are made. |

No live secret was found in the files reviewed. The required deployment secret values could not be inspected because GitHub account settings are outside this workspace.

## Dependencies

### Direct pins in `requirements.txt`

| Package | Version | Role / note |
|---|---:|---|
| fastapi | 0.115.6 | HTTP API framework |
| uvicorn[standard] | 0.34.0 | ASGI server |
| boto3 | 1.35.90 | AWS SDK |
| python-multipart | 0.0.20 | Multipart upload parsing; vulnerable versions noted above |
| pydantic | 2.10.4 | Request/response validation |
| pytest | 8.3.4 | Test-only dependency; currently included in Docker install |
| httpx | 0.28.1 | Test client dependency; currently included in Docker install |

The local environment also resolves Starlette 0.41.3, Botocore 1.35.99, and other transitives. There is no Python lock file or hashes, so the resolved transitive tree can change over time even though the direct dependencies are pinned. `package-lock.json` is an empty Node lockfile; there is no Node app/package manifest, so it currently serves no purpose. Split runtime and development dependencies, produce a reproducible lock with hashes, and scan the actual container dependency set.

## Phase-wise improvement plan

### Phase 0 — Contain risk (before public use)

- Add authentication and per-user ownership checks to every task/attachment operation.
- Upgrade FastAPI/Starlette/python-multipart as a compatible set; run a full dependency audit.
- Put HTTPS in front of the service and close direct public access to the app container.
- Enforce upload size at proxy/server/parser boundaries; stream bounded uploads.
- Validate file signatures; return generic storage errors.
- Fix local path containment and make S3 delete failures observable.

### Phase 1 — Backend correctness and scale

- Add unique object keys and explicit attachment replacement/delete semantics.
- Implement compensating cleanup/reconciliation for failed metadata writes and orphan objects.
- Replace DynamoDB scan with query/index and paginated/filterable endpoints.
- Make local persistence atomic and safe for concurrent writes, or use local SQLite for dev.
- Validate all settings at startup (region, URL expiry, upload limits, log level, required AWS values).
- Add health/liveness and dependency readiness endpoints separately.

### Phase 2 — UI and API integration

- Choose a frontend stack and implement task list/detail/edit/create/delete screens.
- Add attachment upload, progress, validation feedback, download, and remove/replace flows.
- Define CORS for exact UI origins; consume generated OpenAPI types/client if useful.
- Add loading, empty, error, confirmation, and mobile/responsive states.

### Phase 3 — Deployment and operations

- Provision AWS with Terraform/CDK/CloudFormation, including private S3, encryption, bucket policy, DynamoDB, least-privilege IAM, VPC/security groups, TLS, and backups.
- Wire CloudWatch logging explicitly; add alarms, metrics, and request correlation IDs.
- Change deployment to health-check before cutover and retain a rollback image/revision.
- Pin GitHub Actions by commit SHA, restrict workflow permissions, protect production deploys, and prefer short-lived credentials.
- Add dependency/image scanning, SBOM output, automated update PRs, and a documented backup/restore process.

### Phase 4 — Product hardening

- Add pagination/search/filter/sort and define retention/attachment-size policies.
- Add audit logs for changes and downloads, observability dashboards, rate limiting, abuse controls, and operational runbooks.
- Review accessibility, keyboard navigation, responsive layouts, and UI design consistency once the frontend exists.

## Evidence and limitations

The repository includes API tests, but I did not run tests or alter source code. `pip-audit` is absent, and this report is not a live penetration test or AWS/IAM policy simulator result. Re-run a complete dependency scan after upgrading and validate the deployed cloud config before release. The dependency advisory links above are from OSV's PyPI advisory database and are date-sensitive.

