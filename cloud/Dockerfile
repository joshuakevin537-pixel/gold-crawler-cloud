# Hugging Face Spaces (Docker SDK). Free CPU basic, no credit card.
FROM python:3.12-slim
RUN useradd -m -u 1000 user
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user cloud_tv_crawler.py day_engine.py app.py ./
USER user
ENV STATE_FILE=/tmp/crawler_state.json PYTHONUNBUFFERED=1
EXPOSE 7860
CMD ["python", "app.py"]
