# Image for agent sandboxes. Containers run without network, so everything agents need is installed here.
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest
