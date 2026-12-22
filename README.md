# Monitor de servicios por Telegram

Bot para administradores de servidores Linux que necesitan detectar la caída de aplicaciones, servicios y tareas programadas, y recibir alertas de recuperación desde cualquier lugar.

![Demostración de los avisos de fallo y recuperación](docs/demo.png)

**Demo** · [Ejemplos de avisos](docs/demo.png) (datos ilustrativos).

## Características principales

- Supervisa puertos HTTP y TCP, endpoints de salud y servicios del sistema y del usuario.
- Detecta timers de systemd inactivos, ejecuciones omitidas, fallidas, que no arrancaron y que superan la duración prevista.
- Descubre los timers de salud de Podman, cuyos nombres cambian al recrear los contenedores.
- Envía avisos iniciales, actualizaciones de incidentes y notificaciones de recuperación. Los fallos persistentes se notifican sin repetir mensajes en cada revisión.
- Ofrece una consulta del servidor mediante `/estado` y ayuda mediante `/ayuda`.
- Conserva el estado de las incidencias durante los reinicios y arranca automáticamente mediante systemd.

## Stack tecnológico

| Componente | Tecnología |
| --- | --- |
| Interfaz | Telegram Bot API y comandos de chat |
| Monitor | Python 3, biblioteca estándar (HTTP, sockets y subprocesos) |
| Supervisión | systemd, systemctl, journalctl y Podman |
| Configuración y datos | JSON y estado persistente local |
| Entorno | Linux con systemd y conexión HTTPS saliente a Telegram |

## Instalación y uso rápido

### 1. Configurar las comprobaciones

En el servidor Linux, clona el repositorio. Se requiere Python 3. El monitor utiliza la biblioteca estándar, por lo que puede ejecutarse sin instalar paquetes Python adicionales.

```bash
git clone https://github.com/GUSTAVOIVANGQ/monitor-servidor.git
cd monitor-servidor
if [ ! -f config.json ]; then cp config.example.json config.json; fi
nano config.json
python3 monitor.py --check
```

Sustituye los puertos, servicios y timers de ejemplo por los de tu servidor. Para cada timer de calendario se indican sus horas locales y un margen de tolerancia. Para los timers de intervalo se configura el máximo tiempo entre ejecuciones. Si los contenedores utilizan healthchecks de Podman, añade `system`, `user` o ambos a `podman_healthcheck_scopes` según los ámbitos que deban supervisarse.

### 2. Crear y vincular el bot

1. Crea un bot en [@BotFather](https://t.me/BotFather) con el comando `/newbot`.
2. Guarda su token en un archivo llamado `token`, dentro del proyecto, y genera un código privado de vinculación.

```bash
umask 077
read -rs -p 'Token de Telegram: ' bot_token
printf '\n'
printf '%s\n' "$bot_token" > token
unset bot_token
python3 -c 'import secrets; print(secrets.token_hex(10))' > pairing
chmod 600 token pairing
python3 monitor.py
```

En otra terminal, consulta el código con `cat pairing`. Abre el bot en Telegram, pulsa **Iniciar** y envía `/vincular CODIGO`, sustituyendo `CODIGO` por el valor mostrado. El código se consume tras vincular el primer chat privado autorizado.

### 3. Ejecutar permanentemente con systemd

Después de vincular el bot, detén la ejecución interactiva con `Ctrl+C` e instala el monitor como servicio del usuario.

```bash
install -d -m 700 "$HOME/.local/share/monitor-servidor"
install -m 600 monitor.py config.json token chat_id "$HOME/.local/share/monitor-servidor/"
if [ -f state.json ]; then
  install -m 600 state.json "$HOME/.local/share/monitor-servidor/"
fi
install -d "$HOME/.config/systemd/user"
install -m 644 monitor-servidor.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now monitor-servidor.service
systemctl --user status monitor-servidor.service
```

Con los permisos de administración necesarios, habilita la permanencia del servicio de usuario incluso sin sesión abierta.

```bash
sudo loginctl enable-linger "$USER"
```

En una instalación existente, conserva su directorio de ejecución y adapta la ruta de la unidad si usas una ubicación diferente.

### Uso habitual

| Comando de Telegram | Función |
| --- | --- |
| `/estado` | Resultado de la revisión más reciente |
| `/ayuda` | Información sobre los comandos disponibles |

Para editar el inventario instalado y aplicar los cambios:

```bash
cd "$HOME/.local/share/monitor-servidor"
nano config.json
python3 monitor.py --check
systemctl --user restart monitor-servidor.service
```

## Decisiones técnicas y limitaciones

- El inventario de puertos esperados y unidades permanentes es configurable, lo que permite detectar una aplicación que deja de escuchar y evitar alertas sobre puertos TCP efímeros.
- En la configuración inicial, el intervalo de revisión es de 60 segundos. Los fallos HTTP, TCP y de servicios requieren dos comprobaciones consecutivas. Los fallos de timers se notifican en la siguiente revisión.
- Los timers se comprueban tanto por su programación como por el resultado real del servicio. Una tarea `oneshot` puede estar inactiva entre ejecuciones. Tras un fallo, el aviso de recuperación requiere que el servicio termine correctamente.
- Si una tarea termina con código 2 y sus registros contienen un resumen `CORRIDA | FIN | ... errores=N advertencias=M`, el monitor incorpora los recuentos para distinguir una ejecución parcial de un fallo con errores.
- El bot utiliza conexiones HTTPS salientes y consulta los mensajes mediante la API de Telegram. Funciona con un servidor accesible únicamente desde una red interna, siempre que tenga salida a Internet.
- El archivo `config.json` contiene el inventario de cada instalación. `token`, `chat_id`, `pairing` y `state.json` contienen datos de operación privados. Estos archivos se excluyen mediante `.gitignore`, junto con cualquier nota privada `OPERACION_LOCAL.md`. El repositorio incluye una configuración ilustrativa en `config.example.json`.
- Los cambios en la infraestructura requieren actualizar el inventario por instalación. Los servicios de salud de Podman se descubren automáticamente en los ámbitos activados.
- Una interrupción total del servidor o de su conectividad con Telegram impide enviar alertas inmediatamente. La detección de ese escenario requiere un supervisor externo con un control de disponibilidad periódico.

## Estructura del proyecto

```text
monitor-servidor/
├── docs/
│   └── demo.png
├── config.example.json
├── monitor.py
├── monitor-servidor.service
├── .gitignore
├── LICENSE
└── README.md
```

## Contribución y licencia

Para reportar un fallo, abre una incidencia en el repositorio del proyecto e incluye la versión de Python y systemd, la comprobación afectada y los registros relevantes. Omite tokens, identificadores de chats y la configuración privada.

Puedes proponer mejoras mediante un pull request y aportar una descripción del cambio y las comprobaciones realizadas.

Distribuido bajo la [licencia MIT](LICENSE).
