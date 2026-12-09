FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY nightvigil ./nightvigil
RUN pip install --no-cache-dir . && useradd -u 65532 -M agent
USER 65532
EXPOSE 8080
ENTRYPOINT ["nightvigil"]
CMD ["serve"]
