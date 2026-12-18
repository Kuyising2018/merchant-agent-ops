FROM python:3.9-slim

WORKDIR /app
COPY . .

# 容器内默认规则降级；要连宿主机 Ollama 时覆盖：
#   -e OLLAMA_BASE_URL=http://host.docker.internal:11434/v1 -e LLM_DISABLED=0
ENV HOST=0.0.0.0 \
    PORT=8765 \
    LLM_DISABLED=1 \
    MOPS_DB=/data/merchant_ops.db

VOLUME ["/data"]
EXPOSE 8765

CMD ["sh", "-c", "python3 server.py --host 0.0.0.0 --port ${PORT}"]
