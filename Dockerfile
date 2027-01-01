FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd -g 10001 nlbot && useradd -u 10001 -g nlbot -m nlbot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=nlbot:nlbot main.py utils.py parsing.py llm.py avatar.py psychologist.py alembic.ini ./
COPY --chown=nlbot:nlbot database/ database/
COPY --chown=nlbot:nlbot handlers/ handlers/
COPY --chown=nlbot:nlbot services/ services/
COPY --chown=nlbot:nlbot alembic/ alembic/
COPY --chown=nlbot:nlbot assets/ assets/
RUN mkdir -p /app/data && chown nlbot:nlbot /app/data
USER nlbot
CMD ["python", "main.py"]
