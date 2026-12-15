FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY rollout/*.py ./rollout/
COPY examples/*.json ./examples/
USER 10001:10001
ENTRYPOINT ["python", "-B", "-m"]
CMD ["rollout", "examples/submission-manifest.json", "examples/observations.json", "--replay"]
