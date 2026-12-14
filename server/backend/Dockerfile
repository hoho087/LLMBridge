# LocalBridge backend image.
FROM python:3.12-slim

# Python behaves better in containers with these: no .pyc clutter, logs appear immediately.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/models

WORKDIR /srv

# 1) CPU-only PyTorch from PyTorch's own index. The GPU belongs to the LLM.
RUN pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu

# 2) Everything else. Copied before the source so code edits do not invalidate this layer.
#    PIP_INDEX_URL may point to a PyPI mirror when the route to pypi.org is slow (set it in
#    .env; compose passes it as a build arg). Declared after the torch step so changing it
#    does not invalidate that layer. The BuildKit cache mount keeps downloaded wheels across
#    interrupted or repeated builds without putting them in the image.
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    env -u PIP_NO_CACHE_DIR pip install -r requirements.txt

COPY app ./app
COPY tools ./tools

# Run as an unprivileged user. UID 1000 matches the first user on Ubuntu,
# so files in the bind-mounted data directory stay owned by you.
RUN useradd --uid 1000 --create-home lb && mkdir -p /data /models && chown lb:lb /data /models
USER lb

CMD ["python", "-m", "app"]
