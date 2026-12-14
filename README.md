# Radoff integration for Home Assistant

Official Home Assistant integration for Radoff air quality devices. It connects
to your Radoff cloud account and exposes your devices' readings as Home
Assistant sensor entities.

> **Radoff account:** the integration talks to Radoff's production cloud and
> logs in with the same account as the Radoff app.

## What this integration does

The integration signs in to the Radoff cloud API once with your Radoff
account credentials and receives an access key of its own, then polls your
account's devices (every 5 minutes by
default - configurable, see "Options" below) and creates one Home Assistant
sensor entity per measured property per device.

This is a **cloud polling** integration (`iot_class: cloud_polling`): it does
not talk to your Radoff device directly or over the local network, so it only
works while both Home Assistant and the device have internet access.

## Requirements

- Home Assistant 2026.11.0 or later.
- A Radoff account - the one you use in the Radoff app. To see any entity,
  it needs at least one Now+ or Sense.

## Supported devices

Supported in this release:

- **Radoff Now+**
- **Radoff Sense**

**Other device types (Now, Sismoff, City, Life):** not supported, not even on a
best-effort basis. They are left out: no device and no entity is created for
them, and each time the integration loads the log names every type it left
out, once, at `INFO`. A device
of one of these types that an earlier version had already added is kept with
its history - see "Updating from an earlier version" below.

## Installation

If an earlier version of this integration, or the original one it comes
from, is already installed, read "Switching from the original integration"
below first.

### Manually

1. Download `radoff.zip` from the latest release on this repository's
   **Releases** page.
2. In your Home Assistant config directory (the one holding
   `configuration.yaml`; on Home Assistant OS, reach it through the Samba
   share or the SSH app, for example), create the folder
   `custom_components/radoff` and extract the contents of the zip into it,
   so that `custom_components/radoff/manifest.json` exists. If the folder is
   already there, empty it first.
3. Restart Home Assistant.

### With the Marketplace (HACS)

From Home Assistant 2026.11, HACS is built in as the **Marketplace**.

1. Go to **Settings → Marketplace** and search for *Radoff Official*. If it
   is not listed yet, select **Add from link**, enter
   `https://github.com/radoff-life/Radoff-OfficialHA` and select **Add**; if
   asked for a type, choose Integration.
2. Open *Radoff Official*, select **Install**, confirm, and restart Home
   Assistant.

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=radoff-life&category=integration&repository=Radoff-OfficialHA)

## Configuration

Once Home Assistant has restarted, go to **Settings → Devices & Services →
Add Integration**, search for `Radoff` and select it.

The setup form asks for two fields:

- `username` - the email address of your Radoff account (the same one used
  in the Radoff mobile app)
- `password` - the password of that account. It is used once, to create an
  access key for this Home Assistant, and is not stored.

If your account has access to more than one Radoff domain (tenant), you will
see one additional step asking you to pick which domain to use, listed by
name; if it only has access to one, that domain is used without asking.
There is no device-selection step: every Now+ and Sense on the selected domain
is added automatically. If the domain has none, a last step says so before the
integration is added anyway; a device added to the domain later is added by
the next poll.

One Radoff account can hold access keys for at most five Home Assistant
installations. If setup reports that the limit is reached, remove the Radoff
integration from a Home Assistant you no longer use - removing it revokes its
key, if Radoff can be reached at that moment - or ask Radoff support to revoke
one.

Changing your Radoff password does not affect the access key. If the key is
revoked, Home Assistant shows a **Reconfigure** notification: entering the
password again creates a new key, without removing the integration or losing
any history.

## Options

Once the integration is configured, open **Settings → Devices & Services →
Radoff** and select **Configure** to change:

- **Polling interval** - how often, in seconds, the integration polls the
  Radoff API. Defaults to 300 seconds (5 minutes); the form enforces a
  minimum of 60 seconds and a maximum of 3600 (one hour). Changing the
  options reloads the integration (saving them unchanged does not), and the
  new interval takes effect immediately, no restart needed. See "How much
  this integration polls" below for why those are the numbers.
- **Generate index entities** - whether to also create a qualitative
  `*_index` sensor (see "Entities produced" below) alongside each applicable
  measurement, in addition to its raw value. Enabled by default.
  Toggling this off removes the `*_index` entities on the next reload;
  toggling it back on recreates them.

If the Radoff API responds with a rate-limit error (HTTP 429), the log
message names your account's currently configured polling interval and
points you at this options page.

## How much this integration polls

The cost of one installation, in requests:

- **one request every 300 seconds** (the configured interval), plus one more
  per additional page if your account has more than 200 devices - the device
  list carries each device's telemetry inline, so a cycle costs the same
  whether you own one device or fifty;
- **one request per device type, per restart** - the measurement schema of a
  type, fetched once when the integration loads and then cached for as long
  as it stays loaded. Only the two supported types are asked for, so this is
  at most two requests at startup and none afterwards.

The two numbers behind the interval:

- **60 seconds is the floor because of the device, not the API.** A Radoff
  device emits one message per minute, and the radon value it carries is
  aggregated over at least five minutes. Polling faster returns the same
  reading again - it does not make your data fresher.
- **300 seconds is the default because the quota is shared.** Radoff
  allows each account 3,000 requests a day, at most one per second, across
  all the Home Assistant installations it has keys for. One installation at
  60 seconds uses 1,440 of them; at 300 seconds the five installations an
  account can have use about 1,440 together.

Each installation also polls on a small fixed offset of its own (up to 10% of
the interval, derived from the config entry, so it is the same across
restarts). Without it, every installation configured at the default would
send its request on the same round minute and turn a load the shared quota
absorbs comfortably into a periodic spike.

On a rate-limit error the integration skips the cycle rather than retrying
immediately, backing off from about 5 seconds and doubling while the errors
continue, and never sooner than Radoff asks for when the daily quota is
spent. Your entities keep the readings from the previous cycle during a
skipped one: a 429 means the request was not made, not that your device went
offline.

## Entities produced

For every Now+ and Sense on the selected domain, the integration creates one
sensor entity per measurement its device type declares. It does not decide that list
itself: it asks Radoff's API which measurements a device type has, and with
which unit and which quality bands. On a Now+ that is temperature, humidity,
pressure, CO₂ (eCO₂), TVOC, PM1, PM2.5, PM10 and an air quality index; a
Sense adds radon.

If the "Generate index entities" option is enabled for the config entry
(enabled by default - see "Options" above), an additional qualitative
`*_index` sensor is created alongside each measurement that has quality
bands. Its levels carry the words the Radoff app shows: Optimal, Acceptable,
Moderate, High, Critical for the pollutants; Excellent, Good, Acceptable,
Poor, Critical for the air quality index; Low, Optimal, High for temperature
and humidity.

Every device also gets two diagnostic entities: *Cloud connection*, on while
Radoff reports the device as connected and `unknown` for a status this
version does not recognise, and *Last data received*, the time of its latest
reading. Both stay available while the device is disconnected,
since that is what they report, and *Last data received* keeps its last time
when Radoff has nothing newer for the device.

Two entities behave differently on purpose:

- **Pressure**: reported in pascals (Pa), the unit the API sends. To see it
  in hPa or mbar, change the unit on the entity itself
  (entity settings → **Unit of measurement**); Home Assistant converts it for
  you and keeps the history.
- **Radon**: reported in Bq/m³ on every install. To see it in pCi/L, change
  the unit on the entity itself.

**TVOC** deserves a note: Radoff's API declares its unit as `V - Ix`, which is
not a concentration. The entity is published with that unit exactly as the API
gives it and with no device class - the alternative, a bare number with no
unit, looks like a concentration whose unit went missing. If you are upgrading
from a version that showed TVOC in µg/m³, see "Updating from an earlier
version" below: the unit change breaks that entity's long-term statistics.

## Radon averages and reference level

A Sense, which measures radon, also gets these entities, all in Bq/m³ only -
unlike the *Radon* sensor they have no radon device class, so their unit
cannot be changed to pCi/L:

- *Radon 24h average*, *Radon 7-day average* and *Radon 30-day average*. The
  7-day and 30-day averages are created disabled.
- *Radon annual average (indicative)*: the average of the last 365 days, or
  of the days there are until a year has gone by. Its `days_with_data`
  attribute says how many days it rests on.
- *Radon 24h peak*: the highest hourly maximum of the last 24 hours.
- *Radon reference level*, a choice among the device's configuration
  entities: 300 by default, for existing homes; 200 for homes built from
  2025; 100, as the WHO recommends. The choice is kept across restarts.
- *Radon above reference level (indicative)*: on when the annual average is
  above that Sense's reference level, `unknown` until the average rests on 30
  days of data (720 hours). Its `reference_level` attribute is the level it
  compares against.

The averages and the peak come from the long-term statistics Home Assistant
keeps for the Sense's *Radon* sensor - an average is the mean of the hourly
means - so they cost no call to Radoff's API. They are recomputed after each
poll that Radoff answers successfully, not after a failed poll (the API
unreachable or answering with an error) nor after a cycle skipped on a
rate-limit error; meanwhile they keep their last values.

- **Indicative, not a legal measurement.** Italian law (D.Lgs. 101/2020)
  measures radon with passive dosimeters over a whole year. The annual
  average and the verdict above are an indication drawn from the Sense's
  readings, not that measurement.
- **No statistics, no averages.** If the *Radon* sensor is excluded from the
  recorder, or disabled, its statistics are not read, not even those already
  recorded, and the averages, the peak and the verdict stay `unknown`.
- **Hours without new data count.** A connected Sense that sends nothing new
  keeps its last value (see "Availability" under "Known limitations"), and
  those hours enter the statistics with that value repeated.
- **History from the original integration.** If you switched from
  `raelix/HA-Radoff-integration`, the averages start from the radon history
  it recorded only if its radon sensor kept long-term statistics
  (`state_class: measurement`); if it did not, they start from the switch.

## Automations

The measurement entities carry Home Assistant's standard device classes
(radon, CO₂, PM2.5, temperature and so on), so its built-in triggers (**Air
quality**, **Temperature**, **Humidity**) work on them as they are, with no
template. In the automation editor, add a trigger and look under those
groups. In YAML, replace the entity IDs below with yours. The radon level
example names its unit because radon has two (Bq/m³ and pCi/L); CO₂ only has
ppm.

The radon averages and peak have no radon device class, so these radon
triggers and conditions leave them out even when you target a Sense's area or
device: they fire for its *Radon* sensor only. To automate on an average, use
a `numeric_state` trigger on its entity.

Radon above 300 Bq/m³ on a Sense:

```yaml
automation:
  - alias: Radon above 300 Bq/m³
    triggers:
      - trigger: air_quality.radon_crossed_threshold
        target:
          entity_id: sensor.sense_radon
        options:
          threshold:
            type: above
            value:
              number: 300
              unit_of_measurement: "Bq/m³"
    actions:
      - action: notify.notify
        data:
          message: Radon is above 300 Bq/m³.
```

CO₂ above 1000 ppm:

```yaml
automation:
  - alias: CO₂ above 1000 ppm
    triggers:
      - trigger: air_quality.co2_crossed_threshold
        target:
          entity_id: sensor.now_plus_co2
        options:
          threshold:
            type: above
            value:
              number: 1000
    actions:
      - action: notify.notify
        data:
          message: CO₂ is above 1000 ppm.
```

Annual radon average above a Sense's reference level:

Each Sense has its own *Radon above reference level (indicative)*, so write
one automation per Sense, triggered when that entity turns on.

```yaml
automation:
  - alias: Annual radon average above the reference level
    triggers:
      - trigger: state
        entity_id: binary_sensor.sense_radon_above_reference_level_indicative
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: The annual radon average is above the reference level.
```

The first verdict, once there are 30 days of data, notifies too. The
notification repeats after a database error; when Radoff leaves the Sense
out of a poll and lists it again (the verdict goes `unknown`, then on); after
a start of Home Assistant while Radoff was unreachable; and after a reload of
the integration, including changing its options, a successful new
authentication or fixing a repair.

## Updating from an earlier version

### Switching from the original integration

This integration is based on `raelix/HA-Radoff-integration` (see
"License"). Both use the domain `radoff`,
so installing this one in place of the original keeps your configuration,
which is migrated on the first start.

Do **not** delete the Radoff integration under **Settings → Devices &
Services**, and do not uninstall the original from the Marketplace (its
**Delete and uninstall**): both delete its setup together with its devices
and entities. Replace only the code.

**If you installed the original from the Marketplace** (or from HACS before
Home Assistant 2026.11), the Marketplace does not install *Radoff Official*
over it: it answers that the `radoff` directory belongs to
`raelix/HA-Radoff-integration`. Remove the original's files by hand first:

1. In your Home Assistant config directory (see "Manually" under
   "Installation"), delete the `custom_components/radoff` folder, and
   restart Home Assistant. Your Radoff setup, with its devices, entities and
   history, is kept, but it does not load until step 2. Home Assistant
   raises a repair, *Integration radoff not found*: do not choose **Remove
   previous configurations** there, which deletes the setup with its devices
   and entities.
2. Install *Radoff Official* from the Marketplace (see "With the Marketplace
   (HACS)" under "Installation"), and restart Home Assistant.

After the restart, two repairs under **Settings → System → Repairs** ask you
to pick your domain and to switch to an access key (see "What the update
changes" below). The Marketplace no longer lists the original as downloaded:
it lists *Radoff Official*, and offers its updates.

If you installed the original from the Marketplace but already replaced the
files by hand, as an earlier version of this README said, the Marketplace
still lists the original as downloaded: do not install its updates, which
would put the original files back. To move to *Radoff Official* in the
Marketplace, follow the two steps above.

**If you installed the original by hand**, either follow the same two steps,
to get later updates from the Marketplace, or install this integration
manually (see "Installation") over the existing `custom_components/radoff`
folder, and restart.

### What the update changes

Updating to this version migrates your existing entities rather than replacing
them. Every sensor keeps its entity ID, so **your dashboards, automations and
history keep working**, and nothing has to be removed and added again. What
changes underneath is the identifier the integration uses internally: entities
used to be keyed on Radoff's internal device ID, and are now keyed on the
device's serial number, which is the only identifier the current API has.
Coming from 2.0.1, they already are, and nothing is rewritten.

You will be asked to pick your domain once, after the update. Configurations
created before this version either never recorded one or recorded it in a form
the current API does not accept, and there is no way to work it out without
asking Radoff - so the integration raises a repair under **Settings → System →
Repairs** and the choice is one click. Until you make it the integration does
not load and its entities are unavailable; your devices and their history are
untouched.

A few things do change visibly, and they are worth knowing about *before* you
see them in a graph:

- **Temperature jumps by about 4 °C** if you come from 1.0.0 or earlier.
  Those versions multiplied the raw reading by a wrong factor. The new values
  are the correct ones; the step in your history is where the fix landed, not
  a sensor fault. 2.0.x had already dropped the factor.
- **TVOC's unit changes** from µg/m³ to `V - Ix` (see above). Home Assistant
  treats a unit change on an existing entity as a break in its long-term
  statistics: the old series is closed and a new one starts, so expect a gap
  in that one graph. The short-term history is unaffected and the entity keeps
  working throughout.
- **The quality levels are renamed.** They now come from Radoff's API instead
  of being invented here: `medium` no longer exists, and the states are
  `excellent` → `high` → `good` → `poor` → `terrible` (`low` → `good` →
  `high` for temperature and humidity), shown with the Radoff app's words. If
  an automation compares an `*_index` sensor against a state string, check
  it - the numeric sensors are unaffected.
- **Polling slows down by default**, from every 60 seconds to every 300.
  The interval can now be changed under "Options".
- **Devices of a type no longer supported, such as Now, stop receiving
  data.** They are not deleted, so their history and the automations that use
  them stay; a repair under **Settings → System → Repairs** lists them, and
  each one can be deleted from its device page when you no longer need it.

Coming from 2.0.x, three more things change:

- **A measure entity is unavailable only while its device is disconnected**, no
  longer after ten minutes without fresh data (see "Availability" under
  "Known limitations"). Automations triggered by `unavailable` see it less
  often.
- ***Cloud connection* and *Last data received* carry on** under the same
  entity IDs, with their history. *Last data received* keeps its last time
  instead of going `unknown` when Radoff has no data for the device.
- **If you went from 1.0.0 through 2.0.0**, it re-created your entities,
  most of them with IDs ending in `_2`, and left the old ones unavailable.
  Those keep the original entity IDs and the history before 2.0.0, and this
  update leaves them as they are: delete them only when you no longer need
  that history.

After updating, a configuration that still stores your password offers a
repair under **Settings → System → Repairs** to switch to an access key: it
signs in once with the stored password, and the password is deleted as soon as
the key has read your devices. Your entities and their history are untouched.

New entities simply appear where your devices support them - radon on a Sense -
with no history behind them, because no earlier version created them.

## Known limitations

- **Device coverage**: only Now+ and Sense are supported; every other type is
  left out (see "Supported devices" above).
- **Sensor order**: on a configuration that uses an access key, a device's
  sensors are ordered by their internal measurement name rather than as the
  Radoff app orders them.
- **Per-device configuration**: the measurement schema is published per device
  *type*, not per device. An individual unit with a measurement switched off
  in its Radoff configuration will still get that entity, and it will show
  `unknown` permanently - from here it is indistinguishable from a measurement
  the device has simply not sent yet.
- **Copies of the same Home Assistant**: a backup restored on a second
  machine shares the first one's identity, and so its access key. Each time
  either signs in again it revokes the other's key; remove the integration
  from one of them to stop it.
- **Rate limit at startup**: when the daily quota is spent while the
  integration is loading, Home Assistant retries the setup on its own
  schedule, which can be sooner than Radoff asked for.
- **Re-authentication timing** (configurations that still store the
  password): if your Radoff account password changes, Home
  Assistant will prompt you to re-enter it (**Settings → Devices & Services →
  Radoff → Reconfigure**) without removing or re-adding the integration and
  without losing entity history. Since this integration now renews its
  Cognito session via a lightweight token refresh instead of a full login on
  every cycle, how quickly the prompt appears depends on when that refresh
  (or a live request) actually gets rejected by Radoff's cloud, rather than
  on a fixed token lifetime: this can be as soon as the next poll or two (if
  Radoff invalidates sessions immediately), after two consecutive rejected
  refresh attempts, or - in the worst case, if the existing session is
  neither actively revoked nor ever fails a refresh - as late as the
  underlying Cognito session's own refresh-token lifetime, which has not
  been independently verified against a real account (Cognito's own default
  is 30 days). Reloading the integration or restarting Home Assistant forces
  an immediate full login instead of waiting.
- **Availability**: a Sense's *Radon reference level* is always available.
  Any other entity is unavailable when Radoff reports its device as
  disconnected, except *Cloud connection*, *Last data received* and, on a
  Sense, *Radon above reference level (indicative)*, which stay available
  even then. A device Radoff no longer lists has all its entities
  unavailable, except the reference level and the verdict, which turns
  `unknown`. When a poll fails - Radoff cannot be reached or refuses the
  request; a cycle skipped on a rate-limit error is not a failure, see "How
  much this integration polls" - the measurement entities, their index
  sensors, *Cloud connection* and *Last data received* go unavailable, while
  a Sense's radon averages, peak and verdict keep their last computation.
  While Home Assistant's own database cannot be read, the radon averages,
  peak and verdict are unavailable. An entity is unavailable at no other
  time. In particular, a connected device that sends nothing keeps its
  entities available: Radoff's device list looks at a six-hour window and
  does not widen it, so a device quieter than that is reported without
  telemetry while still being online, and treating that as a fault would
  report working devices as broken.

  What such an entity shows is the last value it received, restored across
  Home Assistant restarts - so history stays continuous - or `unknown` if it
  has never received one. **The state alone does not tell you how old a value
  is**: use the entity's `last_measured_at` attribute, which always carries
  the timestamp of the value actually being shown. Radon is where this
  matters most, since it is sampled more slowly than everything around it.

  Two more attributes are there for support: `connection_status_updated_at`
  and `status` (the administrative status, which is a different field and
  does not affect availability). `connection_status_updated_at` is when
  Radoff last **changed** the device's connection status, not when it last
  checked it - so on a device that has been online for a month it reads a
  month old, and that is what a healthy device looks like, not a stale
  reading.

## Troubleshooting

- **A Reconfigure notification, entities unavailable** (log: `Radoff
  credentials are no longer valid, starting re-auth`): Radoff rejected the
  access key, which was revoked or whose account was disabled. Select
  **Reconfigure** and enter your password: a new key is created and nothing
  is lost. For the limit on installations see "Configuration".
- **Entities unavailable, log `Error fetching radoff (...) data: ...`**:
  Radoff, or Home Assistant's internet access, is down. Nothing to do: the
  next poll tries again, and the log has one `INFO`, `Fetching ... data
  recovered`, when it works.
- **Log `Radoff asked to back off`** (HTTP 429): Radoff asked this
  integration to slow down. Raise the polling interval under **Configure**
  (see "How much this integration polls"). The entities keep their readings;
  the warning is written again only after a poll has succeeded.
- **Repair *Radoff denied access to the domain used for ...***: your account
  no longer reaches the domain saved. Open the repair and **Submit** to choose
  one; your devices and history are kept. The repair *Radoff does not know
  which domain to use* is the same (see "What the update changes").
- **Entities unavailable right after the account was created**: the first
  access key of a new account takes a few minutes to activate, and the
  integration tries again on its own. After 30 minutes a repair *The Radoff
  access key of ... is not active yet* appears: contact Radoff support.
- **A device is missing**: a type other than Now+ or Sense is left out (the
  log names it at `INFO`, see "Supported devices"); one added to the domain
  later appears on the next poll. Home Assistant does not delete a device
  Radoff still lists; one deleted while the integration was not loaded comes
  back on the next poll.

To see more, turn on debug logging under **Settings → Devices & Services →
Radoff** (⋮ menu → **Enable debug logging**), or in `configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.radoff: debug
```

Attach the diagnostics file, not the log, to an issue: see "Getting support".

## Removing the integration

1. Go to **Settings → Devices & Services → Radoff**, open the ⋮ menu of the
   entry and select **Delete**. Home Assistant deletes the entry's devices and
   entities.
2. Then remove the code, **after** step 1, as the integration needs it to
   remove its key:
   - **Manually**: delete the `custom_components/radoff` folder.
   - **Marketplace**: open *Radoff Official* and choose **Uninstall**.
3. Restart Home Assistant.

**The access key.** The entry revokes its access key as it is removed. If that
fails, the log has a `WARNING`, `Could not revoke the Radoff API key of the
removed entry`. If the key is still active, it counts against the account's
limit of installations: adding Radoff again to this Home Assistant with the
same Radoff account replaces it; otherwise, contact Radoff support. An entry
that still stores the password has no key, and the password is deleted with
the entry. Your Radoff account, its devices and its password are not touched.

**What stays.** Home Assistant does not delete history when you remove an
integration: the recorder purges the states of the removed entities by its
usual rules, and their long-term statistics stay until you delete them under
**Settings → Tools → Statistics**.

## Privacy

- **What is stored**: your Radoff username, the selected domain and the
  access key. The password only in a configuration not yet switched to a key.
- **Where data goes**: only to Radoff's cloud - its API and its sign-in
  service, hosted on AWS - to sign in and read your devices. The integration
  talks to no other service.
- **Diagnostics** leave out credentials, tokens, your username, domain and
  device serial numbers. Measurements are included: they are not personal
  data.

## Getting support

If something isn't working, please open an issue on this repository's issue
tracker rather than emailing logs around. Before opening an issue:

1. In Home Assistant, go to **Settings → Devices & Services → Radoff**, open
   the integration, and download the diagnostics file (⋮ menu → **Download
   diagnostics**).
2. Attach that diagnostics file to the issue instead of pasting raw logs.
   Diagnostics are redacted before download (see "Privacy"); raw debug logs
   are not, and may contain data that should not be shared publicly.
3. Describe what you expected to happen and what happened instead, including
   your Radoff device model.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to
set up the development environment, run lint and tests, and the branching and
versioning conventions used in this repository.

## License

This integration is based on the code of [@raelix](https://github.com/raelix)
(`raelix/HA-Radoff-integration`, MIT License), rewritten by Radoff.

This project is licensed under the MIT License - see [LICENSE](LICENSE) for
details. See [NOTICE](NOTICE.md) for attribution to the `integration_blueprint`
template this repository was originally scaffolded from and to the original
author of the integration's code.