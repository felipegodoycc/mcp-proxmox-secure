# syntax=docker/dockerfile:1
FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# Unprivileged user; state and audit log live in volumes it owns.
RUN useradd --system --uid 10001 --home-dir /var/lib/mcp-proxmox-secure --create-home mcp \
    && install -d -o mcp -g mcp /var/log/mcp-proxmox-secure
USER mcp
VOLUME ["/var/lib/mcp-proxmox-secure", "/var/log/mcp-proxmox-secure"]
EXPOSE 8765

ENTRYPOINT ["mcp-proxmox-secure"]
CMD ["serve", "--config", "/etc/mcp-proxmox-secure/config.toml"]
