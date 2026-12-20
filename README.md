# chromium-profiles

Isolated Chromium profiles with one-click switching, low disk and SSD usage,
per-profile proxy, WebRTC lockdown and optional hardware spoofing.

## Quick start (Windows, portable)

1. Download `ChromiumProfiles-portable.zip` from the Releases page and unzip it anywhere (a USB drive works).
2. Run `ChromiumProfiles.exe`. Double-click a profile to open it; use **Settings** for proxy, WebRTC and spoof.

Everything stays in that folder: `data/` holds your profiles, `browser/` holds Chromium.
The bundled browser does not auto-update. To update, replace the contents of `browser/`.
If the zip has no browser, unzip a portable Chromium into `browser/`.

## Building it yourself

Push the repo to GitHub, then either:

- Actions tab > **Build portable app** > Run workflow, or
- push a tag (`git tag v1.0.0 && git push --tags`) to build and publish a release.

Locally: `pip install pyinstaller && pyinstaller --onefile --windowed --name ChromiumProfiles chromium_profiles.py`

## CLI

```
python chromium_profiles.py new work
python chromium_profiles.py profile work --proxy socks5://127.0.0.1:1080 --webrtc strict
python chromium_profiles.py profile work --spoof on --cores 8 --memory 8 --gpu "NVIDIA GTX 1660"
python chromium_profiles.py run work
python chromium_profiles.py list | clean NAME | delete NAME
python chromium_profiles.py set-cache minimal|temp|disk [--mb 100]
```

## Disk and SSD writes

| Cache mode | Behaviour |
|---|---|
| `minimal` (default) | HTTP cache capped to ~1 byte inside the profile; no cache folders are created and deleted every session |
| `temp` | Cache in the OS temp folder, wiped on exit |
| `disk` | Size-capped cache kept in the profile |

Chromium has no supported "memory-only cache" for a normal persistent profile
(only incognito does that). `minimal` is the closest without a RAM disk. Code and
GPU caches are small and managed by Chromium itself. Cookies, history and logins
are SQLite files that are always written.

Downloaded components (hints, Safe Browsing, etc.) are not fetched
(`--disable-component-update`) and are removed on exit.

## Privacy features (per profile)

- **Proxy**: `http`, `https`, `socks4`, `socks5`. If the proxy is down, traffic fails
  instead of falling back to your real IP. Credentials are not accepted in the URL;
  Chromium asks for them in a prompt.
- **DNS**: with a proxy, local name resolution is blocked
  (`--host-resolver-rules`), so lookups cannot bypass it.
- **WebRTC** `strict`: `disable_non_proxied_udp`, so no local or public IP leaks
  over WebRTC. Calls may fail or fall back to TCP. Use `socks5` or `http` proxies.
- **Hardware spoof**: a bundled extension overrides `hardwareConcurrency`,
  `deviceMemory` and the WebGL vendor/renderer.

## Limits (read this)

- Spoofing is JavaScript-level only. Workers, GPU capability parameters, canvas,
  audio, fonts and screen are not changed. Detection scripts can flag mismatches,
  so pick values close to your real hardware.
- A separate profile plus a different proxy separates cookies and IP, but does not
  hide the machine itself.
- `--load-extension` works in Chromium builds. Branded Chrome 137+ removed it.

Test with browserleaks.com (WebRTC, IP, JavaScript pages) after setting up a profile.
