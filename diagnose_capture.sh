#!/bin/bash
# Steam Deck capture diagnostics — run on the Deck, then upload the output file.
# Usage: bash diagnose_capture.sh 2>&1 | tee deck_capture_diag.txt

echo "=== Steam Deck Capture Diagnostics ==="
echo "Date: $(date)"
echo ""

echo "--- 1. Framebuffer devices ---"
ls -la /dev/fb* 2>&1 || echo "No /dev/fb* found"
echo ""

echo "--- 2. DRM devices ---"
ls -la /dev/dri/ 2>&1
echo ""

echo "--- 3. User groups for 'deck' ---"
groups deck 2>&1
echo ""

echo "--- 4. /dev/fb0 readability test ---"
sudo cat /dev/fb0 > /tmp/test_fb.bin 2>&1 && echo "SUCCESS: read $(stat -c%s /tmp/test_fb.bin) bytes" || echo "FAILED: cannot read /dev/fb0"
rm -f /tmp/test_fb.bin
echo ""

echo "--- 5. Framebuffer virtual size ---"
cat /sys/class/graphics/fb0/virtual_size 2>&1 || echo "No fb0 in /sys/class/graphics"
echo ""

echo "--- 6. Vulkan devices ---"
vulkaninfo --summary 2>&1 | head -30 || echo "vulkaninfo not found"
echo ""

echo "--- 7. Wayland / compositor info ---"
echo "WAYLAND_DISPLAY: ${WAYLAND_DISPLAY:-<unset>}"
echo "DISPLAY: ${DISPLAY:-<unset>}"
echo "XDG_SESSION_TYPE: ${XDG_SESSION_TYPE:-<unset>}"
echo ""
ps aux | grep -E "(sway|wayland|wlr|weston|labwc)" | grep -v grep
echo ""

echo "--- 8. XWayland / X11 displays ---"
ls -la /tmp/.X11-unix/ 2>&1
echo ""

echo "--- 9. Available capture tools ---"
for tool in ffmpeg grim slurp scrot xwd import maim; do
    if command -v "$tool" &>/dev/null; then
        echo "  $tool: $(command -v $tool)"
    else
        echo "  $tool: NOT FOUND"
    fi
done
echo ""

echo "--- 10. PulseAudio / PipeWire sources ---"
pactl list sources short 2>&1 | head -20
echo ""

echo "--- 11. Kernel DRM/KMS status ---"
dmesg | grep -iE "(drm|kms|amdgpu|fb)" | tail -20
echo ""

echo "--- 12. GPU render nodes ---"
ls -la /dev/dri/render* 2>&1
cat /sys/class/drm/card0/device/vendor 2>&1
cat /sys/class/drm/card0/device/device 2>&1
echo ""

echo "=== Done ==="
