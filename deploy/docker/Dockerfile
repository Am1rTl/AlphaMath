FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap tzdata util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir Flask==3.1.0 Flask-Cors==5.0.0 python-dotenv==1.0.1 \
       httpx==0.28.1 numpy==1.26.4 gunicorn==27.0.1

ENV PATH="/opt/lean/bin:${PATH}" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
COPY backend backend
COPY static static
COPY templates templates
COPY research/koblitz/statement.lean.in research/koblitz/statement.lean.in
COPY Lean Lean
RUN install -d /app/Lean/.lake /opt/lean /var/lib/alphamath /results
WORKDIR /app/backend
USER 1000:1000
EXPOSE 8750
CMD ["gunicorn", "--bind", "0.0.0.0:8750", "--workers", "1", "--threads", "8", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", "app:app"]
