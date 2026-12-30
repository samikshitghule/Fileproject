# Task & File Attachment Tracker API (AWS Cloud Project)

An end-to-end containerized FastAPI application (with a built-in web UI) that stores task metadata in **Amazon DynamoDB** and attachments in a **private Amazon S3 bucket**, deployed on **EC2 with Docker + Nginx** inside a custom **VPC**, secured with a least-privilege **EC2 IAM Role** and **API Key** auth, observed via **CloudWatch Logs**, and automated with **GitHub Actions**.

## Architecture

```mermaid
flowchart LR
    Client["Browser UI / Postman"] -->|HTTP/HTTPS| Nginx["Nginx Reverse Proxy (EC2 Public Subnet)"]
    Nginx -->|127.0.0.1:8000| App["FastAPI + Web UI Container (Docker)"]
    App -->|IAM Role / boto3| DDB["Amazon DynamoDB (Tasks Table)"]
    App -->|IAM Role / boto3| S3["Amazon S3 (Private Bucket)"]
    App -->|awslogs driver| CW["Amazon CloudWatch Logs"]
```

### Engineering & Security Highlights
* **Built-in Web UI + OpenAPI Docs:** Serve a single-page dashboard at `/` and interactive API docs at `/docs`.
* **Private S3 + Presigned URLs:** Bucket keeps **Block all public access** enabled; clients upload via streamed chunk limits + magic-byte validation (`PDF`, `PNG`, `JPEG`, `TXT`) and download via 60s presigned URLs.
* **Lifecycle Safety:** Unique per-upload S3 keys (`tasks/{task_id}/{uuid}_{filename}`), compensating S3 cleanup if DynamoDB writes fail, automatic removal of superseded attachments, and explicit `DELETE /tasks/{task_id}/attachment`.
* **Zero Hardcoded AWS Keys:** Uses an **EC2 IAM Role** scoped to S3, DynamoDB, and CloudWatch Logs, plus optional `X-API-Key` / Bearer auth (`API_KEY`) and `X-Request-ID` correlation IDs on all responses.
* **Liveness & Readiness Probes:** `/health` checks process liveness; `/ready` verifies DynamoDB and S3 (or local storage) connectivity.

---

## 1. Run Locally (Zero AWS Required)

By default (`STORAGE_MODE=local`), the app stores tasks atomically in `.local_data/tasks.json` and attachments in `.local_data/uploads/`.

```powershell
python -m venv .venv
.\.venv\Scripts\uvicorn.exe app.main:app --reload
```

Open **`http://127.0.0.1:8000/`** for the web UI or **`http://127.0.0.1:8000/docs`** for Swagger UI.

Run tests:
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## 2. Deploy to AWS (`ap-south-1` Mumbai)

### A. Create Private S3 Bucket & DynamoDB Table
1. **S3:** Create a bucket (keep **Block all public access** ON).
2. **DynamoDB:** Create table `Tasks` with partition key `task_id` (`String`), On-Demand capacity.

### B. Create Least-Privilege IAM Role
1. Replace `YOUR_BUCKET_NAME` and `YOUR_ACCOUNT_ID` in [infra/iam-ec2-policy.json](infra/iam-ec2-policy.json).
2. Create an IAM Policy from that JSON, then create an **EC2 IAM Role** and attach the policy.

### C. Create Custom VPC & Security Groups
1. Create a VPC (`10.0.0.0/16`), one **Public Subnet** (`10.0.1.0/24`), and an **Internet Gateway** attached to the public route table (`0.0.0.0/0 -> IGW`).
2. Create Security Group `ec2-sg`:
   * Inbound: `22` (SSH) from **My IP only**; `80` (HTTP) and `443` (HTTPS, when domain/Certbot is configured) from `0.0.0.0/0`.

### D. Launch EC2 & Run Docker + Nginx + CloudWatch
1. Launch an **Ubuntu 24.04 LTS** Free-Tier EC2 instance in your public subnet, auto-assign public IP, attach `ec2-sg`, and attach your **EC2 IAM Role**.
2. SSH in, install Docker & Nginx, clone your repo, and create `/home/ubuntu/.env` from [.env.example](.env.example) (`STORAGE_MODE=aws` and a strong random `API_KEY`).
3. Build and run with CloudWatch logging enabled:
   ```bash
   docker build -t task-tracker:latest .
   docker run -d \
     --name task-api \
     --restart unless-stopped \
     --env-file /home/ubuntu/.env \
     --log-driver=awslogs \
     --log-opt awslogs-region=ap-south-1 \
     --log-opt awslogs-group=/aws/ec2/task-tracker \
     --log-opt awslogs-create-group=true \
     -p 127.0.0.1:8000:8000 \
     task-tracker:latest
   ```
4. Copy [infra/nginx.conf](infra/nginx.conf) to `/etc/nginx/sites-available/task-tracker`, enable it, and reload Nginx.

---

## 3. Troubleshooting Log

| Issue Tested | Symptom Observed | Root Cause Found | Fix Applied |
| :--- | :--- | :--- | :--- |
| Removed `s3:PutObject` from IAM Role | `POST /tasks/{id}/attachment` returned `502` | `AccessDenied` (`403`) in container/CloudWatch logs | Restored scoped `s3:PutObject` on `bucket/tasks/*` |
| Bound container to wrong port / stopped container | Nginx returned `502 Bad Gateway` | `ss -tlnp` & `/var/log/nginx/error.log` showed upstream connection refused | Matched container port `8000` to Nginx `proxy_pass` |

---

## 4. Resume Bullets (Ready to Tailor)
* Built and containerized a **FastAPI** task and attachment tracking service backed by **Amazon DynamoDB** and a private **Amazon S3** bucket using **Docker** and **Nginx** on **EC2** inside a custom **VPC**.
* Secured storage access with a least-privilege **EC2 IAM Role** (zero hardcoded credentials), short-lived **S3 presigned URLs**, chunk-bounded upload limits, magic-byte validation, and `X-API-Key` authentication.
* Automated unit testing, container builds, **CloudWatch Logs** (`awslogs`) shipping, and health-checked EC2 rollouts with automatic image rollback via **GitHub Actions**.

---

## 5. Cost Guardrail / Cleanup Checklist
* Terminate the EC2 instance when finished testing.
* Verify **0 unattached Elastic IPs** and **0 NAT Gateways**.
* Keep your AWS Budget alert active.
