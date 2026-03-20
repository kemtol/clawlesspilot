FROM node:22-slim

# Install Python (for server.py) and system deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Copilot CLI
RUN npm install -g @github/copilot

# Copy server
WORKDIR /app
COPY server.py .

# Copilot auth token — passed at runtime via GITHUB_TOKEN env var
# Run: docker run -e GITHUB_TOKEN=ghp_xxx ... 
# First run requires: docker exec -it <container> copilot /login

# Persistent volumes:
#   /data          — context.json (conversation history)
#   /persona       — instructions.md (agent persona)
#   /root/.copilot — Copilot CLI session state + config
VOLUME ["/data", "/persona", "/root/.copilot"]

# Defaults — override per container in docker-compose
ENV AGENT_PORT=8080
ENV AGENT_NAME=agent
ENV HARD_TIMEOUT=120
ENV MAX_CONTEXT_TURNS=10
# ENV PERSONA_FILE=/persona/instructions.md  (default in server.py)
# ENV COPILOT_MODEL=                         (empty = default model)

EXPOSE 8080

CMD ["python3", "server.py"]
