<div align="center">

# mcp-proxmox-secure

**Deja que los asistentes de IA depuren tus guests de Proxmox. Los cambios solo se ejecutan cuando los apruebas en Telegram.**

[![CI](https://github.com/felipegodoycc/mcp-proxmox-secure/actions/workflows/ci.yml/badge.svg)](https://github.com/felipegodoycc/mcp-proxmox-secure/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/felipegodoycc/mcp-proxmox-secure)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Proxmox VE](https://img.shields.io/badge/Proxmox%20VE-9-E57000?logo=proxmox&logoColor=white)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6E56CF)](https://modelcontextprotocol.io)
[![Stars](https://img.shields.io/github/stars/felipegodoycc/mcp-proxmox-secure?style=social)](https://github.com/felipegodoycc/mcp-proxmox-secure/stargazers)

[English](README.md) · **Español**

</div>

Un servidor [MCP](https://modelcontextprotocol.io) que permite a Claude y a otros asistentes de IA **mirar dentro de tus guests de Proxmox VE y arreglar lo que corre en ellos**: leer logs, estado de servicios, contenedores y actualizaciones pendientes por su cuenta, y reiniciar servicios, actualizar paquetes o ejecutar comandos **solo después de que apruebes la acción exacta en Telegram**, con un snapshot previo.

Pensado para homelabs y clusters pequeños donde quieres que un asistente haga el trabajo pesado de depuración sin entregarle root.

## Por qué otro MCP para Proxmox

La mayoría de los MCP para Proxmox protegen las escrituras con un argumento `confirm: true`. Ese argumento lo pone el propio modelo, así que en la práctica nadie confirma nada: una línea de log escrita para parecer una instrucción puede hacer que el modelo pida una acción *y* la confirme. La [especificación de MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) dice que debería haber una persona capaz de denegar llamadas a herramientas, y que las anotaciones de las herramientas son solo pistas.

mcp-proxmox-secure saca la decisión del canal del modelo:

- **Las lecturas corren libres**, pero solo a través de comandos fijos y validados. El guest aplica la misma lista permitida, así que ni una llave de lectura robada puede cambiar nada.
- **Los cambios nunca se ejecutan dentro de la llamada.** Quedan en cola, te llegan a Telegram con el comando exacto y se ejecutan solo si un usuario autorizado pulsa *Aprobar* antes de que la solicitud expire. Un botón repetido o reenviado no ejecuta nada.
- **Antes de cada cambio aprobado dentro de un guest se toma un snapshot**, para volver atrás en un paso. El servidor borra sus snapshots automáticos tras unos días.
- **Todo queda auditado**: una línea JSON por llamada en el servidor, el log de tareas de Proxmox para las acciones por API y el journal del guest para cada comando que recibe.

Funciona igual con clientes interactivos (Claude Code, Claude Desktop) y con agentes desatendidos (n8n, tus propios bots), porque la aprobación no depende de la interfaz del cliente.

## Cómo funciona

```mermaid
flowchart LR
    C[Clientes MCP<br/>Claude Code, agentes] -->|Token Bearer| S[mcp-proxmox-secure<br/>control de nivel]
    S -->|nivel 0: lectura| R[API de Proxmox<br/>token read]
    S -->|nivel 0: lectura| G1[Guest: mcp-read<br/>comandos fijos]
    S -->|nivel 2: cola| Q[(Acciones pendientes)]
    Q --> T[Telegram<br/>Aprobar / Rechazar]
    T -->|aprobada| E[Ejecutor]
    E -->|snapshot, encendido, rollback| O[API de Proxmox<br/>token ops]
    E -->|comando aprobado| G2[Guest: mcp-ops<br/>root]
```

Cada guest recibe dos usuarios SSH restringidos. Sus llaves quedan fijadas en `authorized_keys` a un único script cada una, y solo se aceptan desde la IP del servidor MCP:

| Usuario | Script | Puede |
| --- | --- | --- |
| `mcp-read` | `mcp-guest-read` | Una lista fija de verbos de lectura (systemd, journal, Docker, recursos, apt, archivos de log permitidos). Todo lo demás se rechaza. |
| `mcp-ops` | `mcp-guest-ops` | Cualquier comando como root. El servidor solo usa esta llave tras una aprobación. |

## Herramientas

| Nivel | Herramientas | Aprobación |
| --- | --- | --- |
| 0, lectura | `cluster_status`, `list_guests`, `replication_status`, `recent_tasks`, `task_log`, `node_journal`, `node_updates`, `guest_snapshots`, `guest_services`, `guest_journal`, `guest_docker`, `guest_resources`, `guest_updates`, `guest_log`, `action_status` | No |
| 1, bajo impacto | `guest_start`, `guest_snapshot` | No, queda auditado |
| 2, impacto | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command`, `guest_power` (apagar, reiniciar), `guest_rollback` | Telegram, con snapshot previo para comandos |

A propósito no hay herramientas para borrar guests, discos o almacenamiento, ni para cambiar firewall, permisos o la red del cluster. El mantenimiento del host Proxmox (actualizar nodos, servicios del host) queda fuera por ahora.

La salida de las lecturas pasa por un enmascarado de secretos de mejor esfuerzo (contraseñas, tokens, llaves, credenciales en URLs). Leer un archivo de configuración con credenciales requiere `guest_run_command`, o sea, tu aprobación.

## Requisitos

- Proxmox VE 9 (el rol de lectura usa `VM.GuestAgent.Audit`, que aparece en PVE 9). Versión temprana: pruébala primero en un guest no crítico.
- Guests Debian o Ubuntu para las herramientas SSH (`apt` para las de actualizaciones). Los demás guests igual tienen las herramientas de la API de Proxmox.
- Las VM necesitan el QEMU guest agent instalado y habilitado para que el instalador llegue a ellas (los LXC no necesitan nada).
- Un bot de Telegram (de [@BotFather](https://t.me/BotFather)), el chat id donde llegan las aprobaciones y tu user id de Telegram. Para ver ambos, mándale un mensaje al bot y abre `https://api.telegram.org/bot<token>/getUpdates`.

## Inicio rápido: instalar en un nodo de Proxmox (recomendado)

En cualquier nodo del cluster, como root:

```bash
git clone https://github.com/felipegodoycc/mcp-proxmox-secure /root/mcp-proxmox-secure
/root/mcp-proxmox-secure/pve/install.sh
```

El instalador:

1. crea el usuario `mcp@pve`, los dos tokens de API y las identidades SSH;
2. lista los guests encendidos del cluster y te deja elegir cuáles parear, y cuáles de ellos pueden recibir cambios aprobados (el resto queda solo lectura);
3. configura cada guest desde el nodo, esté en el nodo que esté: los LXC con `pct exec` y las VM con el QEMU guest agent. Lee la llave de host SSH desde dentro de cada guest, así que no hay confianza en el primer uso;
4. escribe `/etc/mcp-proxmox-secure/config.toml` y te pide el token del bot de Telegram, el chat id y tu user id;
5. instala el servidor en un virtualenv (`/opt/mcp-proxmox-secure`), lo ejecuta como usuario de sistema sin privilegios bajo una unidad systemd aislada y te imprime el comando para agregarlo a Claude Code.

Ejecútalo de nuevo para parear más guests: se conservan las llaves, los tokens y lo que hayas editado en la configuración. También acepta flags para uso desatendido (`--guests 103,105 --ops-guests 105 --yes`); mira `--help`.

### Por qué en un nodo

- **No hay un guest extra que mantener**, ni dependencia circular: la herramienta con la que depuras los guests no vive en uno de ellos.
- **Un solo comando configura ambos lados.** El nodo ya llega a todos los guests (`pct`, guest agent, el SSH de root entre nodos del cluster), así que no hay que copiar nada a mano.
- **Sigue funcionando cuando fallan los guests**, que es justo cuando lo necesitas.

### Lo que cuesta (léelo)

- **Agrega software al hipervisor.** El servidor es un proceso Python escuchando en el puerto 8765 del nodo. Corre como usuario sin privilegios y con el aislamiento de systemd, pero un fallo de ejecución remota en él más una escalada de privilegios local le daría a un atacante el nodo y, por el SSH de root del cluster, el cluster completo. En un LXC dedicado el mismo fallo queda dentro del contenedor. Mantén el puerto en tu LAN o VPN, nunca expuesto a internet.
- **La llave ops vive en el hipervisor.** Es root en cada guest al que le permitiste cambios. Quien la lea puede usarla sin pasar por Telegram.
- **No es de alta disponibilidad.** Si ese nodo cae, el MCP cae con él. Para moverlo, ejecuta el instalador en otro nodo (solo una instancia por bot de Telegram).
- **Actualizaciones de Proxmox y soporte.** El único paquete de sistema que puede instalar es `python3-venv`; todo lo demás queda en `/opt/mcp-proxmox-secure`. No lo corras con Docker en el nodo: Proxmox [recomienda](https://pve.proxmox.com/pve-docs/chapter-pct.html) ejecutar contenedores de aplicación dentro de una VM.

Si ese equilibrio no te convence, corre el servidor en otro lado (abajo). El instalador igual te hace la parte de Proxmox y de los guests.

## Otras formas de correr el servidor

Corre **una sola** instancia por bot de Telegram: dos servidores leyendo el mismo bot se roban las pulsaciones de botón.

### Paso 1, en un nodo: preparar el cluster y los guests

```bash
git clone https://github.com/felipegodoycc/mcp-proxmox-secure /root/mcp-proxmox-secure
/root/mcp-proxmox-secure/pve/install.sh --server none --mcp-ip <IP de la máquina que correrá el servidor>
```

Hace todo menos instalar el servidor y deja la configuración en `/root/mcp-proxmox-secure-config`. `--mcp-ip` importa: cada guest solo acepta las llaves del MCP desde esa dirección.

### Paso 2, manual: terminar la configuración

En `/root/mcp-proxmox-secure-config`:

1. Edita `[telegram]` en `config.toml` (`chat_id`, `approver_ids`) y escribe el token del bot, solo en una línea, en `secrets/telegram-bot-token`.
2. Copia el directorio a la máquina del servidor como `/etc/mcp-proxmox-secure` (las rutas de `config.toml` apuntan ahí): `scp -r /root/mcp-proxmox-secure-config root@<servidor>:/etc/mcp-proxmox-secure`.
3. En la máquina del servidor, crea un token de cliente y pega la línea que imprime bajo `[clients]`: `mcp-proxmox-secure new-client-token claude-code` (con Docker: `docker compose run --rm mcp-proxmox-secure new-client-token claude-code`).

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

El estado y el log de auditoría quedan en volúmenes con nombre.

### Paso 3b: proceso local

En Linux o macOS con Python 3.11+ y OpenSSH, sin instalar nada en el sistema. Puedes dejar el directorio de configuración donde quieras, pero entonces corrige las rutas en `config.toml` y apunta `audit_log` y `state_db` a rutas donde tu usuario pueda escribir. Las llaves privadas SSH deben ser de tu usuario con modo 0600.

```bash
uvx --from git+https://github.com/felipegodoycc/mcp-proxmox-secure mcp-proxmox-secure serve --config ./config.toml
```

Pon `host = "127.0.0.1"` en `[server]` si solo lo usan clientes de esa misma máquina.

### Paso 3c: systemd en un LXC dedicado

La opción más aislada para uso permanente:

```bash
apt install -y python3-venv openssh-client
python3 -m venv /opt/mcp-proxmox-secure
/opt/mcp-proxmox-secure/bin/pip install git+https://github.com/felipegodoycc/mcp-proxmox-secure
useradd --system --home-dir /var/lib/mcp-proxmox-secure --shell /usr/sbin/nologin mcp-proxmox-secure
chown -R root:mcp-proxmox-secure /etc/mcp-proxmox-secure
find /etc/mcp-proxmox-secure -type d -exec chmod 0750 {} + && find /etc/mcp-proxmox-secure -type f -exec chmod 0640 {} +
chown mcp-proxmox-secure /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops
chmod 0600 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops
curl -fsSLo /etc/systemd/system/mcp-proxmox-secure.service \
  https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/deploy/mcp-proxmox-secure.service
systemctl daemon-reload && systemctl enable --now mcp-proxmox-secure
```

### Sin el instalador

Todo lo que hace el instalador se puede hacer a mano: `pve/setup-pve-token.sh` crea el usuario y los tokens (imprime los secretos; guarda cada uno como `mcp@pve!read=<secreto>` en `secrets/pve-read-token` y `secrets/pve-ops-token`), `ssh-keygen -t ed25519` crea `ssh/mcp-read` y `ssh/mcp-ops`, `/etc/pve/pve-root-ca.pem` es la CA, y en cada guest ejecutas `guest/install-guest.sh --from <ip-del-servidor> --read-key "<mcp-read.pub>" [--ops-key "<mcp-ops.pub>"]`, luego lo agregas a `[guests]` y su llave de host a `ssh/known_hosts`. Parte desde `config.example.toml`.

## Permisos en Proxmox

`mcp@pve` recibe dos tokens con separación de privilegios que expiran a los 180 días:

- `mcp@pve!read`: `Sys.Audit`, `Sys.Syslog`, `VM.Audit`, `VM.GuestAgent.Audit`, `Datastore.Audit`, `Pool.Audit` y `SDN.Audit` en `/`.
- `mcp@pve!ops`: `VM.PowerMgmt`, `VM.Snapshot` y `VM.Snapshot.Rollback` en `/vms`.

Ninguno tiene `Sys.Modify` ni acceso a consola.

## Dentro de cada guest

Para que el asistente pueda leer un archivo de log, agrega su ruta absoluta a `/etc/mcp-guest/logs.allow` en ese guest. Para dejar un guest en solo lectura más adelante, ejecuta el instalador de nuevo para ese guest sin marcarlo para cambios: su llave ops queda revocada.

## Conectar un cliente

Claude Code:

```bash
claude mcp add --transport http proxmox http://<servidor-mcp>:8765/mcp \
  --header "Authorization: Bearer <token>"
```

Usa `https://` una vez que configures `tls_cert` y `tls_key`. Cualquier cliente que hable Streamable HTTP y pueda enviar un token bearer funciona igual.

## Exposición

Mantén el servidor en tu LAN o en una VPN como Tailscale, y activa TLS (`tls_cert`, `tls_key`). claude.ai en web y móvil no llega a direcciones privadas y exige OAuth para los conectores remotos, que este servidor no implementa. Usa Claude Code o tus propios agentes desde dentro de tu red.

## Modelo de seguridad

Lee [SECURITY.md](SECURITY.md) (en inglés) antes de desplegar. En resumen:

- Es el guest, no el servidor, quien decide qué puede hacer la llave de lectura.
- La llave ops es root en cada guest que la tiene, y vive en el servidor. Quien tome el servidor puede usarla **sin** Telegram. Trata la máquina que lo corre como un jump host: mínima, actualizada y no expuesta.
- El motivo que aparece en Telegram lo escribe el modelo. Juzga el comando, no la historia.

## Hoja de ruta

- Certificados SSH de corta duración firmados solo tras la aprobación, para que un servidor comprometido no tenga una llave root permanente.
- Elicitation de MCP como confirmación extra en clientes interactivos.
- Mantenimiento opcional del host Proxmox (actualizar nodos en modo mantenimiento, de a uno).

## Desarrollo

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
shellcheck guest/* pve/*.sh   # pve/install.sh se prueba con comandos de Proxmox simulados en tests/
```

## Licencia

MIT
