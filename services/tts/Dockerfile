FROM python:3.11.11-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HOME=/models/huggingface PYTHONPATH=/opt/chatterbox
RUN apt-get update && apt-get install -y --no-install-recommends git ffmpeg libsndfile1 && rm -rf /var/lib/apt/lists/*
ARG CHATTERBOX_SPACE_REVISION=9e515821e826e207cd617a0fdd0223899ed108ea
RUN git clone --filter=blob:none https://huggingface.co/spaces/ResembleAI/Chatterbox-Multilingual-TTS-pt-br /opt/chatterbox \
    && cd /opt/chatterbox && git checkout ${CHATTERBOX_SPACE_REVISION}
RUN pip install --no-cache-dir torch==2.8.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir numpy==1.26.0 resampy==0.4.3 librosa==0.10.0 s3tokenizer transformers==4.46.3 diffusers==0.29.0 omegaconf==2.3.0 resemble-perth==1.0.1 silero-vad==5.1.2 conformer==0.3.2 safetensors einops==0.8.1 soundfile==0.13.1 fastapi==0.115.12 uvicorn[standard]==0.34.2 python-multipart==0.0.20
COPY main.py /app/main.py
WORKDIR /app
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]


