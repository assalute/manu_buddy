%global pkg_name manu-buddy
%global py_name manu_buddy

Name:           %{pkg_name}
Version:        %{?pkg_version}%{!?pkg_version:1.0.1}
Release:        1%{?dist}
Summary:        Lightweight living desktop pet featuring Manu the cat

License:        MIT
URL:            https://github.com/assalute/manu_buddy
Source0:        %{name}-%{version}.tar.gz

BuildArch:      noarch

BuildRequires:  python3-devel
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
BuildRequires:  desktop-file-utils
BuildRequires:  appstream

Requires:       python3 >= 3.11
Requires:       gtk4
Requires:       gtk4-layer-shell
Requires:       python3-gobject
Requires:       python3-cairo
Requires:       python3-psutil
Requires:       hicolor-icon-theme
Recommends:     gamemode

%description
Manu Desktop Buddy is a lightweight living desktop pet for Linux Wayland
(KDE Plasma 6 / KWin) featuring Manu the cat. Manu roams along the bottom of
the screen, leaps up to perch on active windows, naps, grooms, rolls playfully,
and reacts to petting and drag-and-drop while automatically hiding with zero
CPU overhead whenever a game launches (without blocking fullscreen browsers).

%prep
%autosetup -n %{name}-%{version}

%build
%{python3} -m pip wheel --no-deps --no-build-isolation --wheel-dir=build/wheels .

%install
%{python3} -m pip install \
    --no-deps \
    --no-index \
    --find-links=build/wheels \
    --root=%{buildroot} \
    --prefix=%{_prefix} \
    --no-compile \
    %{pkg_name}

install -d %{buildroot}%{_datadir}/%{pkg_name}
cp -a assets/sprites %{buildroot}%{_datadir}/%{pkg_name}/sprites

install -Dpm 0644 packaging/desktop/dev.manubuddy.App.desktop \
    %{buildroot}%{_datadir}/applications/dev.manubuddy.App.desktop
install -Dpm 0644 packaging/desktop/dev.manubuddy.App.metainfo.xml \
    %{buildroot}%{_datadir}/metainfo/dev.manubuddy.App.metainfo.xml

for sz in 64 128 256; do
    install -Dpm 0644 packaging/icons/manu-buddy-${sz}.png \
        %{buildroot}%{_datadir}/icons/hicolor/${sz}x${sz}/apps/manu-buddy.png
done

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/dev.manubuddy.App.desktop
appstreamcli validate --no-net %{buildroot}%{_datadir}/metainfo/dev.manubuddy.App.metainfo.xml
test -f %{buildroot}%{python3_sitelib}/%{py_name}/platform/linux/kwin_bridge.js
test -f %{buildroot}%{_datadir}/%{pkg_name}/sprites/manifest.json
PYTHONPATH=%{buildroot}%{python3_sitelib} %{python3} -c "import manu_buddy.core.state_machine, manu_buddy.app"

%files
%license LICENSE
%doc README.md
%{_bindir}/manu-buddy
%{python3_sitelib}/%{py_name}/
%{python3_sitelib}/%{py_name}-%{version}.dist-info/
%{_datadir}/%{pkg_name}/
%{_datadir}/applications/dev.manubuddy.App.desktop
%{_datadir}/metainfo/dev.manubuddy.App.metainfo.xml
%{_datadir}/icons/hicolor/*/apps/manu-buddy.png

%changelog
* Mon Dec 14 2026 assalute <assalute@users.noreply.github.com> - 1.0.1-1
- Fix KWin 6 Z-order occlusion behind maximized/stretched windows (per-window stackingOrderChanged, maximizedChanged/tileChanged, immediate activation promotion) and eliminate ghost perches on Minimize All / KDE Peek at Desktop (win.hidden / hiddenByShowDesktopChanged)

* Mon Dec 14 2026 assalute <assalute@users.noreply.github.com> - 1.0.0-1
- Release v1.0.0: Full orientation-aware mirroring across all asymmetric clips (unified right-facing base orientation, mirrored anchor_x with zero horizontal hop, head-aligned ZZZ particles, and orientation-preserving walk chaining)

* Mon Dec 14 2026 assalute <assalute@users.noreply.github.com> - 0.4.3-1
- Fix playful_roll scale & paw-baseline anchor alignment (match_first_walk_height, flush floor anchor) and align run gallop scale (0.90 ratio) so all 18 clips keep consistent head/body proportions

* Mon Dec 14 2026 assalute <assalute@users.noreply.github.com> - 0.4.2-1
- Upgrade playful_roll to a 15-frame directional roll-onto-back and reversed roll-back-onto-feet animation (stand pose family, exact clip duration), and include the 13-frame behind-the-ear grooming extension

* Mon Dec 14 2026 assalute <assalute@users.noreply.github.com> - 0.4.1-1
- Replace walk cycle with a pose-guided 12-frame anatomically synchronized 4-beat feline walk, switch Big Stretch to a smooth seated-start 12-frame animation in the sit pose family, and fix KWin 6 ActiveLayer=6 fullscreen occlusion so Manu never perches on hidden windows behind fullscreen apps

* Sun Dec 13 2026 assalute <assalute@users.noreply.github.com> - 0.4.0-1
- Add 12-frame Big Stretch (with deep down-stretch linger), Sleepy Yawn, and Zoomies gallop actions, multi-leg window-hopping Zoomies, Do Trick menu across Linux/Windows, and Antigravity CLI manu-sprites skill

* Sun Dec 13 2026 assalute <assalute@users.noreply.github.com> - 0.3.0-1
- Upgrade sprite pipeline to Manifest v2 with sprite-pack discovery, live hot-reload, scale-aware pixel-art filtering, overhang anchor positioning, typed core event/cue bus, AnimationGraph, declarative cross-platform menus, and config.toml auto-save

* Sat Dec 12 2026 assalute <assalute@users.noreply.github.com> - 0.2.0-1
- Add multi-window Z-order landing/perching, full perched behaviors, circadian rhythm, user-configured calm apps, runtime menu controls, live config reload, and live display/DPI/multi-monitor handling

* Thu Dec 10 2026 assalute <assalute@users.noreply.github.com> - 0.1.0-1
- Initial Fedora 44 noarch RPM package for Manu Desktop Buddy
