#!/bin/bash
# Steam Deck capture diagnostics — Part 2
# Usage: bash diagnose_capture2.sh 2>&1 | tee deck_capture_diag2.txt

echo "=== Steam Deck Capture Diagnostics (Part 2) ==="
echo "Date: $(date)"
echo ""

echo "--- 1. KDE/Plasma screenshot tools ---"
for tool in spectacle grim kwin kquit qml kwin_x11 kwin_wayland; do
    if command -v "$tool" &>/dev/null; then
        echo "  $tool: $(command -v $tool)"
    else
        echo "  $tool: NOT FOUND"
    fi
done
echo ""

echo "--- 2. KWin D-Bus screenshot API ---"
qdbus org.kde.KWin /KWin 2>&1 | head -20 || echo "qdbus failed"
echo ""

echo "--- 3. Steam streaming client ---"
ls -la /home/deck/.local/share/Steam/ubuntu12_32/streaming_client 2>&1
file /home/deck/.local/share/Steam/ubuntu12_32/streaming_client 2>&1
strings /home/deck/.local/share/Steam/ubuntu12_32/streaming_client 2>/dev/null | grep -iE "(port|socket|listen|bind|http)" | head -20
echo ""

echo "--- 4. Steam remote binary ---"
ls -la /home/deck/.local/share/Steam/ubuntu12_32/steam-runtime/amd64/usr/bin/steam-runtime-steam-remote 2>&1
file /home/deck/.local/share/Steam/ubuntu12_32/steam-runtime/amd64/usr/bin/steam-runtime-steam-remote 2>&1
echo ""

echo "--- 5. Steam listening ports ---"
ss -tlnp 2>/dev/null | grep -E "(steam|8080|8090|5700|5701|5702)" || netstat -tlnp 2>/dev/null | grep -E "(steam|8080|8090|5700|5701|5702)"
echo ""

echo "--- 6. Steam configuration (streaming) ---"
cat ~/.local/share/Steam/config/localconfig.vdf 2>/dev/null | grep -iE "(stream|remote|play|server|port)" | head -30
echo ""

echo "--- 7. Steam logs (recent) ---"
ls -lt ~/.local/share/Steam/logs/*.txt 2>/dev/null | head -5
tail -50 ~/.local/share/Steam/logs/console-linux.txt 2>/dev/null | grep -iE "(stream|remote|play|capture|encode)"
echo ""

echo "--- 8. Available Python packages for Wayland ---"
python3 -c "import pywayland; print('pywayland: OK')" 2>&1
python3 -c "import wlroots; print('wlroots: OK')" 2>&1
python3 -c "import cairo; print('cairo: OK')" 2>&1
python3 -c "import gi; gi.require_version('Gdk', '3.0'); from gi.repository import Gdk; print('Gdk: OK')" 2>&1
echo ""

echo "--- 9. GStreamer plugins (Wayland capture) ---"
gst-inspect-1.0 2>/dev/null | grep -iE "(wayland|wl|kms|drm|v4l2)" | head -20
echo ""

echo "--- 10. Vulkan render nodes ---"
ls -la /dev/dri/render* 2>&1
vulkaninfo --summary 2>/dev/null | grep -E "(deviceName|apiVersion)" | head -10
echo ""

echo "=== Done ==="
