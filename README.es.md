# Claude Linux Desktop

[English](README.md) · **Español**

Deja que **Claude Code** use tu escritorio Linux (GNOME en Wayland): ver la pantalla, mover el ratón, hacer clic, escribir, abrir apps y leer las ventanas. Tú lo enciendes y lo apagas con un interruptor en la barra superior.

> **Proyecto no oficial.** No está hecho ni respaldado por Anthropic. «Claude» es una marca de Anthropic.

Todo funciona solo en tu equipo. No abre ningún puerto de red. Cada instalación crea su propia clave secreta local; no hay que generar nada a mano.

## Instalar (con Claude)

En Claude Code:

```
/plugin marketplace add Mizar-Contasti/claude-linux-desktop
/plugin install linux-desktop@linux-desktop
```

Y luego dile a Claude: **«instala Claude Linux Desktop»**. Claude hace el resto; tú solo:

1. escribes tu contraseña una vez (en una terminal, nunca en el chat), para el permiso de ratón y teclado;
2. cierras sesión y vuelves a entrar.

Requisitos: GNOME 48–50 en Wayland, Python 3.10+ con PyGObject, GTK 4 y libadwaita 1.6+, Node 20+. Probado en Ubuntu 26.04 (GNOME 50).

## Uso

- **Interruptor** arriba a la derecha (icono de ratón): encendido o apagado. La tecla **Pausa** (o **Ctrl+Alt+P**) también lo apaga.
- En su menú eliges **dónde trabaja Claude**: en tu escritorio, o en **su propio escritorio** aparte, con su propio ratón y teclado, para que tú sigas con lo tuyo («Ver lo que hace en su escritorio» abre la vista en directo). **Cada sesión de Claude Code tiene su propio escritorio**, así que varias pueden trabajar a la vez sin estorbarse; la app muestra las sesiones conectadas (con el título que ves en Claude), qué hace cada una, y te deja pausar solo una. En la vista grande **puedes hacer clic y escribir tú en el escritorio de Claude** (para iniciar sesión, escribir una contraseña o aprobar algo que él no puede); mientras lo haces, los clics de Claude esperan.
- Mientras Claude actúa ves un borde naranja, una barra abajo y oyes un aviso corto.

## Cómo está hecho

| Pieza | Qué hace |
|---|---|
| `daemon/cdcd.py` (servicio de usuario `claude-desktop-control`) | Hace todo el trabajo. Escucha solo en un socket Unix (`$XDG_RUNTIME_DIR/claude-desktop-control/cdcd.sock`, carpeta con permisos 0700). Comprueba que quien se conecta es tu usuario y pide el token de `~/.config/claude-desktop-control/config.json` (0600). |
| `daemon/uinput.py` | Crea un teclado y un ratón virtuales en `/dev/uinput`. El ratón es absoluto, así que cada coordenada cae en su píxel exacto en los dos monitores. |
| `daemon/keys.py` | Traduce el texto a teclas según tu distribución de teclado (libxkbcommon). Los caracteres que no están en la distribución, como ñ o á con teclado `us`, se escriben con Ctrl+Shift+U (IBus/GTK). |
| `daemon/screen.py` | Hace las capturas. Con la extensión activa, son **silenciosas**: sin destello ni sonido, y sin el borde naranja. Sin la extensión usa el portal Screenshot de GNOME, que hace un destello. Las guarda en `~/.local/state/claude-desktop-control/capturas/`: como mucho las 10 últimas y ninguna de más de una hora. |
| `daemon/a11y.py` | Lee el árbol de accesibilidad y ejecuta acciones de sus elementos. Nunca lee ni escribe campos de contraseña. |
| `daemon/panel.py` | La ventanita **«Control de Claude»**, con el interruptor de pausa. Aparece cuando la extensión no está activa. |
| `extension/claude-desktop-control@local` | La extensión de GNOME Shell. Pone un icono en la barra superior con el interruptor, que se vuelve rojo mientras Claude actúa. Mientras Claude actúa, dibuja además un **borde naranja con resplandor** alrededor de cada monitor y la etiqueta **«Claude está usando tu computadora»**; los clics pasan a través de ellos. Hace las capturas silenciosas, que solo acepta del daemon. También da al daemon la lista de ventanas con su posición, le permite enfocar ventanas y le avisa de los diálogos de contraseña o de permisos. |
| `server/index.js` | El servidor MCP (stdio) que usa Claude Code. Solo traduce las peticiones y se las pasa al daemon. |

### Por qué uinput y no el portal RemoteDesktop

Las dos opciones se evaluaron. El portal no necesita sudo, pero pide aprobación en un diálogo y ata el ratón a una captura de vídeo por monitor. Elegiste uinput con sudo una sola vez. Con uinput el ratón es exacto en todo el escritorio y no depende de ningún diálogo.

La contrapartida es que cualquier programa de tu usuario puede simular teclado y ratón. Para compensarlo están el interruptor visible y el registro de acciones.

## El escritorio propio de Claude

Cosas a saber del escritorio de Claude:

- Las apps que abre ahí son copias aparte, pero usan **tus mismos archivos y ajustes**: si Claude guarda algo, se guarda en tu carpeta. Un Firefox que ya tengas abierto puede negarse a abrir el mismo perfil.
- Va aislado de tu sesión: tiene su propio bus de sesión y su propio bus de accesibilidad, y dentro no arrancan el llavero, los portales, el indexador ni dconf, para no pisar los tuyos.
- El interruptor principal (y la tecla Pausa) también lo pausa. El modo sudo no está disponible ahí.
- El texto con acentos o eñes se pega desde el portapapeles del escritorio de Claude, que es distinto del tuyo.

## Instalación manual (sin plugin)

```bash
git clone https://github.com/Mizar-Contasti/claude-linux-desktop.git
cd claude-linux-desktop
bash scripts/instalar.sh                 # no pide contraseña
bash ~/.local/share/claude-linux-desktop/scripts/permiso-uinput.sh   # una vez, pide contraseña
claude mcp add --scope user desktop-control -- node "$PWD/server/index.js"
```

Después, cierra sesión y vuelve a entrar. Para quitarlo todo: `bash ~/.local/share/claude-linux-desktop/scripts/desinstalar.sh`.

## Seguridad

- **Interruptor de pausa.** Está en el icono de la barra superior, en la **barra de control** de abajo al centro (con la extensión) o en la ventanita «Control de Claude». También se pausa y reanuda con la tecla **Pausa** o con **Ctrl+Alt+P** (atajos de la extensión). Al pausar, el daemon suelta cualquier tecla o botón pulsado y corta a la mitad lo que esté escribiendo.
- **En pausa, Claude espera.** Las órdenes no fallan: se quedan esperando a que reanudes. Al reanudar, una acción de ratón, teclado o sudo pendiente **no se ejecuta**: Claude recibe «se reanudó, toma una captura nueva», porque la pantalla pudo cambiar. Las capturas y lecturas sí siguen normalmente.
- **Solo tú puedes reanudar.** Claude puede pausar, pero reanudar solo se acepta desde gnome-shell o desde la ventanita.
- **Indicador de actividad.** Mientras Claude actúa aparecen el borde naranja y la etiqueta «Claude está usando tu computadora», y el icono se pone rojo. Desaparecen 2,5 segundos después de la última acción, o en cuanto pausas. Sin la extensión, la ventanita muestra «● Claude está actuando» con la orden en curso.
- **Elegir pantallas.** En el menú del interruptor («Pantallas de Claude») o en la ventanita eliges si Claude usa las dos pantallas o solo una, y cuál. Con una sola: las capturas son solo de esa, rechaza clics fuera de ella, solo ve las ventanas que están en ella y no teclea si la ventana con el foco está en la otra. El borde naranja y la barra salen solo en su pantalla. Solo tú puedes cambiarlo. Ojo: el puntero y el teclado siguen siendo uno solo para los dos. Lo que no se limita todavía es la lectura del árbol de accesibilidad (`a11y_tree`, `a11y_find`).
- **Sonido.** Suena un aviso corto cuando Claude empieza a usar la computadora y otro cuando termina (con la extensión).
- **Barra de control.** Mientras Claude trabaja aparece abajo al centro con el estado y el botón Pausar/Reanudar (y «Cerrar sudo» si el modo sudo está activo). Claude no puede pulsarla ni usar las teclas de pausa: el daemon lo rechaza.
- **Ventana de Claude pequeña.** Al empezar a actuar, la ventana de la app de Claude se encoge a 420×300 en la esquina inferior derecha, para no taparte nada. Recupera su tamaño y posición 15 segundos después de la última acción o en cuanto pausas.
- **Modo sudo.** Con `sudo_start`, GNOME muestra su diálogo de contraseña de administrador (pkexec) y **la escribes tú**. Desde entonces Claude puede ejecutar órdenes como root con `sudo_run` hasta que se cierre la app de Claude, se pare el servicio o pulses «Cerrar sudo». Cada orden queda en `/var/log/claude-desktop-control-root.log` y en el registro normal. Es un permiso muy amplio: ciérralo cuando no haga falta.
- **Registro.** Cada orden queda en `~/.local/state/claude-desktop-control/acciones.log`, con la hora, el cliente, los argumentos y si salió bien. Se abre desde el menú del interruptor.
- **Contraseñas.** Los campos con rol *password text* nunca se leen ni se escriben. El daemon tampoco teclea:
  - si el foco está en un campo de contraseña;
  - si la terminal muestra un aviso que pide contraseña (`[sudo] password`, «Contraseña:»…);
  - si hay un diálogo de polkit, del llavero, de un portal de permisos o un diálogo modal de GNOME Shell.
  En esos casos tampoco hace clic. Esos diálogos los aprueba siempre el usuario.
- **Límite importante.** El interruptor controla las herramientas del MCP. Un Claude con acceso libre a la terminal podría saltárselo, por ejemplo editando la configuración o reiniciando el servicio. Para trabajos delicados, no le des permisos de Bash sin confirmación.

## Herramientas del MCP

| Herramienta | Uso |
|---|---|
| `status` | Muestra el estado: pausa, monitores, extensión y permiso de uinput. |
| `screenshot` | Hace una captura de un monitor, de todos (`"all"`) o de una región. Por defecto usa el monitor donde está el puntero. |
| `mouse_move`, `click`, `drag`, `scroll` | Usan coordenadas en píxeles de la **última captura**. Con `space: "screen"` se usan píxeles reales de pantalla. |
| `type_text`, `press_key` | Escriben texto o pulsan atajos: `ctrl+s`, `alt+f4`, `super`… |
| `windows_list`, `window_focus` | Listan las ventanas y enfocan una. Sin la extensión, las ventanas no traen posición y el enfoque usa Actividades: Super, nombre de la app y Enter. |
| `apps_search`, `app_launch` | Buscan aplicaciones (.desktop) y las abren, con archivos opcionales. |
| `a11y_tree`, `a11y_find`, `a11y_action`, `a11y_focus`, `a11y_click`, `a11y_get_text`, `a11y_set_text` | Trabajan con el árbol de accesibilidad: cada elemento tiene una `ref_N`. `a11y_click` necesita la extensión. |
| `screenshot_series` | «Tira de cómic»: varias capturas seguidas. `mode: "grid"` las junta en una imagen numerada; `mode: "cambios"` da el primer cuadro y solo los recortes de lo que cambió. |
| `sudo_start`, `sudo_run`, `sudo_stop` | Modo sudo (ver Seguridad). |
| `wait`, `action_log` | Esperan unos segundos o muestran las últimas acciones del registro. |

## Pruebas

```bash
npm run test:e2e
```

La prueba **mueve el ratón y teclea de verdad**: no toques nada durante unos 30 segundos. Abre el Editor de texto con un archivo de prueba, escribe un texto con ñ y acentos, comprueba por accesibilidad que llegó entero, lo guarda, abre el menú principal, hace una captura, cierra la pestaña y revisa el registro.

Resultado del 17 de diciembre de 2026: **11/11 OK**.

También se probó con una sesión real de Claude Code usando solo el MCP. Abrió el Editor, escribió y localizó el botón del menú en una captura. Luego lo pulsó con un clic físico, leyó las opciones del menú, guardó y cerró la pestaña.

### Probar la extensión sin cerrar sesión

Usa el escritorio propio de Claude (`systemctl --user start claude-desktop-control-escritorio.service`): es un GNOME aparte que ya carga la extensión, aislado de tu sesión.

**No arranques un `gnome-shell --headless` con un `dbus-run-session` normal**: arranca su propio bus de accesibilidad en `/run/user/UID/at-spi/bus`, pisa el de tu sesión y al cerrarse lo borra (las apps nuevas se quedan sin accesibilidad hasta volver a entrar). `scripts/escritorio-claude-run.sh` lo evita con su propia configuración de D-Bus.

## Problemas conocidos

- **Las apps abiertas no reciben el foco.** GNOME no da el foco a las apps que abre un servicio en segundo plano; en su lugar muestra el aviso «… está listo». Después de `app_launch`, usa `window_focus` o haz clic en la ventana.
- **Sin la extensión hay menos información.** `windows_list` no trae posiciones y `a11y_click` no funciona. Usa una captura y `click`, o `a11y_action`.
- **Algunas apps no exponen su árbol de accesibilidad.** Las de Electron o Chromium sin accesibilidad activada muestran poco. En ellas tampoco se puede detectar un campo de contraseña, así que no escribas datos sensibles en esas apps.
- **El Editor de texto restaura su sesión.** Al abrirlo pueden reaparecer pestañas antiguas, como `~/.config/claude-firefox/config.json`.
- **La ventanita queda siempre encima.** Puede tapar parte de una ventana; muévela con el ratón.
