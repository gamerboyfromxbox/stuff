FROM python:3.12-slim
WORKDIR /app
COPY server.py index.html ./
ENV PORT=8000
EXPOSE 8000
CMD ["python", "server.py", "--host", "0.0.0.0"]