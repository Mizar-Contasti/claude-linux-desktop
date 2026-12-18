---
name: instalar
description: Instala o repara Claude Linux Desktop en este equipo (GNOME en Wayland) para que Claude pueda usar el escritorio. Úsala cuando el usuario diga «instala Claude Linux Desktop», cuando las herramientas de desktop-control digan que el servicio no está en marcha, o para revisar la instalación.
---

# Instalar Claude Linux Desktop

Habla con el usuario en su idioma y con pasos muy simples. Tú haces todo lo que se pueda; el usuario solo
escribe su contraseña (una vez) y vuelve a entrar en su sesión.

## Reglas

- Nunca escribas ni pidas en el chat la contraseña del usuario. Si algo necesita `sudo`, ábrelo en una
  pestaña de terminal (o dile el comando) para que la escriba él.
- No instales nada de sistema distinto de lo que dice esta guía sin preguntar.
- No hay ninguna clave que generar a mano: el servicio crea la suya al arrancar, solo para este equipo.

## Pasos

1. **Comprueba el equipo.** Ejecuta `echo $XDG_SESSION_TYPE; gnome-shell --version; python3 --version; node --version`.
   Hace falta GNOME 48–50 en Wayland, Python 3.10+ con PyGObject (`python3 -c "import gi"`) y Node 20+.
   Si falta algo, explícale qué y cómo instalarlo (en Ubuntu: `sudo apt install python3-gi gir1.2-atspi-2.0 nodejs`)
   y ábreselo en una terminal para que ponga su contraseña.
2. **Instala.** Ejecuta `bash "${CLAUDE_PLUGIN_ROOT}/scripts/instalar.sh"`. Copia el programa a
   `~/.local/share/claude-linux-desktop`, arranca el servicio de usuario y activa la extensión de GNOME.
   No pide contraseña.
3. **Permiso de ratón y teclado (una vez, con contraseña).** Si el instalador dice que falta el permiso de
   `/dev/uinput`, abre en una pestaña de terminal `bash ~/.local/share/claude-linux-desktop/scripts/permiso-uinput.sh`
   y dile al usuario que escriba ahí su contraseña. Espera a que te diga que terminó.
4. **Volver a entrar.** Dile que cierre sesión y vuelva a entrar: así GNOME carga el interruptor de la barra
   superior (icono de ratón arriba a la derecha).
5. **Comprueba.** Llama a la herramienta `status` de desktop-control: `uinput_access` debe ser `true` y
   `extension` también (tras volver a entrar).
6. **Explícale el uso, en tres frases:** el interruptor de arriba a la derecha lo enciende o apaga (también la
   tecla Pausa); en su menú elige si Claude trabaja en su escritorio o en uno propio aparte; mientras Claude
   actúa se ve un borde naranja y una barra abajo.

## Desinstalar

`bash ~/.local/share/claude-linux-desktop/scripts/desinstalar.sh` (y quitar la regla de uinput, si quiere:
`sudo rm /etc/udev/rules.d/60-claude-desktop-control-uinput.rules /etc/modules-load.d/claude-desktop-control-uinput.conf`).
