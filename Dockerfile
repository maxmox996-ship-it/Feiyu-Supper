FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 feiyu \
    && mkdir /app/data \
    && chown feiyu:feiyu /app/data

COPY feiyu ./feiyu
USER feiyu
EXPOSE 8000
CMD ["uvicorn", "feiyu.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "262144"]
