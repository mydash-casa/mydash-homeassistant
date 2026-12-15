# MyDash Casa for Home Assistant

MyDash Casa connects your Home Assistant home to Alexa and gives you remote access to your home.

## Requirements

- Home Assistant 2026.10 or newer.
- A MyDash Casa account: [sign up](https://app.mydash.casa/signup).

## Installation

### Home Assistant 2026.11 or newer (Marketplace)

1. Open **Settings > Marketplace** and select **Add from link**.
2. Enter `https://github.com/mydash-casa/mydash-homeassistant` and select **Add**. The first time, Home Assistant asks you to connect a GitHub account; it only reads public information.
3. Open **MyDash Casa** in the list, select **Install** and confirm. Restart Home Assistant if it asks you to.

Updates then appear in **Settings > Updates**. If you installed MyDash Casa with HACS before updating Home Assistant, the Marketplace takes it over automatically.

### Home Assistant 2026.10 (HACS)

1. With [HACS](https://hacs.xyz/) installed, add this repository to HACS as a custom repository with category **Integration**:

   [![Open your Home Assistant instance and add this repository to HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mydash-casa&repository=mydash-homeassistant&category=integration)

   You can also open HACS > Custom repositories and add `https://github.com/mydash-casa/mydash-homeassistant`, selecting **Integration**.
2. In HACS, download **MyDash Casa**, then restart Home Assistant.

### Set up

1. Open **Settings > Devices & services > Add integration > MyDash Casa** and follow the setup instructions using your MyDash Casa account.
2. In the Alexa app, enable the **MyDash Casa** skill and link your MyDash Casa account.

Google Home support is coming soon.

## Support

For help, email [help@mydash.casa](mailto:help@mydash.casa) or [report an issue](https://github.com/mydash-casa/mydash-homeassistant/issues).

## License

Apache License 2.0 (see `LICENSE` and `NOTICE`). The license does not grant use of the MyDash Casa name.
