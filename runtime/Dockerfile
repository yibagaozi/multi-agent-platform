# Image for agent sandboxes. Containers run without network, so everything agents need is installed here.
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest
# Some Docker Desktop versions show bind mounts as root-owned, which makes Git refuse to use them.
RUN git config --system --add safe.directory "*"
