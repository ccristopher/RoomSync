# RoomSync

RoomSync turns songs playing in Cider into synchronized light shows on Windows.

[![The RoomSync bedroom simulator lit by a Maestro show](showcase/room.webp)](https://ccristopher.github.io/RoomSync/)

**[Play a sample show](https://ccristopher.github.io/RoomSync/)** · **[Download for Windows](https://github.com/ccristopher/RoomSync/releases/latest)**

## Try it on Windows

Download **RoomSyncSetup.exe** on Windows 10 or 11 (x64). Choose **Launch RoomSync demo** at the end of setup to try the controls with simulated fixtures. The demo works without lights or a Cider account.

To use RoomSync with Apple Music, follow the [setup guide](docs/setup.md) to connect Cider, set up your lights, and generate your first show. Beat This! is required for live automatic show generation and is set up by the installer.

## Supported lights

| Fixture | Connection |
| --- | --- |
| Govee H6076 Floor Lamp | Bluetooth LE or LAN |
| Govee H617A LED Strip | Bluetooth LE |
| ZENGGE Sunset Projector (LEDnetWF) | Bluetooth LE |

RoomSync works with any subset of these lights. Concert mode plays synchronized shows, and Ambient mode takes its colors from album artwork.

![The RoomSync desktop console showing the master dimmer, song timeline, and fixture controls](docs/desktop-console.webp)

## More

[Advanced installation and troubleshooting](docs/setup.md) · [Development](docs/development.md) · [Contributing](CONTRIBUTING.md) · [Privacy and security](SECURITY.md)

RoomSync is licensed under the [GNU GPL v3](LICENSE). Bundled fonts have their own notices in [the font directory](design/instrument-web-prototype/public/fonts/type-study).
