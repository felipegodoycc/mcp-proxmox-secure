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

<p align="center"><img src="docs/img/flow.es.svg" alt="Flujo de una lectura y de un cambio en mcp-proxmox-secure" width="100%"></p>

Un servidor [MCP](https://modelcontextprotocol.io) que permite a Claude y a otros asistentes de IA **mirar dentro de tus guests de Proxmox VE y arreglar lo que corre en ellos**: leer logs, estado de servicios, contenedores y actualizaciones pendientes por su cuenta, y reiniciar servicios, actualizar paquetes o ejecutar comandos **solo después de que apruebes la acción exacta en Telegram**, con un snapshot previo.

Pensado para homelabs y clusters pequeños donde quieres que un asistente haga el trabajo pesado de depuración sin entregarle root.

## Por qué otro MCP para Proxmox

La mayoría de los MCP para Proxmox protegen las escrituras con un argumento `confirm: true`. Ese argumento lo pone el propio modelo, así que en la práctica nadie confirma nada: una línea de log escrita para parecer una instrucción puede hacer que el modelo pida una acción *y* la confirme. La [especificación de MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) dice que debería haber una persona capaz de denegar llamadas a herramientas, y que las anotaciones de las herramientas son solo pistas.

mcp-proxmox-secure saca la decisión del canal del modelo:

- **Las lecturas corren libres**, pero solo a través de comandos fijos y validados. El guest aplica la misma lista permitida, así que ni una llave de lectura robada puede cambiar nada.
- **Los cambios nunca se ejecutan sin tu aprobación.** Quedan en cola, te llegan a Telegram con el comando exacto y se ejecutan solo si un usuario autorizado pulsa *Aprobar* antes de que la solicitud expire. Un botón repetido o reenviado no ejecuta nada. La llamada avisa al cliente que se espera autorización y aguarda el resultado hasta un minuto; después devuelve el id de la acción, la solicitud sigue vigente y el cliente comprueba con `action_status`.
- **Antes de cada cambio aprobado dentro de un guest se toma un snapshot**, para volver atrás en un paso. El servidor borra sus snapshots automáticos tras unos días.
- **Todo queda auditado**: una línea JSON por llamada en el servidor, el log de tareas de Proxmox para las acciones por API y el journal del guest para cada comando que recibe.

Funciona igual con clientes interactivos (Claude Code, Claude Desktop) y con agentes desatendidos (n8n, tus propios bots), porque la aprobación no depende de la interfaz del cliente.

## Cómo funciona

El diagrama del inicio muestra los dos caminos: las lecturas van directo a Proxmox, al guest o a Home Assistant, y los cambios esperan en cola hasta que los apruebas en Telegram y se toma un snapshot.

Cada guest recibe dos usuarios SSH restringidos. Sus llaves quedan fijadas en `authorized_keys` a un único script cada una, y solo se aceptan desde la IP del servidor MCP:

| Usuario | Script | Puede |
| --- | --- | --- |
| `mcp-read` | `mcp-guest-read` | Una lista fija de verbos de lectura (systemd, journal, Docker, recursos, apt, archivos de log permitidos). Todo lo demás se rechaza. |
| `mcp-ops` | `mcp-guest-ops` | Cualquier comando como root. El servidor solo usa esta llave tras una aprobación. |

## Herramientas

| Nivel | Herramientas | Aprobación |
| --- | --- | --- |
| 0, lectura | `mcp_version`, `cluster_status`, `list_guests`, `cluster_ha_rules`, `replication_status`, `recent_tasks`, `task_log`, `node_journal`, `node_updates`, `guest_snapshots`, `guest_config`, `mcp_permissions`, `guest_services`, `guest_journal`, `guest_docker`, `guest_resources`, `guest_updates`, `guest_log`, `storage_content`, `node_storage`, `action_status` | No |
| 1, bajo impacto | `guest_start`, `guest_snapshot` | No, queda auditado |
| 2, impacto | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command`, `guest_power` (apagar, reiniciar), `guest_rollback`, `guest_configure`, `guest_resize_disk`, `replication_create`, `replication_run`, `cluster_ha_rule_set`, `mcp_update` | Telegram, con snapshot previo para comandos |
| 3, nodos (opcional) | `node_maintenance_status` (lectura), `node_upgrade` | Telegram para `node_upgrade`; ver [Mantenimiento de nodos](#mantenimiento-de-nodos-opcional) |
| 3, almacenamiento del nodo (opcional) | `node_zfs_grow` | Telegram, no reversible; ver [Ampliar un pool ZFS](#ampliar-un-pool-zfs-opcional) |
| 3, shell en los nodos (opcional) | `node_run_command` | Telegram, texto exacto, **sin snapshot**; ver [Comandos en los nodos](#comandos-en-los-nodos-opcional) |
| Crear LXC (opcional) | `lxc_create_options` (lectura); `lxc_template_download`, `lxc_create`, `lxc_pair` | Telegram, salvo la lectura; ver [Crear contenedores LXC](#crear-contenedores-lxc-opcional) y [Parear contenedores existentes](#parear-contenedores-existentes-opcional) |
| 3, cluster completo | `cluster_shutdown`, `cluster_ha_restore` | Telegram; ver [Apagado planificado del cluster](#apagado-planificado-del-cluster) |
| Home Assistant OS (opcional) | `ha_status`, `ha_updates`, `ha_log` (lectura); `ha_update_install`, `ha_app_restart`, `ha_restart`, `ha_backup` | Telegram para cambios, con snapshot previo de la VM; ver [Home Assistant OS](#home-assistant-os-opcional) |

Cuáles existen depende de [los permisos que des](#elegir-permisos).

`node_storage` muestra el almacenamiento de un nodo: uso de cada storage de Proxmox, grupos de volúmenes LVM con
su espacio sin asignar, thin pools de LVM y pools ZFS con tamaño, salud y dispositivos. Usa el token de lectura
(`Sys.Audit`, que ya tiene). La API de Proxmox no lista los volúmenes lógicos LVM normales, así que la
herramienta tampoco.

Aparte de los comandos que tú mismo apruebas, a propósito no hay herramientas para borrar ni reducir guests, discos o almacenamiento, ni para cambiar firewall, permisos o la red del cluster. Actualizar nodos es opcional y viene apagado; apagar todos los nodos solo existe para un apagado planificado del cluster completo; cualquier otra cosa en el host necesita el `node_run_command` opcional.

La salida de las lecturas pasa por un enmascarado de secretos de mejor esfuerzo (contraseñas, tokens, llaves, credenciales en URLs). Leer un archivo de configuración con credenciales requiere `guest_run_command`, o sea, tu aprobación.

## Actualización

Las instalaciones existentes necesitan volver a ejecutar el instalador manualmente una vez para instalar el actualizador. Tras la aprobación en Telegram, `mcp_update` descarga una etiqueta de versión (`vX.Y.Z`) o `main` del repositorio fijo de GitHub, reinstala y reinicia este servidor; consulta el resultado con `mcp_version`. Los cambios de roles de Proxmox aún requieren volver a ejecutar `pve/install.sh`.

## Requisitos

- Proxmox VE 9 (el rol de lectura usa `VM.GuestAgent.Audit`, que aparece en PVE 9). Versión temprana: pruébala primero en un guest no crítico.
- Guests Debian o Ubuntu para las herramientas SSH (`apt` para las de actualizaciones). Los demás guests igual tienen las herramientas de la API de Proxmox.
- Las VM necesitan el QEMU guest agent instalado y habilitado para que el instalador llegue a ellas (los LXC no necesitan nada).
- Un bot de Telegram (de [@BotFather](https://t.me/BotFather)), el chat id donde llegan las aprobaciones y tu user id de Telegram. Para ver ambos, mándale un mensaje al bot y abre `https://api.telegram.org/bot<token>/getUpdates`.

## Instalación

La instalación oficial corre el servidor en un LXC pequeño con HA. En cualquier nodo del cluster, como root:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- --server lxc
```

Descarga el proyecto en cada ejecución, así que siempre corres la última versión; pon `MCP_REF=<tag o commit>` antes para fijar una. Usa `bash -c "$(curl ...)"` y no `curl ... | bash`: los menús necesitan tu terminal. Como con cualquier script que corres como root, puedes leerlo antes. También sirve clonar: `git clone` del repositorio y ejecutar `pve/install.sh` desde ahí.

El instalador, ejecutado desde el nodo:

1. crea un LXC pequeño para el servidor (Debian 13, sin privilegios, 512 MB, IP fija), o reutiliza el que indiques con `--ct`;
2. crea el usuario `mcp@pve`, los dos tokens de API y las identidades SSH;
3. lista los guests encendidos del cluster y te deja elegir cuáles parear, y cuáles de ellos pueden recibir cambios aprobados (el resto queda solo lectura);
4. configura cada guest desde el nodo, esté en el nodo que esté: los LXC con `pct exec` y las VM con el QEMU guest agent. Lee la llave de host SSH desde dentro de cada guest, así que no hay confianza en el primer uso. Cada guest solo acepta las llaves del MCP desde la IP del LXC;
5. escribe la configuración, te pide el token del bot de Telegram, el chat id y tu user id, copia todo al LXC e instala ahí el servidor (virtualenv, usuario sin privilegios, unidad systemd aislada);
6. si aceptas, agrega el LXC a HA y replica su disco a otro nodo con la replicación ZFS, y te imprime el comando para agregar el servidor a Claude Code.

La configuración vive en el LXC, no en los nodos. Ejecuta el instalador de nuevo, desde cualquier nodo, para parear más guests: lee la configuración desde el LXC, agrega los guests nuevos y conserva tus llaves, tokens y cambios. También acepta flags para uso desatendido (`--ct 110 --ct-ip 192.168.1.70/24 --ct-gw 192.168.1.1 --guests 103,105 --ops-guests 105 --yes`); mira `--help`.

### Por qué un LXC con HA

- **Sobrevive a la caída de un nodo.** Si cae el nodo del LXC, HA lo arranca en otro nodo desde la última copia replicada de su disco. El servidor conoce la API de todos los nodos y pasa al siguiente cuando uno no responde, y llega a los guests por SSH a su propia IP, así que nada en él depende de un nodo en particular.
- **Los hipervisores quedan limpios.** Los nodos no reciben software extra ni guardan secretos del MCP. El LXC no tiene root sobre los nodos salvo que actives el [mantenimiento de nodos](#mantenimiento-de-nodos-opcional), la [ampliación de pools ZFS](#ampliar-un-pool-zfs-opcional), la [creación de LXC](#crear-contenedores-lxc-opcional) o el [pareo de contenedores existentes](#parear-contenedores-existentes-opcional), con llaves amarradas a un script cada una, o los [comandos en los nodos](#comandos-en-los-nodos-opcional), cuya llave no tiene restricciones: si no, el pareo, que necesita root, se hace solo desde el nodo donde ejecutas el instalador.
- **Un fallo en el servidor queda dentro de un contenedor.** Un LXC sin privilegios es una barrera más entre un atacante y el cluster.

### Límites

- **La recuperación no es instantánea.** HA primero tiene que aislar (fencing) el nodo caído y luego arrancar el LXC en otro: cuenta con unos minutos sin MCP.
- **La replicación corre cada 15 minutos.** Una aprobación hecha después de la última copia se pierde en la conmutación; la acción queda pendiente y expira. Nunca se ejecuta dos veces.
- **HA necesita quórum y espacio.** Un cluster de dos nodos necesita un QDevice, y el nodo que sobrevive necesita memoria libre para los guests que HA le mueve. Sin ZFS (o almacenamiento compartido), HA no puede arrancar el LXC en otro nodo.
- **Los guests del nodo caído** también quedan abajo, salvo que estén en HA. El MCP solo podrá decirte que están detenidos.

### Ejecutarlo de nuevo: más guests, actualizaciones, ajustes

Ejecuta el mismo comando otra vez, desde cualquier nodo. Encuentra el LXC que creó (por su hostname, `mcp-proxmox-secure`), lee la configuración desde ahí y reutiliza los tokens de API, las llaves SSH y el token de cliente, así que tus clientes siguen conectados. Los guests ya pareados se mantienen; los que marques se suman. Al final actualiza el servidor a la última versión y lo reinicia.

- **Solo actualizar el servidor**: deja todos los guests sin marcar en el menú, o usa `--guests none`.
- **Cambiar lo que puede hacer el MCP**: agrega `--reconfigure permissions`; ver [Elegir permisos](#elegir-permisos).
- **Cambiar Telegram** (token del bot, chat, aprobadores): agrega `--reconfigure telegram`. Muestra los valores actuales; si respondes vacío, se mantienen.
- **Editar a mano**: `pct exec <vmid> -- nano /etc/mcp-proxmox-secure/config.toml` y luego `pct exec <vmid> -- systemctl restart mcp-proxmox-secure`. Las siguientes ejecuciones conservan tus cambios, salvo lo que está bajo la línea `# --- guests (generated by install.sh) ---`, que se regenera.
- **Secretos de tokens perdidos**: si una ejecución falló después de crear los tokens de API y antes de guardarlos, la siguiente te ofrece reemplazarlos (`--rotate-tokens` en modo desatendido). Reemplazarlos detiene cualquier otro servidor que siga usando los anteriores.

## Otros métodos de instalación

Si un LXC con HA no calza con tu instalación, puedes instalar el servidor en un nodo de Proxmox, correrlo con Docker Compose o como proceso local, o hacerlo todo a mano. Ver [Otros métodos de instalación](docs/other-install-methods.es.md).

## Elegir permisos

En la primera ejecución el instalador explica cada permiso, con lo que necesita y lo que arriesga, y pregunta
cuáles dar: `all` (todos, incluido [root en los nodos](#comandos-en-los-nodos-opcional)), `none` (solo lectura) o una lista. El servidor solo expone las herramientas de lo que
diste, así que el asistente no ve las demás. La lectura siempre está activa.

| Permiso | Para qué | Necesita | Herramientas |
| --- | --- | --- | --- |
| `power` | Arrancar, apagar y reiniciar guests | `VM.PowerMgmt` en `/vms` | `guest_start`, `guest_power` |
| `snapshots` | Tomar snapshots, volver atrás y tomar uno antes de cada cambio aprobado | `VM.Snapshot`, `VM.Snapshot.Rollback` en `/vms` | `guest_snapshot`, `guest_rollback` |
| `config` | Cambiar CPU, memoria, red, opciones y tamaño de disco; listar discos de guests | `VM.Config.*` en `/vms` | `guest_configure`, `guest_resize_disk`, `storage_content` |
| `replication` | Crear y ejecutar jobs de replicación | `VM.Replicate` en `/vms` | `replication_create`, `replication_run` |
| `ha-rules` | Decidir dónde ejecuta HA cada guest | `Sys.Console` en `/`, sin propagar | `cluster_ha_rule_set` |
| `cluster-shutdown` | Apagado planificado del cluster completo | `Sys.PowerMgmt` en `/nodes`, `Sys.Console` en `/` | `cluster_shutdown`, `cluster_ha_restore` |
| `commands` | Reiniciar servicios, actualizar paquetes y ejecutar comandos dentro de los guests que marques | Llave SSH, root en esos guests | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command` |
| `node-maintenance` | Actualizar los nodos; ver [Mantenimiento de nodos](#mantenimiento-de-nodos-opcional) | Llave SSH root en los nodos, un script | `node_upgrade`, `node_maintenance_status` |
| `grow-storage` | Ampliar un pool ZFS que está sobre un volumen LVM; ver [Ampliar un pool ZFS](#ampliar-un-pool-zfs-opcional) | La misma llave SSH y script que `node-maintenance` | `node_zfs_grow` |
| `create-lxc` | Crear contenedores; ver [Crear contenedores LXC](#crear-contenedores-lxc-opcional) | Cuatro roles, cada uno en una ruta, y una llave SSH root en los nodos, un script | `lxc_*` |
| `pair-guests` | Parear contenedores que ya existen; ver [Parear contenedores existentes](#parear-contenedores-existentes-opcional) | La misma llave SSH y script que `create-lxc` | `lxc_pair` |
| `node-commands` | Ejecutar cualquier comando como root en los nodos; ver [Comandos en los nodos](#comandos-en-los-nodos-opcional) | Llave SSH root **sin restricciones** en los nodos | `node_run_command` |

Los cinco últimos vienen apagados. Home Assistant es una opción aparte (`--homeassistant`).

> [!WARNING]
> Sin `snapshots`, los comandos aprobados y los cambios en Home Assistant se ejecutan sin forma automática de
> volver atrás. El mensaje de aprobación dice "Snapshot first: no". Los snapshots automáticos ya tomados se quedan
> hasta que los borres.

**Cambiarlos después**, desde cualquier nodo:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

Muestra los actuales y vuelve a preguntar; `--permissions power,snapshots,commands` lo hace sin preguntar. Después
reconecta tus clientes MCP para que vean la nueva lista de herramientas. Las demás ejecuciones conservan tu
elección, y las instalaciones anteriores a esta opción conservan todo lo que tenían.

Lo que dejas fuera se revoca, no solo se esconde: el instalador quita los privilegios de Proxmox y las llaves SSH
de los nodos. En `commands` borra la llave root del servidor; su mitad pública queda en los guests hasta que
los parees de nuevo, lo que importa si alguien copió la privada. Si lo das de nuevo, la llave es nueva: vuelve a
parear esos guests con `--ops-guests`, o con `lxc_pair` si los creó el servidor.

## Permisos en Proxmox

Esto es lo que reciben los tokens con todos los permisos dados.

`mcp@pve` recibe dos tokens con separación de privilegios que expiran a los 180 días:

- `mcp@pve!read`: `Sys.Audit`, `Sys.Syslog`, `VM.Audit`, `VM.GuestAgent.Audit`, `Datastore.Audit`, `Pool.Audit` y `SDN.Audit` en `/`.
- `mcp@pve!ops`: `VM.PowerMgmt`, `VM.Snapshot`, `VM.Snapshot.Rollback` y los privilegios `VM.Config.*` (CPU, memoria, disco, red, opciones, tipo de hardware, CD-ROM, cloud-init) y `VM.Replicate` en `/vms`, usados solo en solicitudes aprobadas de `guest_configure`, `guest_resize_disk`, `replication_create` y `replication_run`, más `Datastore.Audit` (solo lectura) en `/storage` para `storage_content`: Proxmox solo lista los discos de un guest a un token que además tiene `VM.Config.Disk` sobre él, así que esa lectura pasa por este token. Cada ejecución del instalador pone estos roles al día. Proxmox sigue reservando a `root@pam` los bind mounts del host, las claves LXC crudas, `args` y los hook scripts. El token ops también tiene `Sys.Console` en `/` sin propagación, solo para `cluster_ha_rule_set` y los estados HA de `cluster_shutdown` y `cluster_ha_restore`, y `Sys.PowerMgmt` en `/nodes` (rol `MCPPower`), solo para `cluster_shutdown`. Si activas la [creación de LXC](#crear-contenedores-lxc-opcional) gana cuatro roles más, cada uno en una sola ruta.

Ninguno tiene `Sys.Modify`. `Sys.Console` no se propaga desde `/`, así que no alcanza la shell de un nodo (`/nodes/<nodo>`).

## Jobs de replicación

`replication_status` muestra todos los jobs de replicación, `storage_content` lista los volúmenes de un
storage en un nodo (por ejemplo los discos replicados en el destino) y dos herramientas cambian jobs
tras la aprobación en Telegram: `replication_create` agrega un job de un guest hacia otro nodo (ZFS
local, cada `*/15` por defecto, límite opcional en MB/s) y `replication_run` ejecuta ya un job existente.
No hay herramienta para borrar un job ni un volumen: borrar un job también borra la copia en el destino.

**"No common base snapshot on volume(s)"** significa que el destino tiene un volumen de ese VMID sin
ningún snapshot en común con el disco de origen, así que la sincronización incremental no puede seguir.
La causa típica es un guest destruido y creado de nuevo con el mismo VMID mientras su job (y la copia
vieja en el destino) seguían ahí. El propio mensaje de Proxmox sugiere borrar ese volumen en el destino
o borrar y recrear el job. Para repararlo:

1. `replication_status` y `storage_content(nodo destino, storage, vmid)`: ver el job que falla y el
   volumen viejo en el destino.
2. En un nodo, como root (ninguna herramienta lo hace, a propósito): `pvesr delete <job>`, que también
   borra la copia en el destino; si el job ya no existe pero el volumen sigue listado, bórralo en el nodo
   destino con `zfs destroy -r <pool>/<volumen>` tras confirmar que el guest corre en otro nodo.
3. `replication_create` para el guest y `replication_run` para el job nuevo; luego `replication_status`
   hasta que muestre una última sincronización y ningún fallo.

El instalador avisa cuando crea un LXC nuevo para el servidor cuyo VMID todavía tiene un job de un
guest anterior. Para evitarlo, destruye guests con `pct destroy <vmid> --purge` o
`qm destroy <vmid> --purge`, que también elimina sus jobs de replicación.

## Mantenimiento de nodos (opcional)

Con `--node-maintenance yes` el instalador deja que el servidor actualice los nodos de Proxmox.
`node_upgrade` (con aprobación en Telegram) ejecuta un ciclo en un nodo: activa el modo mantenimiento
de HA, espera a que sus servicios HA migren, ejecuta `apt-get dist-upgrade` conservando los archivos de
configuración existentes, reinicia solo si se instaló un kernel más nuevo (y `reboot` es true) y luego
desactiva el modo mantenimiento para que los servicios vuelvan. `node_maintenance_status` muestra el
estado y el log. El mensaje de aprobación lista las actualizaciones pendientes, los servicios HA que se
moverán, los guests sin HA encendidos que un reinicio detiene y la memoria que esos guests HA pueden
necesitar frente a la libre en los otros nodos (es un aviso, porque el ARC de ZFS cuenta como usado).
El servidor sigue el ciclo hasta tres horas y avisa en Telegram cómo terminó.

- De a un nodo: el nodo se niega a iniciar un ciclo si el cluster no tiene quórum, si algún nodo está
  caído o si otro nodo ya está en mantenimiento.
- Los servicios HA que no pueden salir del nodo (por ejemplo un contenedor con un USB y una regla de
  afinidad estricta) deben ir en `allow_stay`; si no, el ciclo se rinde a los 20 minutos, sale del modo
  mantenimiento y no actualiza nada. Esos servicios se detienen mientras el nodo reinicia.
- Verifica que los otros nodos tengan espacio para los servicios que se mueven.
- El ciclo corre en el nodo (`systemd-run`), así que sigue aunque el LXC del servidor migre.

Cómo: una cuarta llave SSH, `mcp-node`, va al `authorized_keys` de root en cada nodo, amarrada con
`command="/usr/local/sbin/mcp-node-ops",restrict,from="<IP del servidor>"`. Ese dispatcher acepta solo
`status` y `start` con este permiso; no da shell. Aun así es una llave root en tus hipervisores guardada en el servidor:
quien tome el servidor puede, sin Telegram, actualizar y reiniciar un nodo a la vez. Déjalo apagado si
eso no es aceptable. Ejecuta el instalador de nuevo con `--node-maintenance no` para quitar la llave de
los nodos.

## Ampliar un pool ZFS (opcional)

Algunos nodos tienen su pool ZFS sobre un volumen LVM, con espacio sin asignar en el grupo de volúmenes. Con el
permiso `grow-storage`, `node_zfs_grow(node, pool, add_gib)` le da al pool parte de ese espacio tras aprobación en
Telegram: en el nodo, `lvextend` y luego `zpool online -e`. La API de Proxmox no lo ofrece. El pool sigue en
línea y no se mueven datos. ZFS toma el volumen completo, incluido lo que una ampliación anterior dejó sin usar.

> [!WARNING]
> **No se puede deshacer.** Un pool ZFS no se puede reducir, así que el espacio no vuelve al grupo de volúmenes.
> El mensaje de aprobación lo dice, con los tamaños del volumen, del pool y del espacio sin asignar, antes y
> después.

El nodo comprueba todo esto al pedirlo y otra vez tras tu aprobación; si algo no se cumple, no cambia nada:

- el pool está `ONLINE` y su único dispositivo es un volumen LVM lineal (sin espejos, dispositivos de log o caché
  aparte, particiones ni volúmenes thin o en stripe);
- el pool sigue sobre el mismo volumen (por su UUID de LVM) y con el tamaño que mostró el mensaje, así que una
  aprobación no puede ampliar otro volumen ni el mismo dos veces;
- queda sin asignar el 5% del grupo de volúmenes, y al menos 1 GiB. En cada nodo se amplía un pool a la vez.

Solo amplía: no hay forma de pedir un tamaño menor. Si `lvextend` funciona y ZFS no toma el espacio, la acción
falla, avisa que el volumen ya creció y da el comando para terminar a mano. ZFS suma espacio en bloques fijos, así
que agregar muy poco a un pool grande puede no notarse.

**Qué cuesta.** Usa la llave `mcp-node` descrita arriba. Su comando forzado pasa a ser `mcp-node-ops storage` (o
`maintenance storage`), y el script del nodo hace cumplir cuál de los dos diste: este permiso por sí solo no puede
actualizar ni reiniciar un nodo. Quien tome el servidor podría, sin Telegram, darle a ZFS todo el espacio sin
asignar menos la reserva. No se pierden datos, pero ese espacio no puede volver a LVM.

Viene apagado. Para activarlo, ejecuta de nuevo el instalador y agrega `grow-storage` a la lista que muestra:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

## Comandos en los nodos (opcional)

Hay trabajo que solo existe en el hipervisor: leer sus sensores, instalar un exportador, editar un archivo de `/etc`.
Con el permiso `node-commands`, `node_run_command(node, command)` ejecuta un comando de shell como root en un nodo
de Proxmox, después de que apruebas su texto exacto en Telegram. Los comandos que solo leen también se aprueban.

> [!WARNING]
> **Es el permiso más amplio que hay.** La aprobación la exige el servidor, no el nodo: la llave en sí acepta
> cualquier comando. Quien tome el control del servidor tiene, sin Telegram, root en todos los nodos, y con eso
> todos los guests, discos y respaldos que los nodos alcanzan. Elegir solo algunos nodos no ayudaría, porque los
> nodos de Proxmox tienen SSH root entre sí. Los demás permisos mantienen al servidor lejos de eso; este no.

- **No hay snapshot de un nodo** ni forma automática de volver atrás. El mensaje lo dice. Pide que el comando
  respalde lo que edita, y ten tus propios respaldos fuera del cluster.
- Un comando con caracteres invisibles o de control se rechaza: lo que lees en Telegram es lo que se ejecuta.
- El servidor espera hasta 30 minutos. Si se corta la conexión o se acaba el tiempo, el comando puede seguir
  corriendo en el nodo: el resultado lo avisa.
- Cada comando queda en la auditoría del servidor y en el journal del nodo (`journalctl -t mcp-node-shell`). Root
  puede borrar ese journal: es un registro, no una protección.

Cómo: una llave SSH más, `mcp-shell`, en el `authorized_keys` de root de cada nodo, aceptada solo desde la IP del
servidor y ejecutada a través de `/usr/local/sbin/mcp-node-shell`, que registra el comando y lo ejecuta.

Viene apagado; `--permissions all` lo incluye. Para activarlo, ejecuta de nuevo el instalador y agrega
`node-commands` a la lista que muestra:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

Apágalo de la misma forma cuando ya no lo necesites: el instalador quita la llave de los nodos y borra la copia
del servidor.

## Crear contenedores LXC (opcional)

Con `--create-lxc yes` el instalador permite que el servidor cree contenedores LXC **sin privilegios**.
Viene apagado porque amplía lo que el servidor tiene en sus manos; lee antes el costo, más abajo. Pregunta
el único storage para discos, el único storage para plantillas y el único bridge que podrán usar los
contenedores nuevos (`--create-storage`, `--create-template-storage`, `--create-bridge`). Sin esto las
herramientas `lxc_*` no existen.

| Herramienta | Qué hace |
| --- | --- |
| `lxc_create_options` | Lectura: siguiente VMID libre, plantillas descargadas y disponibles en un nodo, espacio en disco, bridge |
| `lxc_template_download` | Tras aprobación: el nodo descarga una plantilla de sistema del índice de Proxmox, con checksum verificado |
| `lxc_create` | Tras aprobación: crea el contenedor (núcleos, memoria, swap, disco, DHCP o IPv4 fija, zona horaria, onboot, nesting, keyctl) y lo arranca. El mensaje muestra todos los parámetros |
| `lxc_pair` | Tras aprobación: instala el lado del guest, con acceso `read` u `ops`, para que las herramientas `guest_*` funcionen dentro |

Un contenedor Debian 13 para Docker es `lxc_create` con `nesting` y `keyctl` activados (Proxmox documenta
keyctl como necesario para Docker en un contenedor sin privilegios) y después `lxc_pair` con `ops`.

- **Nunca sobrescribe un VMID.** Proxmox rechaza uno en uso salvo que se envíen `force` y `restore`, y el
  servidor nunca los envía.
- **Sin contraseña.** El contenedor queda sin contraseña de root: usa las herramientas `guest_*` o
  `pct enter <vmid>`.
- **Sin herramienta para borrar.** Un contenedor que no quieras se elimina a mano: `pct destroy <vmid> --purge`.
- **DHCP.** El pareo guarda la dirección del contenedor: resérvala en tu router, o ejecuta `lxc_pair` otra vez
  si cambia. El pareo es para Debian y Ubuntu, y puede necesitar internet en el contenedor para instalar `sudo`.
- No se admiten bridges gestionados por SDN (VNets), etiquetas VLAN ni IPv6.

**Qué exige Proxmox.** [`POST /nodes/{node}/lxc`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/lxc)
pide `VM.Allocate` en `/vms/{vmid}` o en un pool, `Datastore.AllocateSpace` en el storage y `SDN.Use` en el
bridge; descargar plantillas pide `Datastore.AllocateTemplate`. Un token puede activar `nesting` en un
contenedor sin privilegios; **`keyctl` y las demás features no: Proxmox las reserva a `root@pam`**, y un token de
API nunca cuenta como tal, ni siquiera uno de root. El pareo necesita `pct exec`, que no existe en la API.
Por eso esos dos pasos usan otra llave SSH, `mcp-create`, en el `authorized_keys` de root de cada nodo,
amarrada con `command="/usr/local/sbin/mcp-create-ops create",restrict,from="<IP del servidor>"` a un script con dos
verbos, `keyctl` y `pair`.

**Qué cuesta.** El token ops gana, cada uno en una sola ruta:

| Rol | Privilegio | Ruta |
| --- | --- | --- |
| `MCPCreateCT` | `VM.Allocate`, `VM.PowerMgmt`, `VM.Config.*` (CPU, memoria, disco, red, opciones) | `/pool/mcp-created` |
| `MCPCreateDisk` | `Datastore.AllocateSpace` | `/storage/<discos>` |
| `MCPCreateTemplate` | `Datastore.AllocateTemplate` | `/storage/<plantillas>` |
| `MCPCreateNet` | `SDN.Use` | `/sdn/zones/localnetwork/<bridge>` |

`VM.Allocate` también permite destruir; por eso va en un pool y no en `/vms`: el token solo puede destruir
contenedores que él creó. El script tampoco acepta guests fuera de ese pool (salvo que des
[`pair-guests`](#parear-contenedores-existentes-opcional)), y el token no puede meter otros en él. Quien tome el servidor podría, sin Telegram, crear contenedores hasta llenar el storage,
destruir los del pool, subir o reemplazar plantillas e ISO en el storage de plantillas, y tener root
dentro de los contenedores del pool. **No agregues otros guests al pool `mcp-created`**: le darías al servidor
el poder de destruirlos y entrar en ellos.

**En una instalación existente**, `mcp_update` no basta, porque no puede cambiar roles ni nodos. Ejecuta el
instalador una vez más en un nodo, como root:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --create-lxc yes
```

Las siguientes ejecuciones conservan la elección. `--create-lxc no` quita los privilegios y la llave (con
`pair-guests` activo la llave se queda, solo para parear); los
contenedores, su pareo y el pool se quedan.

## Parear contenedores existentes (opcional)

El instalador parea guests, desde un nodo. Con el permiso `pair-guests`, `lxc_pair` también acepta **cualquier
contenedor sin privilegios encendido** del cluster, por ejemplo uno que creó otro script, tras aprobación en
Telegram. El mensaje avisa cuando el contenedor no lo creó este servidor. Viene apagado y no necesita
`create-lxc`.

- Las VM y los contenedores privilegiados se siguen pareando con el instalador (`--add-guests`), igual que los
  guests que él ya pareó. El LXC del propio servidor se rechaza.
- Solo Debian y Ubuntu; el acceso `ops` necesita el permiso `commands`.
- Los tokens de API no ganan nada. Usa la llave `mcp-create` descrita arriba: su comando forzado pasa a ser
  `mcp-create-ops pair` (o `create pair`), y el script del nodo hace cumplir cuál de los dos diste.

**Qué cuesta.** Sin él, la llave solo alcanza los contenedores del pool `mcp-created`. Con él, quien tome el
servidor puede, sin Telegram, parear todos los contenedores sin privilegios del cluster y, si diste
`commands`, ser root en todos. Sin `commands` obtiene los diagnósticos de solo lectura.

Para activarlo, ejecuta de nuevo el instalador y agrega `pair-guests` a la lista que muestra:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

Al quitarlo, la llave pierde ese acceso; los contenedores ya pareados siguen pareados.

## Apagado planificado del cluster

Para trabajar en la alimentación del cluster (cambiar una zapatilla, un UPS), `cluster_shutdown`
apaga todos los nodos en orden, con una sola aprobación en Telegram:

1. Guarda el estado de cada recurso HA en `ha-before-shutdown.json`, junto a `state.db`.
2. Pone en `stopped` cada recurso HA encendido y espera, hasta 15 minutos, a que el gestor HA
   los reporte todos detenidos. Nada migra: en un cluster que mezcla nodos Intel y AMD una
   migración en vivo puede botar una VM. Si alguno no se detiene a tiempo, los nodos siguen
   arriba y la acción falla; `cluster_ha_restore` deshace la detención.
3. Pone el LXC de este servidor en `ignored`, para que HA lo deje corriendo lo suficiente para
   mandar los apagados. Lo encuentra por su nombre, que el instalador fija igual al hostname
   `mcp-proxmox-secure`. El LXC necesita `onboot=1` (el instalador lo pone); sin eso la
   solicitud se rechaza, porque el servidor tiene que volver solo.
4. Pide apagarse a cada nodo en línea, su propio nodo al final. Los guests fuera de HA se
   apagan con su nodo y vuelven a arrancar si tienen `onboot=1`.

Enciende los nodos a mano. Cuando el cluster tenga quórum (2 de 3 nodos), llama
`cluster_ha_restore`: tras la aprobación devuelve cada recurso HA a su estado guardado
(incluido el LXC de este servidor) y borra el archivo. Los guests arrancan donde los pongan sus
reglas de afinidad; un guest detenido se mueve en frío, nunca en vivo. Mientras no restaures,
los guests HA siguen detenidos. Un segundo `cluster_shutdown` se rechaza mientras haya estados
guardados.

Si tu servidor DNS (por ejemplo Pi-hole) es uno de los guests HA, se detiene en el paso 2: los
apagados de los nodos usan las IP de los nodos y no lo necesitan, pero puede que el aviso de
Telegram no llegue. Al volver, tus clientes quizás no resuelvan el nombre de este servidor hasta
que vuelva el DNS: arranca primero el guest DNS (`ha-manager set ct:<id> --state started`) o pon
el nombre del servidor en tu archivo hosts.

**Riesgo.** Es la única herramienta que actúa sobre los hosts de Proxmox por la API, y rompe a
propósito la regla de "solo guests". El token ops gana `Sys.PowerMgmt` en `/nodes`: quien
tenga ese token, sin pasar por Telegram, podría apagar o reiniciar todos los nodos, y cambiar
estados HA con `Sys.Console` en `/`. La aprobación la impone este servidor, no Proxmox. Protege
el archivo del token como una contraseña de root. Para quitar la capacidad,
ejecuta el instalador sin el permiso `cluster-shutdown` (ver [Elegir permisos](#elegir-permisos)). Si no encuentra el LXC del servidor (otro
método de instalación, otro nombre), el mensaje de aprobación lo dice: en ese caso el servidor
podría detenerse antes de apagar los nodos, y terminas a mano con `shutdown -h now` en cada
nodo y después `ha-manager set <sid> --state started`. Los estados guardados están en el JSON.

## Home Assistant OS (opcional)

Home Assistant OS no tiene un SSH donde se pueda encerrar a un usuario de solo lectura: el root del
host (puerto 22222) es solo para desarrolladores y no tiene soporte, y la app de SSH entrega el CLI
`ha`, que controla todo el Supervisor ([documentación de Home Assistant](https://developers.home-assistant.io/docs/operating-system/debugging/)).
Por eso el servidor usa la [API REST](https://developers.home-assistant.io/docs/api/rest/), con un
token de larga duración. Las herramientas de Proxmox siguen funcionando sobre la VM (estado,
snapshots, energía, rollback).

Configuración:

1. En Home Assistant, crea un usuario dedicado (p. ej. `mcp`), entra con él y crea un token de larga
   duración (Perfil > Seguridad). Hazlo
   administrador: sin eso `ha_log`, `ha_app_restart` y `ha_backup` reciben HTTP 401, porque Home
   Assistant solo deja a los administradores llegar a los logs y acciones del Supervisor. Activa
   "Solo puede iniciar sesión desde la red local" en ese usuario.
2. Ejecuta el instalador con `--homeassistant http://<dirección-ha>:8123`. Pide el token (o usa
   `--ha-token-file F`) y el VMID de la VM de Home Assistant (`--ha-vmid`, o `none`), a la que se le toma
   un snapshot de Proxmox antes de cada cambio. Las ejecuciones siguientes lo conservan;
   `--homeassistant none` lo quita.

| Herramienta | Qué hace |
| --- | --- |
| `ha_status` | Versión, estado, modo seguro y de recuperación |
| `ha_updates` | Todas las entidades de actualización: Core, Supervisor, OS, apps; versión instalada y última |
| `ha_log` | Últimas líneas del log de Core, del Supervisor, del host o de una app, con filtro opcional (se leen del journal del Supervisor; requiere token de administrador) |
| `ha_update_install` | Tras aprobación: `update.install` de una entidad, con backup de Home Assistant antes si la entidad lo permite |
| `ha_app_restart` | Tras aprobación: reinicia una app (add-on) |
| `ha_restart` | Tras aprobación: reinicia Home Assistant Core |
| `ha_backup` | Tras aprobación: backup parcial (configuración y las apps indicadas) |

La lista es cerrada: no hay herramienta que llame una acción cualquiera de Home Assistant. Las
actualizaciones de Core y del OS reinician Home Assistant y cortan la conexión mientras corren; el
resultado lo indica, y `ha_status` y `ha_updates` muestran cómo terminó unos minutos después. Las
herramientas usan los nombres nuevos (`hassio.app_restart`) o los antiguos (`hassio.addon_restart`),
según los que tenga tu Home Assistant.

> [!WARNING]
> Los tokens de Home Assistant no se pueden acotar: el token puede todo lo que puede su usuario, y vive
> en el servidor. Quien tome el servidor controla Home Assistant, y con él lo que esté conectado en tu
> casa (cerraduras, alarma, cámaras), sin pasar por Telegram. No lo actives si eso no es aceptable.

## Dentro de cada guest

Para añadir guests a un servidor que ya está instalado y en ejecución, desde
un nodo Proxmox ejecuta:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- --add-guests
```

El instalador detecta el LXC llamado `mcp-proxmox-secure`, muestra los guests
disponibles y permite elegir cuáles pueden recibir cambios aprobados por Telegram.
Los guests ya configurados se conservan; volver a seleccionar uno permite cambiar
su nivel de acceso. Si hay varios servidores, añade `--ct VMID`. El proceso actualiza
la configuración y reinicia el servicio; no modifica HA ni la replicación. La
instalación dentro de los guests se hace desde el nodo, no mediante una solicitud
de Telegram.

Para que el asistente pueda leer un archivo de log, agrega su ruta absoluta a `/etc/mcp-guest/logs.allow` en ese guest. Para dejar un guest en solo lectura más adelante, ejecuta el instalador de nuevo para ese guest sin marcarlo para cambios: su llave ops queda revocada.

## Conectar un cliente

Dale a cada cliente su propio token, así el mensaje de aprobación te dice quién pidió la acción. La
primera instalación crea uno llamado `claude-code`; crea más ejecutando el instalador de nuevo con
`--add-client <nombre>` (por ejemplo `codex` o `n8n`). El token se muestra una sola vez; ejecutarlo de
nuevo con el mismo nombre lo reemplaza.

Claude Code (`-s user` lo deja disponible en todas las carpetas):

```bash
claude mcp add --transport http proxmox http://<servidor-mcp>:8765/mcp \
  --header "Authorization: Bearer <token>" -s user
```

Codex (`~/.codex/config.toml`, con el token en la variable de entorno `PROXMOX_MCP_TOKEN`):

```toml
[mcp_servers.proxmox]
url = "http://<servidor-mcp>:8765/mcp"
bearer_token_env_var = "PROXMOX_MCP_TOKEN"
```

Las llamadas que requieren aprobación esperan hasta 60 segundos, así que dale a cualquier cliente un timeout de herramienta mayor.

Usa `https://` una vez activado HTTPS (ver [HTTPS sin exponer el servidor](#https-sin-exponer-el-servidor)). Cualquier cliente que hable Streamable HTTP y pueda enviar un token bearer funciona igual.

### Plugin con skills (Claude Code, Codex)

El repositorio también es un plugin. Trae skills que le dan al agente una forma fija de trabajar en vez de improvisar: `operating-workflow` (evaluar, investigar, proponer, aplicar, verificar, informar), `assess-request`, `read-logs`, `debug-service`, `propose-change`, `apply-change`, `verify-change`, y las de dominio `update-guest`, `homeassistant-maintenance`, `cluster-health` y `create-lxc`. Están en [`skills/`](skills/) (en inglés).

Claude Code: el plugin además conecta el servidor; al instalarlo pide su URL (con `/mcp`) y tu token, que queda en el llavero del sistema. Si no aparece el diálogo (instalado desde la terminal, o una extensión de VS Code antigua), ejecuta `/plugin configure mcp-proxmox-secure@mcp-proxmox-secure` en una sesión. Si agregaste el servidor a mano con `claude mcp add`, quítalo antes (`claude mcp remove proxmox -s user`) para que no quede dos veces.

```text
/plugin marketplace add felipegodoycc/mcp-proxmox-secure
/plugin install mcp-proxmox-secure@mcp-proxmox-secure
```

Codex y otros clientes que leen [Agent Plugins](https://agent-plugins.org) (`plugin.json` en la raíz) reciben solo las skills; conecta el servidor como arriba. Codex: `codex plugin marketplace add felipegodoycc/mcp-proxmox-secure`.

### n8n

n8n tiene dos nodos MCP, y aquí se comportan distinto
([documentación de n8n](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-langchain.mcpclient)):

- **MCP Client Tool**, conectado a un nodo AI Agent: el modelo lee el esquema de las herramientas y
  completa todos los argumentos, incluidos `explanation` y `reason`. No hay que hacer nada especial.
- **MCP Client**, un paso normal del flujo sin agente: eliges la herramienta y escribes sus parámetros
  a mano. Toda herramienta que pide aprobación exige `explanation` y `reason`, así que un flujo que no
  los incluye falla con un error de validación (los flujos armados antes de que existiera `explanation`
  se rompen así). Complétalos tú. Telegram igual los marca como "escrito por el modelo, no
  verificado", aunque aquí los escribió quien armó el flujo.

> [!WARNING]
> Con el nodo MCP Client, la explicación es texto fijo del flujo y nada verifica que coincida con los
> parámetros. Juzga la acción y el comando del mensaje de aprobación, no la explicación.

## Mensajes de aprobación en Telegram

Cada solicitud llega como un mensaje con el destino, la acción, el comando o los cambios exactos en un
bloque de código, qué hace (en las herramientas fijas, un texto fijo del servidor), la explicación del
modelo sobre lo que hará (toda herramienta que pide aprobación exige el argumento `explanation`;
marcada como no verificada), el motivo que dio el modelo (marcado como no verificado), si se toma snapshot antes,
cuándo vence, el token de cliente que la pidió y el nombre que la aplicación cliente declara de sí
misma (lo que prueba quién es, es el token; el nombre de la aplicación es autodeclarado). Al apretar un
botón se actualiza ese mismo mensaje (aprobado, rechazado, terminado o fallido, y por quién) y se
quitan sus botones, para que una solicitud ya decidida no se pueda volver a apretar; el resultado llega
como respuesta a él. Una solicitud vencida conserva sus botones hasta que alguien aprieta uno, y eso
solo la marca como vencida. Todo lo que viene del modelo, de un guest o de un comando se
escapa, así que no puede agregar formato ni enlaces.

## HTTPS sin exponer el servidor

Algunos clientes solo aceptan HTTPS (NanoClaw, por ejemplo, rechaza HTTP plano a todo lo que no sea localhost), y un certificado autofirmado rompe la verificación TLS en todos los clientes. El instalador puede obtener un certificado real de Let's Encrypt mientras el servidor sigue solo en tu LAN, con un desafío DNS: Let's Encrypt solo lee un registro TXT temporal en el DNS público, nunca se conecta al servidor, y no se abre ningún puerto ni túnel.

Necesitas un dominio en Cloudflare, un token de API con **Zone → DNS → Edit** solo sobre esa zona (la plantilla "Editar zona DNS"; sin caducidad, o acme.sh no podrá renovar) y el id de la zona (su página Overview, sección API). Luego:

1. Apunta un nombre al LXC en tu DNS **local** (Pi-hole, router), por ejemplo `mcp.example.com → 192.0.2.70`. No necesita registro público; un registro público "DNS only" hacia la IP privada también funciona, pero publica esa dirección.
2. Ejecuta el instalador de nuevo con `--tls-domain mcp.example.com`. Pide el token (oculto) y el id de zona, o los toma de `--tls-cf-token-file` y `--tls-cf-zone-id`.

Dentro del LXC, [acme.sh](https://github.com/acmesh-official/acme.sh) (una versión fijada) emite el certificado, lo instala en `/etc/mcp-proxmox-secure-tls/`, configura `tls_cert` y `tls_key`, y lo renueva desde cron, reiniciando el servidor cada vez. El instalador comprueba que `https://<nombre>:8765/mcp` responda. HTTP plano deja de funcionar: cambia la URL de cada cliente a `https://<nombre>:8765/mcp`. `--tls-domain none` vuelve a HTTP.

El token queda en el LXC (`/root/.acme.sh/account.conf`) para las renovaciones: quien tenga root ahí podría editar registros DNS de esa zona. El nombre aparece en los registros públicos de Certificate Transparency, como todo certificado público; eso revela el nombre, no da acceso.

## Exposición

Mantén el servidor en tu LAN o en una VPN como Tailscale, y activa TLS (`tls_cert`, `tls_key`). claude.ai en web y móvil no llega a direcciones privadas y exige OAuth para los conectores remotos, que este servidor no implementa. Usa Claude Code o tus propios agentes desde dentro de tu red.

## Modelo de seguridad

Lee [SECURITY.md](SECURITY.md) (en inglés) antes de desplegar. En resumen:

- Es el guest, no el servidor, quien decide qué puede hacer la llave de lectura.
- La llave ops es root en cada guest que la tiene, y vive en el servidor. Quien tome el servidor puede usarla **sin** Telegram. Trata la máquina que lo corre como un jump host: mínima, actualizada y no expuesta. Con `node-commands` activo, lo mismo vale para root en todos los nodos de Proxmox.
- El motivo que aparece en Telegram lo escribe el modelo. Juzga el comando, no la historia.

## Hoja de ruta

- Certificados SSH de corta duración firmados solo tras la aprobación, para que un servidor comprometido no tenga una llave root permanente.
- Elicitation de MCP como confirmación extra en clientes interactivos.

## Desarrollo

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
shellcheck guest/* pve/*.sh pve/mcp-*-ops   # pve/install.sh se prueba con comandos de Proxmox simulados en tests/
```

## Licencia

MIT
