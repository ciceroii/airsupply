# Testing AirSupply Development

Repository URL: `https://github.com/ciceroii/airsupply#ha-dev`.

1. Back up the original AirSupply app in Home Assistant, including its app data. The backup may contain pairing keys; keep it private and local.
2. Add this repository under Settings → Apps → App store → Repositories, then install **AirSupply Development**. The Supervisor builds the image locally from the pinned upstream v0.9.0 image. The build runs the history and export regression tests.
3. Keep **Start on boot** off, **Watchdog** off, and `publish_mqtt: false`. The development app is a different slug and uses separate private data. It does not automatically import pairing credentials from the original.
4. When the AirMini is in standby and not in use for therapy, stop the original AirSupply app and disable its watchdog while testing. Start the development app. Only one app may connect to the AirMini at a time. If the existing Bluetooth bond is present, the development app may still require machine authentication; re-pairing can invalidate the original app's key. Keep the original backup rather than copying or sharing secrets.
5. Open the development app's Ingress page. Add/connect the machine as needed, then request a history sync and check completion of all five signals, CSV timestamps, and received event records. The parser does not calculate AHI yet; leak and pressure units are still unverified. EDF export of nested timestamped data is intentionally unavailable; use CSV/JSON.
6. Stop the development app before restarting the original. Re-pair the original if required. Keep the development app stopped when not testing.
7. Only enable `publish_mqtt` after validating a controlled cutover: it uses the same MQTT device/topic identifiers as the original to preserve entity IDs, so the original must remain stopped. Do not enable both publishers together.

The development app never sends therapy-control commands. Do not rely on experimental statistics for clinical treatment decisions.

## Build and source

The Supervisor builds the Dockerfile in this directory from `ghcr.io/ananthb/airsupply:v0.9.0`, using the upstream native Bluetooth protocol library and Python dependencies. The five modules in `overlay/` are byte-for-byte copies of the patched files in `airsupply/src/airsupply/` on this branch. The regression fixtures are synthetic. The build compiles Python, verifies the native library can load, and executes the bundled tests before an image is installed.

The packaging layout and AppArmor/run scripts are adapted from [ananthb/hass-addons](https://github.com/ananthb/hass-addons) under AGPL-3.0-only; see `LICENSE` in this directory. The application overlay and tests derive from [ananthb/airsupply](https://github.com/ananthb/airsupply) under GPL-3.0-only and retain that license (repository root `LICENSE`).
