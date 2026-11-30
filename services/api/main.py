import http.client
import json
import mimetypes
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional
from urllib.request import urlopen

import boto3
import psycopg
import redis
from botocore.client import Config
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

app = FastAPI(title="Voz Studio API", version="0.2.0", description="API do estúdio Voz Studio AI")
DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ["REDIS_URL"]
S3_BUCKET = os.environ.get("S3_BUCKET", "vozstudio")
TTS_URL = os.environ.get("TTS_URL", "http://tts:8000")


def s3_client():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        config=Config(signature_version="s3v4"),
        region_name="us-east-1",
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
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                client TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                original_text TEXT NOT NULL,
                prepared_text TEXT NOT NULL,
                voice_key TEXT,
                project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
                status TEXT NOT NULL,
                audio_key TEXT,
                original_audio_key TEXT,
                speed_mode TEXT NOT NULL DEFAULT 'model',
                speed REAL NOT NULL DEFAULT 1.0,
                applied_speed REAL NOT NULL DEFAULT 1.0,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS project_id TEXT REFERENCES projects(id) ON DELETE SET NULL")
        conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS original_audio_key TEXT")
        conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS speed_mode TEXT NOT NULL DEFAULT 'model'")
        conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS speed REAL NOT NULL DEFAULT 1.0")
        conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS applied_speed REAL NOT NULL DEFAULT 1.0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS voices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                reference_key TEXT NOT NULL,
                sample_transcript TEXT NOT NULL DEFAULT '',
                consent_confirmed BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("ALTER TABLE voices ADD COLUMN IF NOT EXISTS sample_transcript TEXT NOT NULL DEFAULT ''")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS studio_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                theme TEXT NOT NULL DEFAULT 'dark',
                default_voice_id TEXT,
                exaggeration REAL NOT NULL DEFAULT 0.5,
                cfg_weight REAL NOT NULL DEFAULT 0.5,
                default_speed_mode TEXT NOT NULL DEFAULT 'model',
                default_speed REAL NOT NULL DEFAULT 1.0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("ALTER TABLE studio_settings ADD COLUMN IF NOT EXISTS default_speed_mode TEXT NOT NULL DEFAULT 'model'")
        conn.execute("ALTER TABLE studio_settings ADD COLUMN IF NOT EXISTS default_speed REAL NOT NULL DEFAULT 1.0")
        conn.execute("INSERT INTO studio_settings(id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    redis.Redis.from_url(REDIS_URL).ping()
    init_storage()


class JobInput(BaseModel):
    text: str = Field(min_length=1, max_length=3000)
    voice_id: Optional[str] = None
    project_id: Optional[str] = None
    exaggeration: float = Field(default=0.5, ge=0.25, le=2.0)
    temperature: float = Field(default=0.8, ge=0.05, le=5.0)
    cfg_weight: float = Field(default=0.5, ge=0.2, le=1.0)
    speed_mode: Literal['model', 'manual', 'match_reference'] = 'model'
    speed: float = Field(default=1.0, ge=0.75, le=1.25)


class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    client: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=2000)


class SettingsInput(BaseModel):
    theme: str = Field(pattern="^(dark|light)$")
    default_voice_id: Optional[str] = None
    exaggeration: float = Field(ge=0.25, le=2.0)
    cfg_weight: float = Field(ge=0.2, le=1.0)
    default_speed_mode: Literal["model", "manual", "match_reference"] = "model"
    default_speed: float = Field(ge=0.75, le=1.25)


class VoiceUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    sample_transcript: str = Field(default="", max_length=2000)

def project_json(row):
    return {
        "id": row[0], "name": row[1], "client": row[2], "notes": row[3],
        "created_at": row[4].isoformat(), "updated_at": row[5].isoformat(),
        "jobs_count": row[6] if len(row) > 6 else 0,
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/services")
def health_services():
    checks = {"api": "ok"}
    errors = {}
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("SELECT 1")
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = "error"
        errors["postgres"] = type(exc).__name__ + ": " + str(exc)[:160]
    try:
        redis.Redis.from_url(REDIS_URL).ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        errors["redis"] = type(exc).__name__ + ": " + str(exc)[:160]
    try:
        s3_client().head_bucket(Bucket=S3_BUCKET)
        checks["storage"] = "ok"
    except Exception as exc:
        checks["storage"] = "error"
        errors["storage"] = type(exc).__name__ + ": " + str(exc)[:160]
    try:
        connection = http.client.HTTPConnection("tts", 8000, timeout=3)
        connection.request("GET", "/health")
        response = connection.getresponse()
        response.read()
        checks["tts"] = "ok" if response.status == 200 else "error"
        if response.status != 200:
            errors["tts"] = "HTTP " + str(response.status)
        connection.close()
    except Exception as exc:
        checks["tts"] = "error"
        errors["tts"] = type(exc).__name__ + ": " + str(exc)[:160]
    return {
        "services": checks,
        "errors": errors,
        "status": "ok" if all(v == "ok" for v in checks.values()) else "degraded",
    }

@app.get("/openapi.json")
def openapi():
    return app.openapi()


@app.get("/voices")
def list_voices():
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute("SELECT id,name,reference_key,sample_transcript,created_at FROM voices ORDER BY created_at DESC").fetchall()
    return [
        {"id": row[0], "name": row[1], "format": row[2].rsplit(".", 1)[-1].upper(), "sample_transcript": row[3], "created_at": row[4].isoformat()}
        for row in rows
    ]


@app.post("/voices", status_code=201)
async def add_voice(
    name: str = Form(...),
    consent_confirmed: bool = Form(...),
    audio: UploadFile = File(...),
    sample_transcript: str = Form(""),
):
    if not consent_confirmed:
        raise HTTPException(400, "Confirme que tem autorização para usar esta voz.")
    ext = (audio.filename or "").lower().rsplit(".", 1)[-1]
    if ext not in {"wav", "mp3", "flac", "m4a"}:
        raise HTTPException(415, "Envie WAV, MP3, FLAC ou M4A.")
    data = await audio.read(25 * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(400, "O arquivo de áudio está vazio.")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "A amostra deve ter até 25 MB.")
    voice_id = str(uuid.uuid4())
    key = f"voices/{voice_id}/reference.{ext}"
    s3_client().put_object(Bucket=S3_BUCKET, Key=key, Body=data, ContentType=audio.content_type or "application/octet-stream")
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "INSERT INTO voices(id,name,reference_key,sample_transcript,consent_confirmed) VALUES(%s,%s,%s,%s,true)",
            (voice_id, name.strip()[:120] or "Minha voz", key, sample_transcript.strip()[:2000]),
        )
    return {"id": voice_id, "name": name.strip() or "Minha voz"}


@app.patch("/voices/{voice_id}")
def update_voice(voice_id: str, payload: VoiceUpdate):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute(
            "UPDATE voices SET name=%s,sample_transcript=%s WHERE id=%s RETURNING id,name,sample_transcript",
            (payload.name.strip(), payload.sample_transcript.strip(), voice_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Voz não encontrada.")
    return {"id": row[0], "name": row[1], "sample_transcript": row[2]}


@app.get("/voices/{voice_id}/sample")
def get_voice_sample(voice_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT reference_key FROM voices WHERE id=%s", (voice_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Voz não encontrada.")
    response = s3_client().get_object(Bucket=S3_BUCKET, Key=row[0])
    media_type = mimetypes.guess_type(row[0])[0] or "application/octet-stream"
    return Response(content=response["Body"].read(), media_type=media_type)


@app.delete("/voices/{voice_id}", status_code=204)
def delete_voice(voice_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT reference_key FROM voices WHERE id=%s", (voice_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Voz não encontrada.")
        s3_client().delete_object(Bucket=S3_BUCKET, Key=row[0])
        conn.execute("DELETE FROM voices WHERE id=%s", (voice_id,))
        conn.execute("UPDATE studio_settings SET default_voice_id=NULL,default_speed_mode='model' WHERE id=1 AND default_voice_id=%s", (voice_id,))
    return Response(status_code=204)


@app.get("/projects")
def list_projects():
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute("""
            SELECT p.id,p.name,p.client,p.notes,p.created_at,p.updated_at,COUNT(j.id)
            FROM projects p LEFT JOIN jobs j ON j.project_id=p.id
            GROUP BY p.id ORDER BY p.updated_at DESC
        """).fetchall()
    return [project_json(row) for row in rows]


@app.post("/projects", status_code=201)
def create_project(payload: ProjectInput):
    project_id = str(uuid.uuid4())
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("""
            INSERT INTO projects(id,name,client,notes) VALUES(%s,%s,%s,%s)
            RETURNING id,name,client,notes,created_at,updated_at
        """, (project_id, payload.name.strip(), payload.client.strip(), payload.notes.strip())).fetchone()
    return project_json((*row, 0))


@app.patch("/projects/{project_id}")
def update_project(project_id: str, payload: ProjectInput):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("""
            UPDATE projects SET name=%s,client=%s,notes=%s,updated_at=now()
            WHERE id=%s RETURNING id,name,client,notes,created_at,updated_at
        """, (payload.name.strip(), payload.client.strip(), payload.notes.strip(), project_id)).fetchone()
    if not row:
        raise HTTPException(404, "Projeto não encontrado.")
    with psycopg.connect(DATABASE_URL) as conn:
        count = conn.execute("SELECT COUNT(*) FROM jobs WHERE project_id=%s", (project_id,)).fetchone()[0]
    return project_json((*row, count))


@app.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("DELETE FROM projects WHERE id=%s RETURNING id", (project_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Projeto não encontrado.")
        conn.execute("UPDATE jobs SET project_id=NULL WHERE project_id=%s", (project_id,))
    return Response(status_code=204)


@app.get("/settings")
def get_settings():
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT theme,default_voice_id,exaggeration,cfg_weight,default_speed_mode,default_speed,updated_at FROM studio_settings WHERE id=1").fetchone()
    return {"theme": row[0], "default_voice_id": row[1], "exaggeration": row[2], "cfg_weight": row[3], "default_speed_mode": row[4], "default_speed": row[5], "updated_at": row[6].isoformat()}


@app.put("/settings")
def save_settings(payload: SettingsInput):
    if payload.default_voice_id:
        with psycopg.connect(DATABASE_URL) as conn:
            voice = conn.execute("SELECT sample_transcript FROM voices WHERE id=%s", (payload.default_voice_id,)).fetchone()
        if not voice:
            raise HTTPException(404, "A voz padrão selecionada não existe.")
        if payload.default_speed_mode == "match_reference" and not voice[0].strip():
            raise HTTPException(400, "Adicione a transcrição da amostra da voz padrão.")
    elif payload.default_speed_mode == "match_reference":
        raise HTTPException(400, "Selecione uma voz com transcrição para acompanhar o ritmo da referência.")
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("""
            UPDATE studio_settings SET theme=%s,default_voice_id=%s,exaggeration=%s,cfg_weight=%s,default_speed_mode=%s,default_speed=%s,updated_at=now()
            WHERE id=1 RETURNING theme,default_voice_id,exaggeration,cfg_weight,default_speed_mode,default_speed,updated_at
        """, (payload.theme,payload.default_voice_id,payload.exaggeration,payload.cfg_weight,payload.default_speed_mode,payload.default_speed)).fetchone()
    return {"theme": row[0], "default_voice_id": row[1], "exaggeration": row[2], "cfg_weight": row[3], "default_speed_mode": row[4], "default_speed": row[5], "updated_at": row[6].isoformat()}


@app.post("/jobs", status_code=202)
def create_job(payload: JobInput, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key)) if idempotency_key else str(uuid.uuid4())
    voice_key = None
    voice_transcript = ""
    with psycopg.connect(DATABASE_URL) as conn:
        if payload.voice_id:
            row = conn.execute("SELECT reference_key,sample_transcript FROM voices WHERE id=%s", (payload.voice_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Voz não encontrada.")
            voice_key, voice_transcript = row
        if payload.project_id and not conn.execute("SELECT 1 FROM projects WHERE id=%s", (payload.project_id,)).fetchone():
            raise HTTPException(404, "Projeto não encontrado.")
        if payload.speed_mode == "match_reference":
            if not payload.voice_id or not voice_key:
                raise HTTPException(400, "Escolha uma voz de referência para acompanhar o ritmo.")
            if not voice_transcript.strip():
                raise HTTPException(400, "Cadastre a transcrição da amostra na Biblioteca de vozes para acompanhar o ritmo.")
        existing = conn.execute("SELECT id,status FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if existing:
            return {"id": existing[0], "status": existing[1], "duplicate": True}
        conn.execute(
            "INSERT INTO jobs(id,original_text,prepared_text,voice_key,project_id,speed_mode,speed,status) VALUES(%s,%s,%s,%s,%s,%s,%s,'queued')",
            (job_id,payload.text,payload.text,voice_key,payload.project_id,payload.speed_mode,payload.speed),
        )
    values = payload.model_dump()
    values["voice_transcript"] = voice_transcript
    redis.Redis.from_url(REDIS_URL).rpush("vozstudio:jobs", json.dumps({"id": job_id, **values, "voice_key": voice_key}))
    return {"id": job_id, "status": "queued"}

@app.get("/jobs")
def list_jobs(limit: int = 100, project_id: Optional[str] = None, status: Optional[str] = None, search: Optional[str] = None):
    conditions = []
    args = []
    if project_id:
        conditions.append("project_id=%s")
        args.append(project_id)
    if status:
        conditions.append("status=%s")
        args.append(status)
    if search:
        conditions.append("(original_text ILIKE %s)")
        args.append("%" + search[:120] + "%")
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    args.append(max(1, min(limit, 200)))
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute(
            "SELECT id,original_text,status,audio_key,error,created_at,updated_at,project_id,speed_mode,speed,applied_speed,original_audio_key FROM jobs" + where + " ORDER BY created_at DESC LIMIT %s",
            args,
        ).fetchall()
    return [job_json(row) for row in rows]


def job_json(row):
    return {
        "id": row[0], "text": row[1], "status": row[2], "audio_ready": bool(row[3]),
        "error": row[4], "created_at": row[5].isoformat(), "updated_at": row[6].isoformat(),
        "project_id": row[7] if len(row) > 7 else None,
        "speed_mode": row[8] if len(row) > 8 else "model",
        "speed": row[9] if len(row) > 9 else 1.0,
        "applied_speed": row[10] if len(row) > 10 else 1.0,
        "audio_original_ready": bool(row[11]) if len(row) > 11 else False,
    }


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute(
            "SELECT id,original_text,status,audio_key,error,created_at,updated_at,project_id,speed_mode,speed,applied_speed,original_audio_key FROM jobs WHERE id=%s",
            (job_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Geração não encontrada.")
    return job_json(row)


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute(
            "UPDATE jobs SET status='cancelled',updated_at=now() WHERE id=%s AND status IN ('queued','processing') RETURNING id",
            (job_id,),
        ).fetchone()
    if not row:
        raise HTTPException(409, "A geração não está mais na fila ou não existe.")
    redis.Redis.from_url(REDIS_URL).setex(f"vozstudio:cancel:{job_id}", 3600, "1")
    return {"id": job_id, "status": "cancelled"}



@app.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT status,audio_key,original_audio_key FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Geração não encontrada.")
        if row[0] in {"queued", "processing"}:
            raise HTTPException(409, "Cancele ou aguarde a tarefa antes de excluí-la.")
        client = s3_client()
        if row[1]:
            client.delete_object(Bucket=S3_BUCKET, Key=row[1])
        if row[2]:
            client.delete_object(Bucket=S3_BUCKET, Key=row[2])
        conn.execute("DELETE FROM jobs WHERE id=%s", (job_id,))
    return Response(status_code=204)

@app.get("/jobs/{job_id}/audio/original")
def get_original_audio(job_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT original_audio_key FROM jobs WHERE id=%s AND status='completed'", (job_id,)).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, "Áudio original não disponível.")
    response = s3_client().get_object(Bucket=S3_BUCKET, Key=row[0])
    return Response(content=response["Body"].read(), media_type="audio/wav")


@app.get("/jobs/{job_id}/audio")
def get_audio(job_id: str):
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("SELECT audio_key FROM jobs WHERE id=%s AND status='completed'", (job_id,)).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, "Áudio ainda não está disponível.")
    response = s3_client().get_object(Bucket=S3_BUCKET, Key=row[0])
    return Response(
        content=response["Body"].read(),
        media_type="audio/wav",
        headers={"Content-Disposition": f'attachment; filename="voz-{job_id}.wav"'},
    )
