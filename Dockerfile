# WEM BTM Renewables Sizer — self-hosted web app.
#
# NOTE: the editable install (-e) is load-bearing: solar/profile.py resolves
# solar_base_data/ relative to the repo root (four parents up from the module
# file). A regular site-packages install would silently fall back to the
# synthetic solar profile.
# 3.13 matches the dev venv; nemreader>=1.0 needs >=3.12.
FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ src/
COPY solar_base_data/ solar_base_data/

RUN pip install --no-cache-dir -e ".[web]"

ENV DATA_DIR=/data
VOLUME /data
EXPOSE 8000

# --workers must stay 1: the job worker runs in-process and SQLite has a
# single writer. Sweep parallelism scales via SWEEP_WORKERS instead.
CMD ["uvicorn", "wem_solar_bess_optimiser.web.app:app", \
     "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
