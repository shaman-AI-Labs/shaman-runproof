# Shaman RunProof runner image: plain CPython, no extra packages, pinned by digest.
# Built locally by `shaman-runproof build-runner`; the resulting image ID (sha256:...) is written to the lock file and is
# the only image the registry accepts. Containers run as 65534:65534 with no network and a read-only root filesystem.
FROM python:3.12-alpine@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7
LABEL org.opencontainers.image.title="shaman-runproof-runner" \
      org.opencontainers.image.description="Sandbox image for approved Shaman RunProof scripts"
