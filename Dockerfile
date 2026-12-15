FROM python:3.13-slim
WORKDIR /app
COPY rollout/*.py ./rollout/
COPY examples/*.json ./examples/
USER 10001:10001
ENTRYPOINT ["python", "-B", "-m", "rollout"]
CMD ["examples/submission-manifest.json", "examples/observations.json", "--replay"]
