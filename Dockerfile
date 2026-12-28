FROM node:22-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates gh git openssh-client python3 ripgrep rsync \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global @openai/codex@0.167.0 \
    && codex --version \
    && npm cache clean --force

RUN git config --system user.name Zavod \
    && git config --system user.email zavod@localhost

WORKDIR /opt/zavod
COPY zavod/ zavod/
COPY scripts/build-ydbd.sh scripts/
ARG ZAVOD_BUILD_REVISION
RUN printf '%s\n' "$ZAVOD_BUILD_REVISION" > zavod/_build_revision
ENV PYTHONDONTWRITEBYTECODE=1
USER node
EXPOSE 8765
CMD ["python3", "-m", "zavod.server", "--host", "0.0.0.0", "--build-slots", "1"]
