#!/usr/bin/env bash
# Installs the Espelhar Celular launcher in the applications menu and desktop.
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"
ICONS_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN_DIR" "$APPS_DIR" "$ICONS_DIR"

chmod +x "$DIR/espelhar_celular.py"
ln -sf "$DIR/espelhar_celular.py" "$BIN_DIR/espelhar-celular"
cp "$DIR/espelhar-celular.svg" "$ICONS_DIR/espelhar-celular.svg"
sed "s|@EXEC@|\"$DIR/espelhar_celular.py\"|g" \
    "$DIR/espelhar-celular.desktop.in" \
    > "$APPS_DIR/espelhar-celular.desktop"
chmod +x "$APPS_DIR/espelhar-celular.desktop"

if command -v xdg-user-dir >/dev/null 2>&1; then
    DESKTOP_DIR="$(xdg-user-dir DESKTOP)"
else
    DESKTOP_DIR="$HOME/Desktop"
fi
if [ -d "$DESKTOP_DIR" ]; then
    cp "$APPS_DIR/espelhar-celular.desktop" "$DESKTOP_DIR/espelhar-celular.desktop"
    chmod +x "$DESKTOP_DIR/espelhar-celular.desktop"
    gio set "$DESKTOP_DIR/espelhar-celular.desktop" metadata::trusted true \
        >/dev/null 2>&1 || true
fi

update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true

echo "Instalado com sucesso."
echo "Abra 'Espelhar Celular' no menu de aplicativos ou execute:"
echo "  $DIR/espelhar_celular.py"
