# Otros métodos de instalación

[← Volver al README](../README.es.md#instalación) · [English](other-install-methods.md)

La [instalación oficial](../README.es.md#instalación) deja el servidor en un LXC con HA. Usa uno de estos solo si eso no calza con tu instalación.

## Alternativa: en un nodo de Proxmox

`install.sh --server node` instala el servidor en el propio nodo, en un virtualenv en `/opt/mcp-proxmox-secure`, con el mismo usuario sin privilegios y el aislamiento de systemd. Es la instalación más simple: sin guest extra, y sigue funcionando cuando fallan los guests. Pero:

- **Agrega software al hipervisor.** Un fallo de ejecución remota en el servidor más una escalada de privilegios local le daría a un atacante el nodo y, por el SSH de root del cluster, el cluster completo. Mantén el puerto 8765 en tu LAN o VPN, nunca expuesto a internet.
- **La llave ops vive en el hipervisor.** Es root en cada guest al que le permitiste cambios, y quien la lea puede usarla sin pasar por Telegram.
- **No es de alta disponibilidad.** Si ese nodo cae, el MCP cae con él.
- El único paquete de sistema que puede instalar es `python3-venv`. No lo corras con Docker en el nodo: Proxmox [recomienda](https://pve.proxmox.com/pve-docs/chapter-pct.html) ejecutar contenedores de aplicación dentro de una VM.

## Otras formas de correr el servidor

Corre **una sola** instancia por bot de Telegram: dos servidores leyendo el mismo bot se roban las pulsaciones de botón.

### Paso 1, en un nodo: preparar el cluster y los guests

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- --server none --mcp-ip <IP de la máquina que correrá el servidor>
```

Hace todo menos instalar el servidor (incluye las preguntas de Telegram y el token de cliente) y deja la configuración en `/root/mcp-proxmox-secure-config`. `--mcp-ip` importa: cada guest solo acepta las llaves del MCP desde esa dirección.

### Paso 2, manual: terminar la configuración

En `/root/mcp-proxmox-secure-config`:

1. Si te saltaste las preguntas de Telegram, completa `[telegram]` en `config.toml` (`chat_id`, `approver_ids`) y escribe el token del bot, solo en una línea, en `secrets/telegram-bot-token`.
2. Copia el directorio a la máquina del servidor como `/etc/mcp-proxmox-secure` (las rutas de `config.toml` apuntan ahí): `scp -r /root/mcp-proxmox-secure-config root@<servidor>:/etc/mcp-proxmox-secure`.
3. El instalador te imprimió un token de cliente para Claude Code. Para más clientes, o si lo perdiste, crea uno en la máquina del servidor y pega la línea que imprime bajo `[clients]`: `mcp-proxmox-secure new-client-token claude-code` (con Docker: `docker compose run --rm mcp-proxmox-secure new-client-token claude-code`).

### Paso 3a: Docker Compose

El contenedor corre como uid 10001, con sistema de archivos de solo lectura y sin capabilities. Necesita leer la configuración y ser dueño de sus llaves SSH:

```bash
chown -R root:10001 /etc/mcp-proxmox-secure
find /etc/mcp-proxmox-secure -type d -exec chmod 0750 {} + && find /etc/mcp-proxmox-secure -type f -exec chmod 0640 {} +
chown 10001 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops
chmod 0600 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops

git clone https://github.com/felipegodoycc/mcp-proxmox-secure && cd mcp-proxmox-secure
docker compose up -d --build
```

Con el mantenimiento de nodos, la ampliación de pools ZFS, la creación de LXC o el pareo de contenedores existentes activados, haz lo mismo con `ssh/mcp-node` y `ssh/mcp-create`.

El estado y el log de auditoría quedan en volúmenes con nombre.

### Paso 3b: proceso local

En Linux o macOS con Python 3.11+ y OpenSSH, sin instalar nada en el sistema. Puedes dejar el directorio de configuración donde quieras, pero entonces corrige las rutas en `config.toml` y apunta `audit_log` y `state_db` a rutas donde tu usuario pueda escribir. Las llaves privadas SSH deben ser de tu usuario con modo 0600.

```bash
uvx --from git+https://github.com/felipegodoycc/mcp-proxmox-secure mcp-proxmox-secure serve --config ./config.toml
```

Pon `host = "127.0.0.1"` en `[server]` si solo lo usan clientes de esa misma máquina.

### Sin el instalador

Todo lo que hace el instalador se puede hacer a mano: `pve/setup-pve-token.sh` crea el usuario y los tokens (imprime los secretos; guarda cada uno como `mcp@pve!read=<secreto>` en `secrets/pve-read-token` y `secrets/pve-ops-token`), `ssh-keygen -t ed25519` crea `ssh/mcp-read` y `ssh/mcp-ops`, `/etc/pve/pve-root-ca.pem` es la CA, y en cada guest ejecutas `guest/install-guest.sh --from <ip-del-servidor> --read-key "<mcp-read.pub>" [--ops-key "<mcp-ops.pub>"]`, luego lo agregas a `[guests]` y su llave de host a `ssh/known_hosts`. Parte desde `config.example.toml`.
