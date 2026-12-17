FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install .

RUN useradd --create-home --uid 1000 app
USER app

EXPOSE 8000
# Pass the key at runtime: docker run -e ANTHROPIC_API_KEY=... -p 8000:8000 invoicex
CMD ["uvicorn", "invoicex.api:app", "--host", "0.0.0.0", "--port", "8000"]
