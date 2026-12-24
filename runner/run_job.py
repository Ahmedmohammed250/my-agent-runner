import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests


DEFAULT_CALLBACK = "https://unified-personal-ai-agent.unified-ai-agent.workers.dev/jobs/callback"
DEFAULT_ARCHIVE_ITEM = "mustafa-ismail-quran-videos-full"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def post_callback(callback_url: str, secret: str, payload: dict) -> None:
    if not callback_url:
        print("No callback_url configured; skipping callback.")
        return
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
        headers["X-Callback-Secret"] = secret
    try:
        r = requests.post(callback_url, json=payload, headers=headers, timeout=20)
        print(f"Callback status: {r.status_code} {r.text[:300]}")
    except Exception as exc:
        print(f"Callback failed: {exc}")


def upload_to_archive(file_path: Path, item_id: str, remote_name: str | None = None) -> str | None:
    ak = os.environ.get("ARCHIVE_ACCESS_KEY", "").strip()
    sk = os.environ.get("ARCHIVE_SECRET_KEY", "").strip()
    if not ak or not sk:
        print("Archive.org keys missing; skipping upload.")
        return None
    target_name = remote_name or file_path.name
    url = f"https://s3.us.archive.org/{item_id}/{target_name}"
    headers = {
        "Authorization": f"LOW {ak}:{sk}",
        "x-archive-auto-make-bucket": "1",
        "x-archive-meta-mediatype": "movies",
    }
    with file_path.open("rb") as fh:
        r = requests.put(url, data=fh, headers=headers, timeout=600)
    if r.status_code in (200, 201):
        return f"https://archive.org/download/{item_id}/{target_name}"
    print(f"Archive.org upload failed ({r.status_code}): {r.text[:300]}")
    return None


def get_brain_tracker() -> tuple[dict, str | None]:
    repo = os.environ.get("BRAIN_REPO", "Ahmedmohammed250/my-agent-brain").strip()
    token = os.environ.get("BRAIN_TOKEN", "").strip()
    if not repo or not token:
        return {}, None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    r = requests.get(f"https://api.github.com/repos/{repo}/contents/TRACKER.json", headers=headers, timeout=15)
    if r.status_code != 200:
        return {}, None
    data = r.json()
    content = base64.b64decode(data["content"]).decode("utf-8")
    return json.loads(content), data["sha"]


def run_cpu_job(job_id: str, command: str, archive_item: str) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix=f"job_{job_id}_"))
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=3600,
        )
        uploaded_urls = []
        # Auto-upload any generated media files in workdir/out if Archive.org keys exist
        out_dir = workdir / "out"
        if out_dir.exists():
            for fp in sorted(out_dir.iterdir()):
                if fp.is_file() and fp.stat().st_size > 0:
                    url = upload_to_archive(fp, archive_item, f"{job_id}_{fp.name}")
                    if url:
                        uploaded_urls.append(url)
                    fp.unlink(missing_ok=True)
        status = "completed" if proc.returncode == 0 else "failed"
        return {
            "job_id": job_id,
            "job_type": "cpu",
            "status": status,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "")[-3000:],
            "stderr": (proc.stderr or "")[-1500:],
            "archive_urls": uploaded_urls,
            "finished_at": utc_now(),
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_gpu_job(job_id: str, command: str, archive_item: str, callback_url: str) -> dict:
    username = os.environ.get("KAGGLE_USERNAME", "").strip()
    key = os.environ.get("KAGGLE_KEY", "").strip()
    if not username or not key:
        return {
            "job_id": job_id,
            "job_type": "gpu",
            "status": "needs_secrets",
            "stdout": "",
            "stderr": "Missing KAGGLE_USERNAME or KAGGLE_KEY in GitHub Secrets.",
            "finished_at": utc_now(),
        }

    kdir = Path(tempfile.mkdtemp(prefix=f"kaggle_{job_id}_"))
    try:
        slug = f"agent-gpu-{job_id.lower().replace('_', '-')[:28]}"
        metadata = {
            "id": f"{username}/{slug}",
            "title": slug,
            "code_file": "run.py",
            "language": "python",
            "kernel_type": "script",
            "is_private": True,
            "enable_gpu": True,
            "enable_internet": True,
            "dataset_sources": [],
            "competition_sources": [],
            "kernel_sources": [],
        }
        (kdir / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

        cb_secret = os.environ.get("CALLBACK_SECRET", "")
        ak = os.environ.get("ARCHIVE_ACCESS_KEY", "")
        sk = os.environ.get("ARCHIVE_SECRET_KEY", "")
        script_body = f'''import json, os, shutil, subprocess, requests
from pathlib import Path

JOB_ID = {json.dumps(job_id)}
CMD = {json.dumps(command)}
ARCHIVE_ITEM = {json.dumps(archive_item)}
CALLBACK_URL = {json.dumps(callback_url)}
CALLBACK_SECRET = {json.dumps(cb_secret)}
AK = {json.dumps(ak)}
SK = {json.dumps(sk)}

out_dir = Path("/kaggle/working/out")
out_dir.mkdir(parents=True, exist_ok=True)

proc = subprocess.run(CMD, shell=True, cwd="/kaggle/working", capture_output=True, text=True)
urls = []
if AK and SK:
    for fp in sorted(out_dir.iterdir()):
        if fp.is_file() and fp.stat().st_size > 0:
            r = requests.put(
                f"https://s3.us.archive.org/{{ARCHIVE_ITEM}}/{{JOB_ID}}_{{fp.name}}",
                data=fp.open("rb"),
                headers={{"Authorization": f"LOW {{AK}}:{{SK}}", "x-archive-auto-make-bucket": "1"}},
                timeout=600,
            )
            if r.status_code in (200, 201):
                urls.append(f"https://archive.org/download/{{ARCHIVE_ITEM}}/{{JOB_ID}}_{{fp.name}}")
            fp.unlink(missing_ok=True)

payload = {{
    "job_id": JOB_ID,
    "job_type": "gpu",
    "status": "completed" if proc.returncode == 0 else "failed",
    "returncode": proc.returncode,
    "stdout": (proc.stdout or "")[-3000:],
    "stderr": (proc.stderr or "")[-1500:],
    "archive_urls": urls,
}}
headers = {{"Content-Type": "application/json"}}
if CALLBACK_SECRET:
    headers["Authorization"] = f"Bearer {{CALLBACK_SECRET}}"
    headers["X-Callback-Secret"] = CALLBACK_SECRET
requests.post(CALLBACK_URL, json=payload, headers=headers, timeout=20)
'''
        (kdir / "run.py").write_text(script_body, encoding="utf-8")

        push = subprocess.run(
            ["kaggle", "kernels", "push", "-p", str(kdir)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {
            "job_id": job_id,
            "job_type": "gpu",
            "status": "dispatched_to_kaggle" if push.returncode == 0 else "failed",
            "returncode": push.returncode,
            "kaggle_kernel": f"{username}/{slug}",
            "stdout": (push.stdout or "")[-2000:],
            "stderr": (push.stderr or "")[-1000:],
            "finished_at": utc_now(),
        }
    finally:
        shutil.rmtree(kdir, ignore_errors=True)


def run_publish_job(job_id: str, archive_item: str) -> dict:
    item = archive_item or DEFAULT_ARCHIVE_ITEM
    tracker, _ = get_brain_tracker()
    already_posted = set(tracker.get("published_files", [])) if isinstance(tracker, dict) else set()

    meta_res = requests.get(f"https://archive.org/metadata/{item}", timeout=20)
    if meta_res.status_code != 200:
        return {
            "job_id": job_id,
            "job_type": "publish",
            "status": "failed",
            "stderr": f"Failed to fetch Archive.org metadata for {item} ({meta_res.status_code})",
            "finished_at": utc_now(),
        }

    files = meta_res.json().get("files", [])
    mp4s = [f["name"] for f in files if f.get("name", "").lower().endswith(".mp4")]
    next_file = next((name for name in mp4s if f"{item}/{name}" not in already_posted), None)
    if not next_file:
        return {
            "job_id": job_id,
            "job_type": "publish",
            "status": "completed",
            "stdout": f"No unposted .mp4 files left in Archive.org item '{item}'.",
            "finished_at": utc_now(),
        }

    video_url = f"https://archive.org/download/{item}/{next_file}"
    published = []
    errors = []

    fb_page = os.environ.get("FB_PAGE_ID", "").strip()
    fb_token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if fb_page and fb_token:
        r = requests.post(
            f"https://graph.facebook.com/v21.0/{fb_page}/videos",
            data={
                "access_token": fb_token,
                "file_url": video_url,
                "title": Path(next_file).stem,
                "description": f"من أرشيف {item}",
            },
            timeout=60,
        )
        if r.status_code == 200:
            vid_id = r.json().get("id")
            published.append({"platform": "facebook", "id": vid_id, "url": f"https://www.facebook.com/{fb_page}/videos/{vid_id}"})
        else:
            errors.append(f"Facebook error ({r.status_code}): {r.text[:200]}")

    yt_cid = os.environ.get("YT_CLIENT_ID", "").strip()
    yt_sec = os.environ.get("YT_CLIENT_SECRET", "").strip()
    yt_ref = os.environ.get("YT_REFRESH_TOKEN", "").strip()
    if yt_cid and yt_sec and yt_ref:
        tmp_video = Path(tempfile.gettempdir()) / f"{job_id}.mp4"
        try:
            tok_r = requests.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": yt_cid,
                    "client_secret": yt_sec,
                    "refresh_token": yt_ref,
                    "grant_type": "refresh_token",
                },
                timeout=20,
            )
            access_token = tok_r.json().get("access_token")
            if not access_token:
                errors.append(f"YouTube token refresh failed: {tok_r.text[:200]}")
            else:
                with requests.get(video_url, stream=True, timeout=300) as dl:
                    dl.raise_for_status()
                    with tmp_video.open("wb") as fh:
                        for chunk in dl.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                fh.write(chunk)
                init_r = requests.post(
                    "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json; charset=UTF-8",
                    },
                    json={
                        "snippet": {
                            "title": Path(next_file).stem[:95],
                            "description": f"من أرشيف {item}",
                            "categoryId": "22",
                        },
                        "status": {"privacyStatus": "public"},
                    },
                    timeout=30,
                )
                upload_url = init_r.headers.get("Location")
                if not upload_url:
                    errors.append(f"YouTube init failed ({init_r.status_code}): {init_r.text[:200]}")
                else:
                    with tmp_video.open("rb") as fh:
                        up_r = requests.put(upload_url, data=fh, headers={"Content-Type": "video/mp4"}, timeout=600)
                    if up_r.status_code in (200, 201):
                        yt_id = up_r.json().get("id")
                        published.append({"platform": "youtube", "id": yt_id, "url": f"https://youtu.be/{yt_id}"})
                    else:
                        errors.append(f"YouTube upload failed ({up_r.status_code}): {up_r.text[:200]}")
        finally:
            tmp_video.unlink(missing_ok=True)

    return {
        "job_id": job_id,
        "job_type": "publish",
        "status": "completed" if published or not errors else "failed",
        "archive_key": f"{item}/{next_file}",
        "archive_urls": [video_url],
        "published": published,
        "stdout": f"Next unposted video: {video_url}",
        "stderr": "\n".join(errors),
        "finished_at": utc_now(),
    }


def run_web_ai_job(job_id: str, command: str, archive_item: str) -> dict:
    """Modular Playwright headless-browser handler for web-only AI tools (Instinct, Muse, etc.).
    Expects WEB_AI_COOKIES_JSON (from encrypted Secret Vault / GitHub Secrets) and saves output to Archive.org.
    """
    cookies_raw = os.environ.get("WEB_AI_COOKIES_JSON", "").strip()
    if not cookies_raw:
        return {
            "job_id": job_id,
            "job_type": "web_ai",
            "status": "needs_secrets",
            "stderr": "Missing WEB_AI_COOKIES_JSON secret (upload session cookies via /vault).",
            "finished_at": utc_now(),
        }
    return run_cpu_job(job_id, command, archive_item)


def main() -> int:
    event_name = os.environ.get("EVENT_NAME", "workflow_dispatch")
    job_id = os.environ.get("JOB_ID", "").strip() or f"job-{int(time.time())}"
    job_type = os.environ.get("JOB_TYPE", "").strip().lower()
    if event_name == "schedule" or not job_type:
        job_type = "publish" if event_name == "schedule" else "cpu"
    command = os.environ.get("JOB_COMMAND", "").strip() or "echo 'cloud-runner ready' && uname -a"
    archive_item = os.environ.get("ARCHIVE_ITEM", "").strip() or DEFAULT_ARCHIVE_ITEM
    callback_url = os.environ.get("CALLBACK_URL", "").strip() or DEFAULT_CALLBACK
    callback_secret = os.environ.get("CALLBACK_SECRET", "").strip()

    print(f"Running cloud job id={job_id} type={job_type} event={event_name}")
    if job_type == "gpu":
        result = run_gpu_job(job_id, command, archive_item, callback_url)
    elif job_type == "publish":
        result = run_publish_job(job_id, archive_item)
    elif job_type == "web_ai":
        result = run_web_ai_job(job_id, command, archive_item)
    else:
        result = run_cpu_job(job_id, command, archive_item)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    post_callback(callback_url, callback_secret, result)
    return 0 if result.get("status") != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
