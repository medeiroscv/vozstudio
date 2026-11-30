import json
import os
import tempfile
import time

import boto3
import psycopg
import redis
import requests
from botocore.client import Config

queue = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
db = os.environ["DATABASE_URL"]
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"], config=Config(signature_version="s3v4"), region_name="us-east-1")
bucket = os.environ["S3_BUCKET"]


def run(job):
    job_id = job["id"]
    if queue.get(f"vozstudio:cancel:{job_id}"):
        return
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE jobs SET status='processing',updated_at=now() WHERE id=%s AND status='queued'", (job_id,))
    audio_key = job.get("voice_key")
    files = None
    temp_path = None
    try:
        if queue.get(f"vozstudio:cancel:{job_id}"):
            return
        if audio_key:
            ref = s3.get_object(Bucket=bucket, Key=audio_key)["Body"].read()
            suffix = os.path.splitext(audio_key)[-1] or ".wav"
            handle = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            handle.write(ref); handle.close()
            temp_path = handle.name
            files = {"reference": open(temp_path, "rb")}
        data = {"text": job["text"], "exaggeration": job["exaggeration"], "temperature": job["temperature"], "cfg_weight": job["cfg_weight"]}
        response = requests.post(os.environ["TTS_URL"] + "/generate", data=data, files=files, timeout=900)
        response.raise_for_status()
        if queue.get(f"vozstudio:cancel:{job_id}"):
            return
        output_key = f"audio/{job_id}.wav"
        s3.put_object(Bucket=bucket, Key=output_key, Body=response.content, ContentType="audio/wav")
        with psycopg.connect(db) as conn:
            conn.execute("UPDATE jobs SET status='completed',audio_key=%s,updated_at=now() WHERE id=%s AND status <> 'cancelled'", (output_key, job_id))
    except Exception as exc:
        with psycopg.connect(db) as conn:
            conn.execute("UPDATE jobs SET status='failed',error=%s,updated_at=now() WHERE id=%s AND status <> 'cancelled'", (str(exc)[:500], job_id))
        print(json.dumps({"event": "generation_failed", "job_id": job_id, "error": str(exc)[:300]}), flush=True)
    finally:
        if files:
            files["reference"].close()
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


print(json.dumps({"event": "worker_started"}), flush=True)
while True:
    item = queue.blpop("vozstudio:jobs", timeout=int(os.environ.get("POLL_TIMEOUT", "5")))
    if not item:
        continue
    try:
        run(json.loads(item[1]))
    except Exception as exc:
        print(json.dumps({"event": "worker_error", "error": str(exc)[:300]}), flush=True)
        time.sleep(2)


