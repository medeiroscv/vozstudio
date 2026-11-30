import json
import os
import re
import subprocess
import tempfile
import time

import boto3
import psycopg
import redis
import requests
from botocore.client import Config

queue = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
db = os.environ["DATABASE_URL"]
s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3_ENDPOINT"],
    aws_access_key_id=os.environ["S3_ACCESS_KEY"],
    aws_secret_access_key=os.environ["S3_SECRET_KEY"],
    config=Config(signature_version="s3v4"),
    region_name="us-east-1",
)
bucket = os.environ["S3_BUCKET"]


def word_count(text):
    return len(re.findall(r"\w+", text, flags=re.UNICODE))


def audio_duration(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


def run(job):
    job_id = job["id"]
    if queue.get(f"vozstudio:cancel:{job_id}"):
        return
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE jobs SET status='processing',updated_at=now() WHERE id=%s AND status='queued'", (job_id,))
    voice_key = job.get("voice_key")
    files = None
    reference_path = None
    raw_path = None
    processed_path = None
    try:
        if queue.get(f"vozstudio:cancel:{job_id}"):
            return
        if voice_key:
            ref = s3.get_object(Bucket=bucket, Key=voice_key)["Body"].read()
            suffix = os.path.splitext(voice_key)[-1] or ".wav"
            handle = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            handle.write(ref)
            handle.close()
            reference_path = handle.name
            files = {"reference": open(reference_path, "rb")}
        data = {
            "text": job["text"],
            "exaggeration": job["exaggeration"],
            "temperature": job["temperature"],
            "cfg_weight": job["cfg_weight"],
        }
        response = requests.post(
            os.environ["TTS_URL"] + "/generate",
            data=data,
            files=files,
            timeout=1800,
        )
        response.raise_for_status()
        if queue.get(f"vozstudio:cancel:{job_id}"):
            return

        raw_file = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        raw_file.write(response.content)
        raw_file.close()
        raw_path = raw_file.name
        final_path = raw_path
        speed_mode = job.get("speed_mode", "model")
        applied_speed = 1.0

        if speed_mode == "manual":
            applied_speed = float(job.get("speed", 1.0))
        elif speed_mode == "match_reference":
            reference_words = word_count(job.get("voice_transcript", ""))
            target_words = word_count(job["text"])
            if not reference_path or not reference_words or not target_words:
                raise ValueError("A transcrição e a amostra da voz são necessárias para acompanhar o ritmo.")
            reference_rate = reference_words / audio_duration(reference_path)
            target_duration = target_words / reference_rate
            applied_speed = audio_duration(raw_path) / target_duration
            applied_speed = max(0.75, min(1.25, applied_speed))

        original_key = f"audio/original/{job_id}.wav"
        s3.put_object(Bucket=bucket, Key=original_key, Body=response.content, ContentType="audio/wav")
        if abs(applied_speed - 1.0) >= 0.01:
            output_file = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            output_file.close()
            processed_path = output_file.name
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error", "-i", raw_path,
                    "-filter:a", f"atempo={applied_speed:.5f}",
                    "-c:a", "pcm_s16le", processed_path,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            final_path = processed_path

        with open(final_path, "rb") as audio_file:
            final_audio = audio_file.read()
        output_key = f"audio/{job_id}.wav"
        s3.put_object(Bucket=bucket, Key=output_key, Body=final_audio, ContentType="audio/wav")
        with psycopg.connect(db) as conn:
            conn.execute(
                "UPDATE jobs SET status='completed',audio_key=%s,original_audio_key=%s,applied_speed=%s,updated_at=now() WHERE id=%s AND status <> 'cancelled'",
                (output_key, original_key, applied_speed, job_id),
            )
    except Exception as exc:
        with psycopg.connect(db) as conn:
            conn.execute("UPDATE jobs SET status='failed',error=%s,updated_at=now() WHERE id=%s AND status <> 'cancelled'", (str(exc)[:500], job_id))
        print(json.dumps({"event": "generation_failed", "job_id": job_id, "error": str(exc)[:300]}), flush=True)
    finally:
        if files:
            files["reference"].close()
        for path in (reference_path, raw_path, processed_path):
            if path and os.path.exists(path):
                os.remove(path)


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
