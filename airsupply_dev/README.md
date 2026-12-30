# AirSupply Development

A read-only, isolated experimental Home Assistant app for the AirMini history fixes. It builds locally from the v0.9.0 upstream container with the patched Python modules overlaid. This does not require publishing or pulling a private image.

MQTT publishing and automatic startup are disabled by default. Pairing state is stored in the development app's own private data directory. **Do not run it simultaneously with the original AirSupply app, and do not use it to adjust therapy.** See [DOCS.md](DOCS.md) before testing.
