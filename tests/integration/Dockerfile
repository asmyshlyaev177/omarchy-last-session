# Hyprland for the live restore tests. Its backend needs a DRM device for its
# allocator, so a GPU-less container cannot run it bare: it runs nested in a
# headless labwc that renders on the host's render node. No seat, no systemd.
# A host without a render node, such as a CI runner, boots the kernel below in
# a VM instead (qemu, virtme-ng), where vkms makes a display-only card and Mesa
# renders with llvmpipe.
#
# labwc rather than the smaller cage: Hyprland binds xdg_wm_base at version 6,
# and cage, sway and weston all still advertise 5, which fails the connection.
#
# The repository is bind-mounted at /work by run.sh. Chromium is the real
# browser, for the test whose subject is how it reopens its own windows.
# Flatpak, with the bubblewrap it pulls in, runs the app make-test-flatpak.sh builds offline.
FROM docker.io/library/archlinux:latest

# labwc 0.20.3 ships cap_sys_nice=ep, which rootless podman cannot grant, so its exec
# fails with EPERM. The tests' parent compositor has no use for realtime priority.
RUN pacman -Syu --noconfirm --needed hyprland labwc foot kitty ttf-dejavu mesa python chromium flatpak \
        qemu-base virtme-ng linux \
    && pacman -Scc --noconfirm \
    && setcap -r /usr/bin/labwc

# Hyprland refuses to run as root, and the tests are owned by uid 1000 on the host.
RUN useradd -m -u 1000 tester
USER tester
ENV HOME=/home/tester
WORKDIR /work
