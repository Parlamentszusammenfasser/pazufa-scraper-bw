# ---- Builder stage ----
FROM python:3.15.3-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

# Only git (for the git-pinned deps): every dependency ships a wheel, so no
# compiler is needed. Add build-essential back if one ever stops doing so.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir poetry==2.3.2

WORKDIR /app

COPY pyproject.toml poetry.lock poetry.toml ./

# pazufa-corelib is a git-pinned dependency (see pyproject.toml), so poetry
# fetches it over the network at install time — hence `git` in the apt list
# above. No vendored sibling packages are copied any more.
RUN poetry config virtualenvs.create false \
    && poetry install --no-interaction --no-ansi --only main --no-root

# ---- Runtime stage ----
FROM python:3.15.3-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home app

WORKDIR /app

# Copy installed Python packages from builder (corelib is a regular installed
# package now — the git dependency is not an editable install, so no vendored
# sources need to be present at runtime).
COPY --from=builder /usr/local/lib/python3.15/site-packages /usr/local/lib/python3.15/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY src/ src/
COPY config.sample.toml config.toml
ENV PYTHONPATH=/app/src

RUN chown -R app:app /app
USER app

# Logged at startup (issue #84); CI passes the release or the sha-<sha7> tag. Set last so a
# new version doesn't invalidate the layers above.
ARG SCRAPER_VERSION=dev
ENV SCRAPER_VERSION=$SCRAPER_VERSION

ENTRYPOINT ["python", "-m", "bawue", "--config-file", "config.toml"]
