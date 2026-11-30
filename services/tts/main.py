import io
import os
import re
import threading

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

app = FastAPI(title="Voz Studio TTS", version="0.2.0")
model = None
model_error = None
lock = threading.Lock()
MAX_TEXT_CHARS = 3000
SEGMENT_CHARS = 280


def split_text(text, limit=SEGMENT_CHARS):
    remaining = text.strip()
    segments = []
    while len(remaining) > limit:
        window = remaining[:limit + 1]
        cut = max(window.rfind(mark) for mark in (". ", "! ", "? ", "; ", ": "))
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        else:
            cut += 1
        segments.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        segments.append(remaining)
    return segments


@app.on_event("startup")
def load_model():
    global model, model_error
    device = os.environ.get("MODEL_DEVICE", "cpu")
    try:
        from chatterbox.src.chatterbox.tts import ChatterboxTTS
        model = ChatterboxTTS.from_pretrained(device)
    except Exception as exc:
        model_error = str(exc)
        print(f"Model load failed: {model_error}", flush=True)


@app.get("/health")
def health():
    if model is None:
        raise HTTPException(503, "Modelo não carregado" if not model_error else "Falha ao carregar o modelo")
    return {"status": "ok", "engine": "Chatterbox Multilingual PT-BR", "device": str(model.device), "sample_rate": model.sr}


@app.post("/generate")
async def generate(
    text: str = Form(...),
    exaggeration: float = Form(0.5),
    temperature: float = Form(0.8),
    cfg_weight: float = Form(0.5),
    reference: UploadFile | None = File(None),
):
    if model is None:
        raise HTTPException(503, "Modelo ainda não está pronto")
    if not text.strip() or len(text) > MAX_TEXT_CHARS:
        raise HTTPException(422, "O texto deve ter entre 1 e 3.000 caracteres.")
    if not 0.25 <= exaggeration <= 2 or not 0.05 <= temperature <= 5 or not 0.2 <= cfg_weight <= 1:
        raise HTTPException(422, "Parâmetros fora dos limites oficiais do Space PT-BR.")
    reference_path = None
    try:
        if reference:
            raw = await reference.read(25 * 1024 * 1024 + 1)
            if len(raw) > 25 * 1024 * 1024:
                raise HTTPException(413, "A amostra excede 25 MB.")
            suffix = os.path.splitext(reference.filename or "reference.wav")[1].lower()
            if suffix not in {".wav", ".mp3", ".flac", ".m4a"}:
                raise HTTPException(415, "Formato de referência não suportado.")
            reference_path = f"/tmp/reference-{threading.get_ident()}{suffix}"
            with open(reference_path, "wb") as f:
                f.write(raw)

        chunks = split_text(text)
        generated = []
        with lock, torch.inference_mode():
            for chunk in chunks:
                wav = model.generate(
                    chunk,
                    audio_prompt_path=reference_path,
                    exaggeration=exaggeration,
                    cfg_weight=cfg_weight,
                    temperature=temperature,
                    language_id="pt",
                )
                generated.append(wav.squeeze(0).detach().cpu().numpy().reshape(-1))
        pause = np.zeros(int(model.sr * 0.18), dtype=np.float32)
        joined = []
        for index, segment in enumerate(generated):
            if index:
                joined.append(pause)
            joined.append(segment.astype(np.float32, copy=False))
        audio = np.concatenate(joined)
        buffer = io.BytesIO()
        sf.write(buffer, audio, model.sr, format="WAV", subtype="PCM_16")
        return Response(
            buffer.getvalue(),
            media_type="audio/wav",
            headers={"X-Audio-Sample-Rate": str(model.sr), "X-Generated-Segments": str(len(chunks))},
        )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"Generation error: {exc}", flush=True)
        raise HTTPException(500, "Falha na síntese. Consulte os logs internos.") from exc
    finally:
        if reference_path and os.path.exists(reference_path):
            os.remove(reference_path)
