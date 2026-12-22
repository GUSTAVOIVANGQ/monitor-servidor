# HealthCheck · Monitor de puertos y timers por Telegram

Bot de Telegram para equipos que administran servidores Linux. Supervisa los puertos de sus aplicaciones y las tareas programadas de systemd, con consultas desde cualquier red y un aviso diario a las **09:00** cuando hay incidencias.

**Demo:** [@HealthCheck_GG_bot](https://t.me/HealthCheck_GG_bot) · El acceso a las consultas de esta instancia está restringido al equipo autorizado.

![Panel de estado de HealthCheck en Telegram con 30 puertos y 4 timers operativos](docs/estado.png)

## Capturas de Telegram

| Ayuda y navegación | Historial y menú de comandos |
| --- | --- |
| <img src="docs/ayuda.png" alt="Ayuda de HealthCheck con comandos y botones" width="340"> | <img src="docs/historial.png" alt="Historial de avisos de HealthCheck y menú de comandos" width="340"> |

Capturas reales del bot con identificadores operativos ocultos. El historial conserva también eventos de configuraciones anteriores.

**Ejemplo de aviso diario** con datos ilustrativos.

> ⚠️ HealthCheck · 22/12/2026
>
> 2 puertos o timers con incidencias
>
> 🔴 Puerto 8080 (HTTP) · sin respuesta válida
>
> 🔴 Timer backup.timer (system) · ejecución fallida

## Características principales

- Supervisa puertos HTTP y TCP y sus endpoints de salud.
- Detecta timers de systemd inactivos, ejecuciones omitidas, fallidas, que no arrancaron y que superan la duración prevista.
- Descubre los timers de salud de Podman, cuyos nombres cambian al recrear los contenedores.
- Envía un único resumen diario a las 09:00 (hora local del servidor) cuando hay fallos. Las incidencias persistentes aparecen nuevamente al día siguiente. Cuando todo está correcto, permanece en silencio.
- Ofrece un panel breve mediante `/estado`. Tiene tres opciones principales: actualizar, consultar alertas y abrir detalles de puertos, timers e historial.
- Permite enviar avisos automáticos a un grupo privado de Telegram autorizado por el propietario, con mensajes breves y consulta del estado general.
- Admite opcionalmente un supervisor externo para detectar la ausencia de señal de todo el servidor.
- Muestra tiempos de respuesta y estados HTTP, el último y próximo disparo de los timers cuando están disponibles y la hora de la última revisión.
- Los botones editan el mensaje del panel y permiten navegar por páginas. Los detalles completos permanecen en el chat privado vinculado. Los grupos autorizados pueden consultar el resumen y las alertas activas.
- Conserva el estado de las incidencias durante los reinicios y arranca automáticamente mediante systemd.

## Arquitectura de software · Diagrama de contenedores C4 (nivel 2)

![Diagrama de contenedores C4 de HealthCheck, con el monitor Python, su almacenamiento local y los sistemas externos](docs/arquitectura-healthcheck.svg)

El diagrama sigue el [modelo C4 de contenedores](https://c4model.com/diagrams/container). El límite de HealthCheck comprende dos contenedores lógicos.

- **Monitor HealthCheck (Python 3).** Ejecuta las comprobaciones de puertos y timers, atiende las consultas mediante Telegram y envía el aviso diario de las 09:00 cuando hay incidencias. `monitor.py` y `panel.py` forman parte del mismo proceso.
- **Configuración y estado local (archivos JSON y texto).** Conserva el inventario, las credenciales, los destinos autorizados y el historial de incidencias.

El monitor se ejecuta como servicio de usuario de systemd en un servidor Linux de red privada. Inicia las conexiones HTTPS hacia Telegram, lo que permite al equipo consultar el panel desde cualquier red. Los archivos de configuración, credenciales y estado permanecen en el servidor.

El diagrama representa la arquitectura principal. La integración opcional con un supervisor externo se explica en la sección de instalación.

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

Sustituye los puertos y timers de ejemplo por los de tu servidor. Para cada timer de calendario se indican sus horas locales y un margen de tolerancia. Para los timers de intervalo se configura el máximo tiempo entre ejecuciones. Si los contenedores utilizan healthchecks de Podman, añade `system`, `user` o ambos a `podman_healthcheck_scopes` según los ámbitos que deban supervisarse.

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
install -m 600 monitor.py panel.py config.json token chat_id "$HOME/.local/share/monitor-servidor/"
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
| `/estado` | Resumen de disponibilidad |
| `/alertas` | Incidencias activas |
| `/puertos` y `/timers` | Detalle de las comprobaciones, desde el chat privado |
| `/historial` | Historial de los avisos, desde el chat privado |
| `/grupo` | Instrucciones para activar alertas en un grupo, desde el chat privado |
| `/ayuda` | Información sobre los comandos |

El botón **Actualizar** solicita una comprobación nueva. El botón **Detalles** en el chat privado permite revisar los puertos, timers y hasta 100 registros de avisos diarios. Las consultas manuales están disponibles en cualquier momento sin modificar el envío de las 09:00.

### Recibir alertas en un grupo de Telegram

1. Abre el bot en tu chat privado y escribe `/grupo`.
2. Toca **Agregar al grupo** y elige el destino. El bot puede conservar su modo de privacidad y requiere permiso para enviar mensajes.
3. Si Telegram no muestra la confirmación de activación, desde tu misma cuenta escribe `/activar@NombreDeTuBot` en ese grupo o tema.

El bot confirmará la activación. El grupo recibirá un resumen a las 09:00 si existen incidencias. Los miembros del grupo podrán escribir `/estado@NombreDeTuBot` o `/alertas@NombreDeTuBot`. El chat privado recibe los avisos diarios cuando no hay un grupo vinculado y permite realizar consultas detalladas en cualquier momento.

El propietario puede desconectar el grupo con `/desactivar@NombreDeTuBot` desde el propio grupo o `/desactivargrupo` desde el chat privado. Se admite un destino de grupo por instalación.

### Acceso y privacidad

El propietario vincula su chat privado mediante un código de un solo uso y autoriza el grupo de trabajo. Los integrantes del grupo pueden consultar el estado y las incidencias. El código verifica la identidad y el chat antes de atender comandos o botones. Las consultas son de lectura y el bot utiliza conexiones salientes hacia Telegram, por lo que puede funcionar con un servidor en una red interna.

### Opcional · Aviso de apagado completo o pérdida de Internet

Para detectar la falta de señal del servidor desde fuera de la red interna, configura un supervisor externo, por ejemplo [Healthchecks.io](https://healthchecks.io/).

1. Crea una comprobación de tipo **Simple** con periodo de 1 minuto y gracia de 2 minutos (o un margen mayor, según la red).
2. Configura su [integración con Telegram](https://healthchecks.io/integrations/telegram/) en el chat privado o grupo donde quieras recibir los avisos de caída y regreso.
3. Guarda la URL de ping en el directorio de ejecución del monitor con permisos restringidos.

```bash
cd "$HOME/.local/share/monitor-servidor"
umask 077
read -rs -p 'URL privada del supervisor externo: ' ping_url
printf '\n'
printf '%s\n' "$ping_url" > heartbeat_url
unset ping_url
chmod 600 heartbeat_url
systemctl --user restart monitor-servidor.service
```

El monitor envía un POST vacío por HTTPS después de cada revisión programada. El supervisor detecta la ausencia de señales y notifica desde su propia infraestructura. La URL de ping es una credencial y se mantiene fuera de Git. El monitor también puede detectar mediante esta señal que su propio proceso dejó de funcionar. Una ausencia de señal no distingue por sí sola entre apagado del equipo, pérdida de Internet y detención del monitor.

Para editar el inventario instalado y aplicar los cambios:

```bash
cd "$HOME/.local/share/monitor-servidor"
nano config.json
python3 monitor.py --check
systemctl --user restart monitor-servidor.service
```

## Decisiones técnicas y limitaciones

- El inventario de puertos y timers esperados es configurable, lo que permite detectar una aplicación que deja de escuchar y evitar alertas sobre puertos TCP efímeros.
- En la configuración inicial, el intervalo de revisión es de 60 segundos. El primer informe diario se programa a las 09:00, con una ventana de diez minutos para completar la revisión o reintentar una entrega fallida. El estado persistente evita un segundo informe ese día, incluso tras reiniciar el proceso. Si la revisión diaria es correcta, el bot guarda silencio.
- Los timers se comprueban tanto por su programación como por el resultado real del servicio. Una tarea `oneshot` puede estar inactiva entre ejecuciones. Las recuperaciones y cambios intermedios se reflejan en las consultas manuales.
- Si una tarea termina con código 2 y sus registros contienen un resumen `CORRIDA | FIN | ... errores=N advertencias=M`, el monitor incorpora los recuentos para distinguir una ejecución parcial de un fallo con errores.
- Para tareas que se consideran finalizadas con advertencias, `allow_warnings: true` acepta el código 2 si el resumen de esa ejecución indica cero errores. `completion_report` permite indicar un informe JSON de un proceso diario con marcas de inicio y fin verificables. El estado verde confirma que el timer ejecutó su tarea y que existe un cierre vigente, mientras que los detalles muestran las observaciones del procesamiento. Un disparo omitido, una terminación abrupta o un informe viejo generan una incidencia.
- El bot utiliza conexiones HTTPS salientes y consulta los mensajes mediante la API de Telegram. Funciona con un servidor accesible únicamente desde una red interna, siempre que tenga salida a Internet.
- El panel usa botones nativos de Telegram y muestra la instantánea obtenida directamente por el monitor, con hora del servidor. Recibirá alertas automáticas sin mantener el panel abierto. No utiliza un servidor web público ni requiere VPN para la consulta.
- El archivo `config.json` contiene el inventario de cada instalación. `token`, `chat_id`, `pairing`, `state.json` y `heartbeat_url` contienen datos de operación privados. Estos archivos se excluyen mediante `.gitignore`, junto con cualquier nota privada `OPERACION_LOCAL.md`. El repositorio incluye una configuración ilustrativa en `config.example.json`.
- Los cambios en la infraestructura requieren actualizar el inventario por instalación. Los servicios de salud de Podman se descubren automáticamente en los ámbitos activados.
- El aviso de una interrupción total depende del supervisor externo configurado. Si el servidor pierde Internet, será ese supervisor quien envíe la alerta de falta de señal.

## Estructura del proyecto

```text
monitor-servidor/
├── docs/
│   ├── estado.png
│   ├── ayuda.png
│   ├── historial.png
│   └── arquitectura-healthcheck.svg
├── config.example.json
├── monitor.py
├── panel.py
├── monitor-servidor.service
├── tests/
│   └── test_panel.py
├── .gitignore
├── LICENSE
└── README.md
```

## Contribución y licencia

Para reportar un fallo, abre una incidencia en el repositorio del proyecto e incluye la versión de Python y systemd, la comprobación afectada y los registros relevantes. Omite tokens, identificadores de chats y la configuración privada.

Puedes proponer mejoras mediante un pull request y aportar una descripción del cambio y las comprobaciones realizadas.

Ejecuta las pruebas del panel y de las notificaciones antes de contribuir:

```bash
python3 -m unittest discover -s tests -v
```

Distribuido bajo la [licencia MIT](LICENSE).
