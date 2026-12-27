FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY help_bot_shel.py web_api.py run_services.py ./
COPY gifs/ ./gifs/
COPY webapp/ ./webapp/

CMD ["python", "run_services.py"]
