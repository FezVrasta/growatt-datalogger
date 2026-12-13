<p align="center">
  <img src="custom_components/growatt_datalogger/brand/icon.png" width="128" alt="">
</p>

<h1 align="center">Growatt Datalogger</h1>

<p align="center">
  Your solar data in Home Assistant, straight from the inverter.<br>
  No cloud account, no MQTT broker, no add-on, no Docker.
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=FezVrasta&repository=growatt-datalogger&category=integration">
    <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open this repository in HACS">
  </a>
</p>

---

Your Growatt datalogger normally uploads to Growatt's servers. This integration **is** a
server: you point the datalogger at Home Assistant, and it uploads there instead.

Everything stays on your network, and it keeps working when your internet doesn't.

Why this exists instead of using Grott: [fezvrasta.github.io/blog/replacing-grott](https://fezvrasta.github.io/blog/replacing-grott).

## What you get

A device for your datalogger and one for each inverter behind it, with sensors for
everything the inverter reports — PV strings, grid voltage and current, temperatures, and
energy counters. Settings the inverter accepts become controls you can change.

<table>
  <tr>
    <td width="50%"><img src="docs/images/sensors.png" alt="Sensor list showing PV input power and energy, inverter temperatures, per-phase output voltage, amperage and power, and a Last record timestamp"></td>
    <td width="50%"><img src="docs/images/configuration.png" alt="Configuration card with an AC charge switch, battery charge window times, stop-SOC numbers, a charge priority dropdown, an inverter enable switch and an output power limit"></td>
  </tr>
  <tr>
    <td align="center"><em>What the inverter reports</em></td>
    <td align="center"><em>What you can change</em></td>
  </tr>
</table>

Sensors appear as the inverter reports them, so there is no list to configure and nothing
to map by hand.

Energy counters are classified so the **Energy Dashboard** works without templates or
helpers. Just add the inverter under solar production.

On the `offgrid` profile, `ac_input_power` reports instantaneous AC input in watts.
If the grid is your only AC source, use `energy_to_user_total` for grid consumption
in the Energy Dashboard. It includes both the energy supplied directly to your loads
and the energy used to charge the battery. `energy_to_user_today` follows the
inverter's daily reset. Both estimates count generator input too. They were tested
on an SPF 5000 ES without PV generation.

Sensors **keep their last reading overnight** rather than going unavailable. Inverters
stop reporting after sunset, and blanking every entity would put a gap in every history
graph, every night. If you want to know whether data is still arriving, use the
**Last record** sensor or the **Connected** binary sensor.

**Connected** means "still sending", not "socket open". A datalogger dials in, uploads and
hangs up every couple of minutes, so a sensor that followed the connection would flap all
day on perfectly healthy hardware. It turns off after 15 minutes of silence instead, which
makes it safe to alert on directly.

You also get a **Sync time** button and services for reading or writing any register
directly.

## Install

1. Open it in HACS, download it, and restart Home Assistant.

   [![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=FezVrasta&repository=growatt-datalogger&category=integration)

   Or add `https://github.com/FezVrasta/growatt-datalogger` as a custom repository by
   hand, with category **Integration**.

2. Add the integration. The only question is the port — leave it at 5279.

   [![Add the Growatt Datalogger integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=growatt_datalogger)
3. Point your datalogger at Home Assistant:

   **ShineLan / ShineLan-X** — open the datalogger's IP address in a browser and log in.
   The default credentials are `admin` / `admin`. Go to the network settings, turn
   **domain-name resolution off**, set the server IP to your Home Assistant machine, and
   the port to 5279. Then reboot the datalogger — without that it keeps talking to the
   old server and nothing arrives.

   **ShineWiFi-X / ShineWiFi-S** — in the ShinePhone app go to **Me → Datalogger
   configuration**, put the stick into hotspot mode, connect your phone to it, then in
   the advanced server settings turn off domain-name mode and set the IP and port.

4. Wait for the next upload. A minute for most dataloggers, longer for some. The devices
   and sensors appear on their own.

> **If ShinePhone asks for an installer code.** Registering a datalogger yourself, without
> going through an installer, is gated behind a code in most countries. The gate follows
> the region set on your account rather than where the hardware is, and Afghanistan is not
> gated — set your region to Afghanistan, finish the setup, then set it back. That is the
> **app account region**, which is a different setting from the inverter's country/grid
> code. Leave the grid code alone: it sets the voltage and frequency limits the inverter
> disconnects at, and those have to match your actual grid.

To undo it all, set the datalogger's server back to `server.growatt.com`.

> **Note:** by default your inverter stops reporting to Growatt, so ShinePhone and
> ShineServer stop updating. If you want both, see below.

## Coming from another Growatt integration

Your history comes with you. Home Assistant keys history and statistics by entity id, so
handing a Growatt sensor the id its predecessor used carries years of Energy Dashboard
data across, along with every automation and card that pointed at it:

```yaml
action: growatt_datalogger.adopt_history
data:
  target_entity: sensor.growatt_inverter_sml0examp2_output_energy_total
  source_entity_id: sensor.growatt_lifetime_energy_output
```

You can also run the old integration alongside this one while you compare them, whether
it read the Growatt cloud, Grott, or the inverter over Modbus.
[**Migrating**](docs/MIGRATION.md) covers the order to do it in, which sensor matches
which, and what to check once it is done.

## Keeping ShinePhone working

Turn on **Also forward to the Growatt cloud** in the integration's options. Home Assistant
then passes everything through to Growatt as well as reading it.

If Growatt becomes unreachable, Home Assistant takes over answering the datalogger
immediately, so a cloud outage never costs you data.

## Options

Under **Settings → Devices & services → Growatt Datalogger → Configure**.

| Option | Default | What it does |
|---|---|---|
| Also forward to the Growatt cloud | off | Keeps ShinePhone and ShineServer working. |
| Historical records | Fire an event | What to do with the backlog a datalogger replays after an outage. |
| Expose unrecognised registers | off | Adds a disabled diagnostic sensor for every register the integration cannot name. Useful when adding support for a new model; noise otherwise. |

**Historical records** need a word of explanation. After an outage your datalogger replays
what it buffered, but those readings carry a *past* timestamp — writing them to live
sensors would invent power spikes and corrupt your statistics. So they are never merged
with live data. By default they fire a `growatt_datalogger_buffered_record` event an
automation can pick up; the alternative is to discard them.

## Changing inverter settings

Settings whose meaning Growatt actually documents get real entities, under Configuration
on the inverter device — the output power limit, and on a hybrid the charge priority, SOC
limits and charge windows.

A lot of what circulates about *other* registers is community folklore: right on one
person's firmware, wrong on another's. Those entities exist but are created disabled, and
each one shows where its meaning came from in its attributes.

A charge or discharge window's start, its stop and its enable switch go to the inverter
**together**, as one operation. Firmware validates a window as a whole, so writing it a
register at a time can present a start that has moved past a stop that has not.

Every change is read back before it is reported as done, because an inverter will accept a
value and then quietly drop it — arming a window that is still 00:00–00:00 is the case that
turns up in practice. So you get an error rather than a switch that says *on* next to an
inverter that is off.

These settings are also re-read from the inverter every few minutes, so what Home Assistant
shows is what the inverter is actually doing. Change a charge window in ShinePhone and it
turns up here; have the inverter reject one and the entity goes back to matching it. Set
the interval in the integration's options, or to 0 to turn it off — and there is a **Refresh
settings** button on the inverter device to ask right now.

For anything else, there are services:

```yaml
action: growatt_datalogger.read_register
data:
  device_id: <your inverter>
  register: 45
```

```yaml
action: growatt_datalogger.write_register
data:
  device_id: <your inverter>
  register: 3
  value: 80
  confirm: true
```

`confirm` is a deliberate speed bump — writing the wrong holding register on a grid-tied
inverter can change how it behaves on the grid. Use `write_registers` when a value spans
more than one register, so they change together.

## Troubleshooting

**No data at all.** Check the datalogger really was rebooted after you changed its server
setting, and that nothing else on the machine is using port 5279. The **Connected** binary
sensor tells you whether the datalogger has reached Home Assistant at all.

**Nothing appears at all, and the log says the session is encrypted.** Some ShineWiFi
sticks on 2024-and-later firmware open every connection by negotiating a session key with
Growatt's server and encrypt everything after it. This integration cannot read that, so no
devices are created; it raises a repair notice saying so. Worth trying: turn the **cloud
relay off** and reboot the stick, in case it falls back to the older unencrypted protocol.
Please report your stick model and firmware version on
[issue #3](https://github.com/FezVrasta/growatt-datalogger/issues/3).

**A setting won't change — "the inverter rejected …".** The message names the holding
register and translates the inverter's answer, then reads that register back to say
whether the inverter has it at all. *No such register* is the one worth reading closely:
your model keeps that setting somewhere else and retrying will not help. The SPH/SPA
charge schedule lives at registers 1080–1108, and a MOD or MIN TL-XH hybrid does not have
those. Any other answer means the register is there and the inverter refused this
particular change — most often an attempt to enable a window whose start and stop are both
still 00:00.

**A setting changed here but ShinePhone still shows the old value.** With the cloud relay
on, Growatt learns your inverter's settings when the datalogger *announces* — which happens
when it reconnects, not when something changes. So the app can show a charge window that
was replaced an hour ago, and it will catch up on its own. Home Assistant reads the
register back after every write and re-reads the whole settings block on a timer, so where
the two disagree, this one is the one that asked the inverter more recently.

**A setting won't change — "… was accepted, but the inverter never answered a read of
holding register N".** The write was taken and the confirmation was lost. An inverter
committing a holding register stops answering for as long as that takes, so the read that
confirms a write is the request most likely to land in the gap — it is asked three times
over about six seconds before giving up. If all three go unanswered, the write may still
have applied: the whole settings block is re-read immediately, and the entity will show
whatever the inverter actually holds within a few seconds.

**A setting won't change, and the message mentions the Growatt cloud.** With the relay on,
Growatt commands the same datalogger down the same connection. A write of theirs landing
in the same moment as yours puts the old value back before the read-back can see it, which
from the register alone looks exactly like firmware discarding the change. When that is
what happened, the error says so. Turning the relay off in the integration's options is
what settles it.

**Values are wildly wrong — a daily yield in the millions, a temperature in the hundreds.**
Your inverter is being decoded with the wrong register profile. A record normally states
which Modbus registers it carries, which is enough to work the profile out; a few families
report a 0-based block whose registers mean something entirely different, and those cannot
be told apart from the record alone. Off-grid SPF models, and some SPH models behind a
ShineWiFi-S, are the ones affected — they need the `offgrid` profile.

Home Assistant raises a repair notice when it cannot identify an inverter. To fix it, or to
override the choice at any time, open the integration's options and choose **Inverter
profiles**. Each inverter that has reported in gets a dropdown; leave it on *Detect
automatically* unless the readings say otherwise.

**Your model isn't decoded at all.** A packet capture is what makes that fixable:

```sh
python tools/capture.py --out session.jsonl
```

Point the datalogger at the machine running that instead of at Home Assistant; it forwards
to Growatt as normal while recording. **Serial numbers are replaced before anything is
written**, so the capture can go in an issue without publishing your hardware identifiers,
and it still decodes.

## For developers

The protocol itself is a separate, dependency-free package —
[**growatt-protocol**](packages/growatt-protocol) — usable on its own, with or without
Home Assistant:

```sh
pip install growatt-protocol
```

- [Architecture and development](docs/ARCHITECTURE.md) — how records are decoded, how the
  repository is laid out, how to run the tests and cut a release
- [Provenance](PROVENANCE.md) — where every part came from, and under which license

## License

MIT, except the register definitions inside `growatt-protocol`, which are Apache-2.0 and
derived from
[Homeassistant-Growatt-Local-Modbus](https://github.com/WouterTuinstra/Homeassistant-Growatt-Local-Modbus).
See [NOTICE](NOTICE).

This project is **not** derived from `johanmeijer/grott`, which carries no license.
