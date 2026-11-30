import base64
import json
import os
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated

import boto3
import psycopg
import redis
from botocore.client import Config
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

app = FastAPI(title="Voz Studio API", version="0.1.0", description="API do estúdio Voz Studio AI")
security = HTTPBasic()
DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ["REDIS_URL"]
S3_BUCKET = os.environ.get("S3_BUCKET", "vozstudio")


def authorized(credentials: Annotated[HTTPBasicCredentials, Depends(security)]):
    user_ok = secrets.compare_digest(credentials.username.encode(), os.environ["STUDIO_USER"].encode())
    pass_ok = secrets.compare_digest(credentials.password.encode(), os.environ["STUDIO_PASSWORD"].encode())
    if not (user_ok and pass_ok):
        raise HTTPException(status_code=401, detail="Credenciais inválidas", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def s3_client():
    return boto3.client(
        "s3", endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        config=Config(signature_version="s3v4"), region_name="us-east-1",
    )


def init_storage():
    client = s3_client()
    for attempt in range(30):
        try:
            buckets = [item["Name"] for item in client.list_buckets().get("Buckets", [])]
            if S3_BUCKET not in buckets:
                client.create_bucket(Bucket=S3_BUCKET)
            return
        except Exception:
            if attempt == 29:
                raise
            time.sleep(2)


@app.on_event("startup")
def startup():
    for attempt in range(30):
        try:
            with psycopg.connect(DATABASE_URL) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        original_text TEXT NOT NULL,
                        prepared_text TEXT NOT NULL,
                        voice_key TEXT,
                        status TEXT NOT NULL,
                        audio_key TEXT,
                        error TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS voices (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        reference_key TEXT NOT NULL,
                        consent_confirmed BOOLEAN NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """)
            redis.Redis.from_url(REDIS_URL).ping()
            init_storage()
            return
        except Exception:
            if attempt == 29:
                raise
            time.sleep(2)


class JobInput(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    voice_id: str | None = None
    exaggeration: float = Field(default=0.5, ge=0.25, le=2.0)
    temperature: float = Field(default=0.8, ge=0.05, le=5.0)
    cfg_weight: float = Field(default=0.5, ge=0.2, le=1.0)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/openapi.json")
def openapi():
    return app.openapi()


@app.get("/voices")
def list_voices(user: Annotated[str, Depends(authorized)]):
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute("SELECT id,name,created_at FROM voices ORDER BY created_at DESC").fetchall()
    return [{"id": row[0], "name": row[1], "created_at": row[2].isoformat()} for row in rows]


@app.post("/voices")
async def add_voice(
    user: Annotated[str, Depends(authorized)],
    name: str,
    consent_confirmed: bool,
    audio: UploadFile = File(...),
):
    if not consent_confirmed:
        raise HTTPException(400, "Confirme que tem autorização para usar esta voz.")
    ext = (audio.filename or "").lower().rsplit(".", 1)[-1]
    if ext not in {"wav", "mp3", "flac", "m4a"}:
        raise HTTPException(415, "Envie WAV, MP3, FLAC ou M4A.")
    data = await audio.read(25 * 1024 * 1024 + 1)
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "A amostra deve ter até 25 MB.")
    voice_id = str(uuid.uuid4())
    key = f"voices/{voice_id}/reference.{ext}"
    s3_client().put_object(Bucket=S3_BUCKET, Key=key, Body=data, ContentType=audio.content_type or "application/octet-stream")
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute("INSERT INTO voices(id,name,reference_key,consent_confirmed) VALUES(%s,%s,%s,true)", (voice_id, name[:120], key))
    return {"id": voice_id, "name": name}


@app.post("/jobs", status_code=202)
def create_job(payload: JobInput, user: Annotated[str, Depends(authorized)], idempotency_key: str | None = None):
    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key)) if idempotency_key else str(uuid.uuid4())
    voice_key = None
    if payload.voice_id:
        with psycopg.connect(DATABASE_URL) as conn:
            row = conn.execute("SELECT reference_key FROM voices WHERE id=%s", (payload.voice_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Voz não encontrada.")
        voice_key = row[0]
    values = payload.model_dump()
    # The original and prepared text are kept separate. Text normalization is intentionally opt-in/pending.
    with psycopg.connect(DATABASE_URL) as conn:
        existing = conn.execute("SELECT id,status FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if existing:
            return {"id": existing[0], "status": existing[1], "duplicate": True}
        conn.execute(
            "INSERT INTO jobs(id,original_text,prepared_text,voice_key,status) VALUES(%s,%s,%s,%s,'queued')",
            (job_id, payload.text, payload.text, voice_key),
        )
    queue = redis.Redis.from_url(REDIS_URL)
    queue.rpush("vozstudio:jobs", json.dumps({"id": job_id, **values, "voice_key": voice_key}))
    return {"id": job_id, "status": "queued"}


@app.get("/jobs")
def list_jobs(user: Annotated[str, Depends(authorized)], limit: int = 50):
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute(
            "SELECT id,original_text,status,audio_key,error,created_at,updated_at FROM jobs ORDER BY created_at DESC LIMIT %s",
            (max(1, min(limit, 100)),),
        ).fetchall()
    return [job_json(row) for row in rows]


def job_json(row):
    return {"id": row[0], "text": row[1], "status": row[2], "audio_ready": bool(row[3]), "error": row[4], "created_at": row[5].isoformat(), "updated_at": row[6].isoformat()}


@app.get("/jobs/{job_id}")
def get_job(job_id: str, user: Annotated[str, Depends(authorized)]):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT id,original_text,status,audio_key,error,created_at,updated_at FROM jobs WHERE id=%s", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Geração não encontrada.")
    return job_json(row)


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, user: Annotated[str, Depends(authorized)]):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("UPDATE jobs SET status='cancelled',updated_at=now() WHERE id=%s AND status IN ('queued','processing') RETURNING id", (job_id,)).fetchone()
    if not row:
        raise HTTPException(409, "A geração não está mais na fila ou não existe.")
    redis.Redis.from_url(REDIS_URL).setex(f"vozstudio:cancel:{job_id}", 3600, "1")
    return {"id": job_id, "status": "cancelled"}


@app.get("/jobs/{job_id}/audio")
def get_audio(job_id: str, user: Annotated[str, Depends(authorized)]):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT audio_key FROM jobs WHERE id=%s AND status='completed'", (job_id,)).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, "Áudio ainda não está disponível.")
    response = s3_client().get_object(Bucket=S3_BUCKET, Key=row[0])
    return Response(content=response["Body"].read(), media_type="audio/wav", headers={"Content-Disposition": f'attachment; filename="voz-{job_id}.wav"'})


