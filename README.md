AI disclosure: This project was developed with the assistance of AI tools (Claude Opus 5.6).

<!-- ha-marketplace:exclude-start -->
<img src="images/icon.png" alt="" width="80" align="right">
<!-- ha-marketplace:exclude-end -->

# ThinQ Laundry Local

Home Assistant integration for an LG washer and dryer that tells you when a load is finished, without LG's cloud, an account,
an MQTT broker or an add-on. The machines connect to Home Assistant instead of LG.

> **Unofficial**, and not affiliated with LG. Use it at your own risk. It's brand new and in use with one washer and one dryer
> on Home Assistant OS 2026.12.2. So far it has seen the end of one real dryer load. Not tested yet: a washer load, an error on a
> machine, and a power cut. The code hasn't had an independent review.

| Works with | ThinQ model |
|---|---|
| Washer WM3900H | `F3L2CYU__` |
| Dryer DLEX3900 | `RV13B6BSD_D_US_WIFI` |

Other models don't work yet, because each one needs its status layout in `protocol.py`. For many more models, look at
[rethink](https://github.com/anszom/rethink) or [lg-laundry-local](https://github.com/tylerfeldstein/lg-laundry-local).

## What you get

- An event when a load is finished or fails, once per load, also if Home Assistant was restarting when it ended.
- Status, finish time, total time, cycle and connection, plus the washer's door.
- A repair notice after an hour offline.

<!-- ha-marketplace:exclude-start -->
## Install

[![Open ThinQ Laundry Local in the Home Assistant Marketplace or HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=corgicommander&repository=thinq-laundry-local&category=integration)

The button offers to add this as a custom repository in Home Assistant's Marketplace or HACS. Install it there and restart.
<!-- ha-marketplace:exclude-end -->

## Set up

Needs Home Assistant 2026.12 or newer with a fixed address, and a router that can do DNAT.

1. **Settings → Devices & services → Add integration → ThinQ Laundry Local**. It uses the ports 8886 and 8887.
2. In your router, give the machine a fixed address and add two DNAT rules, only for traffic **from that address**: TCP port
   443 to Home Assistant's port 8887, and TCP port 8883 to its port 8886.
3. **Configure → Add a machine → redirect it**, press **Submit**, then reconnect the machine: disconnect it from Wi-Fi in your
   router, or unplug it for a minute.

Keep the rules for as long as you use this. Nothing is changed on the machine, so to undo it, delete the rules and reconnect it.

Without DNAT, you can set up the machine's Wi-Fi again instead. **Configure → Add a machine** explains it, and
`node setup-tool/provision.mjs --ssid "Your Wi-Fi"` from this repository (password on standard input) sends the machine your
Wi-Fi. This way hasn't been tested on a real machine.

## Coming from the LG ThinQ integration

Keep it installed. Once a machine is connected, the new entities can take over the IDs, names and history of the old ones, so
automations and dashboards go on unchanged. You see what will change first, and can undo it under **Configure**. Remote start,
start and stop, power, delayed start and the cycle counter have no local version and go away.

## Limits

- It only reads, so no starting or stopping. The machines no longer work in the LG app.
- Its two ports accept old, weak encryption, because the machines need it. They carry only the state of the laundry.
- Anyone on your network who knows a machine's id could send a false status for it.

[Changelog](CHANGELOG.md) · [Credits](NOTICE.md) · [GPL-2.0](LICENSE)
