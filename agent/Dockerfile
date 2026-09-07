FROM python:3.11-slim

WORKDIR /app

# git + ssh client are needed by GitOps mode (agent/gitops.py) to clone the
# manifests repo and sign commits. Harmless for local mode.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install dependencies in a separate layer to optimize image size and build time
# --no-cache-dir ensures that pip doesn't use cached packages, which can speed up the build process
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONPATH=/app

CMD ["python", "agent.py"]
