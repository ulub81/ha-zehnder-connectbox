# Changelog

All notable changes to this project will be documented in this file. The
project follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.0] - 2026-12-27

What Home Assistant shows is easier to read. Entities, their IDs, states and the
actions stay the same, so dashboards and automations keep working. Names,
icons and categories change with the update, also for existing installations.

### Added

- Offer forms for the switching times, functions and days of the schedules in
  the actions, instead of a field for code.
- Show the current radio duty cycle next to the option that affects it.
- Show the level a ComfoSpot 50 runs at in sensor-controlled operation,
  estimated from its fan speeds. The dialog of the fan marked "Off" before,
  because there was no percentage.
- Translate the attributes in the details of the entities.

### Changed

- Shorten names that were cut off and start related ones with the same word, so
  they stand next to each other: for example all filter values.
- Move technical values (fan speeds, filter runtime, history, weekly schedule)
  to the diagnostics, and the absence planner to the configuration.
- Give every setting an icon of its own, partly depending on its state.
- Use input fields instead of sliders for durations; the names have room there,
  and a value is not changed by accident while scrolling.
- Word dialogs and messages more clearly, with the names Home Assistant shows.
  The search says when no ConnectBox was found, and the pairing how much time
  there is to press the button.
- Show the hint of the firmware update in the language of the system.
- Call a ConnectBox "ConnectBox Home" instead of just "Home", the name of the
  system. A title or device name you chose is kept.
- Disable some entities by default for new installations: the four sensor
  indicators of a unit, country, network connection and system version.

### Fixed

- Do not take the confirmation of a request for an answer of the unit. The
  indicator of 0.5.0 showed that a unit reports its values although none
  arrived. It is now called "Readings complete" and turns off as soon as a
  value is missing. A value that does not arrive within ten minutes is
  requested less often.
- Ignore blanks at the end of a room's name in the name of its device.

## [0.5.0] - 2026-12-26

A rework of the integration from the ground up. Entities, their IDs, the
pairing and the services stay the same; the changes in behaviour are listed
below. The commands sent to the ConnectBox are byte for byte those of 0.4.2,
checked against a simulated ConnectBox.

### Added

- Show per unit whether it reports its values. The ones it does not report are
  listed as an attribute.
- Set how often fan speeds and temperatures are requested (1–30 minutes) in
  the options of the integration.
- Show a change made in the official app within about a second instead of with
  the next regular read.
- Find a ConnectBox again that got another address in the local network.
- Delete the device of a unit that is no longer attached to the ConnectBox.
- Report in the diagnostics how reliable and how fast the connection is, how
  much radio traffic the integration causes, and which values each unit answers.

### Changed

- Require Home Assistant 2025.8 or newer.
- Request settings, sensor states and the error log only once an hour, along
  with the filter counters, and fan speeds right after a level changed.
- Finish the setup without waiting for the units; their values follow within
  seconds.
- Keep the last state for up to a minute when the connection is interrupted,
  so automations do not trip over unavailable entities. Commands wait up to 20
  seconds for the connection.
- Show a fan speed or temperature as unavailable when it was not confirmed for
  15 minutes. The ConnectBox keeps reporting the last one it received, which
  could be days old.
- **Behaviour:** turning a fan on without a speed keeps its level, or returns
  to the last one if the unit was off, instead of selecting level 1. Turning a
  fan off while the whole system is in standby does nothing.
- Leave out the `time` attribute of the radio duty cycle and the last connection
  of Home Assistant itself in the list of users, which caused a new state every
  minute. Icons come from the icon file, so entities have no `icon` attribute.
- Disable the summer ventilation role sensor by default for new units; the
  select shows the same.

### Fixed

- Show the values of a unit that refuses some of them. A single refused value
  used to end the reading of the whole unit.
- Return to the last operating mode when the ventilation is switched on after
  a restart of Home Assistant in standby, instead of always to manual.
- Keep the chosen period of the absence planner over a restart.
- Keep the history when the ConnectBox restarts and forgets it.

## [0.4.2] - 2026-12-26

Reading the units takes about half the radio traffic of 0.4.1.

### Changed

- Read fan speeds, temperatures and fault values every two minutes instead of
  every minute. Since 0.4.1 the units behind a silent one are read as well,
  which raised the radio duty cycle of a ConnectBox with six ComfoSpot 50
  units, two of which do not answer, from 37 % to 61 %.

### Fixed

- Ask a unit that does not answer again right after the ConnectBox was
  restarted instead of up to 15 minutes later.

## [0.4.1] - 2026-12-26

A unit that does not answer no longer keeps the values of the other units from
being updated; checked on a ConnectBox with six ComfoSpot 50 units, two of
which do not answer.

### Fixed

- Keep the other units up to date when one does not answer. A single unit used
  to end every property refresh, so fan speeds, temperatures, faults and filter
  counters of the units behind it in the list were never read. Such a unit is
  now read last and, after repeated failures, only every 15 minutes, and the
  log names it with the reason.
- Ask a unit again for its fan state and settings after it rejected them,
  instead of skipping them until the integration is reloaded.
- Make up for a refresh that was cut short with the next one instead of up to
  15 minutes later.
- Reset a unit's filter timer even if another unit does not answer.

## [0.4.0] - 2026-11-20

The remaining functions of the official app for ComfoSpot 50 systems, each
checked against the app on a ConnectBox with six ComfoSpot 50 units; the
firmware upload follows the app and is tested offline until a newer package
is published.

### Added

- Start and stop a room's boost and set its duration, set the runtime of
  level 1 per hour and the summer ventilation role of a unit, and show its
  bath function, automatic operation sensors and error log.
- Add a fan status sensor per unit that shows what the unit is doing right
  now (central off, standby, level 1–4, sensor mode, boost, summer
  ventilation) with a matching icon, and carries the level, situation, fan
  speeds, supply-only operation, end times and active fault codes as
  attributes for dashboards.
- List the active fault codes on the fault sensor.
- Add icons for the ventilation levels, fan speeds, filter values and end
  times.
- Select the active weekly schedule, as on the app's plan page.
- Add the app's absence planner: a switch with start and end, and an
  indicator while the absence runs.
- Add services to add, change and remove daily schedules (switching times
  and timed boost or summer ventilation) and weekly schedules.
- Show the app's history (Verlauf) and the radio duty cycle the ConnectBox
  logs.
- Change the system name and language, switch the access over the internet,
  and change each room's name and type, as on the app's settings pages.
- Show the paired apps (Benutzer), the country and network connection, the
  system version and the firmware update state of the units, and register
  the ConnectBox's serial number.
- Install a newer firmware package of the official app with a firmware update
  entity; the package is copied into the folder `zehnder_connectbox`.
- Switch between at home and away while the schedule keeps running, like the
  house on the app's start screen.

### Changed

- Require Home Assistant 2025.3 or newer; earlier versions lack the entity
  setup type the integration already used.
- Show the ventilation levels with numbered icons (1–4), clearly apart from
  the sensor-controlled `auto` preset.
- **Breaking:** the ventilation presets are now `level_1` to `level_4` and
  `auto`, so the frontend shows them translated ("Stufe 1" …). Automations
  that call `fan.set_preset_mode` with `Level 1` to `Level 4` must be updated.

### Removed

- The test builds' property capture switches and the capture in the
  diagnostics; their registry entries are deleted at setup.

### Fixed

- Link the units to the ConnectBox on Home Assistant versions that do not
  accept the device ID for the link.
- Stop passing the deprecated `via_device` device information and use
  `UnitOfRatio.PARTS_PER_MILLION` for CO2, both removed in Home Assistant
  2027.8. The link to the ConnectBox is still set when devices are registered.
- Report the filter runtime, remaining runtime and maintenance interval in
  days instead of hours; the unit counts days (for example a 90-day
  interval).

## [0.3.1] - 2026-11-17

### Added

- Expose humidity and CO2/CO2-equivalent readings and the sensor-controlled
  Auto preset for ComfoAir 70 units with a detected sensor board (#16).
  A device owner confirmed readings and switching between Auto and manual
  levels against the official app on a unit with a VOC board. CS50-only
  sensor-status properties and unrelated capabilities remain unchanged.

## [0.3.0] - 2026-11-17

### Added

- Start and stop the configured summer ventilation interval, enable or disable
  the global function, and configure its 1–24 hour duration. Controls require
  all attached units to have a validated profile and report the capability (#2).
- Offer sensor-controlled Auto for ComfoSpot 50 units with a detected sensor
  board, and show humidity and CO2 readings when reported. VOC boards report
  a CO2 equivalent through the same CO2 entity.
- Show diagnostic availability indicators for the ComfoSpot 50 temperature,
  humidity and CO2 sensors.
- Include current and per-situation levels, sensor-mode availability, sensor
  readings and readings of unmapped sensor types in the diagnostics.
- Allow choosing the name shown for this Home Assistant instance during pairing.
- Configure each room's level for the app's situations (at home, asleep,
  away, frost protection) from Home Assistant.
- Show when a temporary change of a room ends, such as a level changed on the
  unit's control panel.
- Show the active situation and select the situation at home or away, which
  switches to the manual mode.
- Show when a room's running boost ends.
- Show the role of each ComfoSpot 50 in the summer ventilation (supply,
  exhaust, or both).
- Show when a ComfoSpot 50 runs in supply-only operation, switched on at the
  unit's control panel. The operation can only be read, not switched (#1).

### Changed

- Refresh temperatures, fan speeds and fault values every minute, and filter
  counters every 15 minutes. Newly discovered or returning units get a full
  property refresh.
- Reflect the current ventilation level reported by the unit, including
  changes made on its control panel, and sensor-controlled operation as Auto.
- Group fan speeds and filter runtime sensors with the primary device sensors.
- Use scheduled refreshes for missing read-only values instead of repeatedly
  polling for them; filter resets still require confirmed read-back.
- Create the extract-air temperature entity only after a usable value is
  reported. An unavailable entity left from an earlier version may need to be
  removed from Home Assistant's entity registry.

### Fixed

- Start a Home Assistant reauthentication flow when the ConnectBox certificate
  changes, with deliberate physical pairing to the same gateway. Update the
  existing entry without losing its device/entity customizations. Verify a
  known gateway address over TLS when UDP discovery is blocked (#15).
- Show translated validation messages for expected command refusals, including
  summer ventilation, missing sensor boards, filter reset and situation
  selection. Distinguish communication failures and unconfirmed changes (#15).
- Keep a running summer interval visible and stoppable when its global
  function is disabled in the official app.
- Retain valid telemetry across empty property refreshes and preserve core
  telemetry when an optional property request is rejected.
- Do not display temperature readings as valid when their sensors report
  that they are unavailable.

## [0.2.0] - 2026-09-15

### Changed

- Refine the integration icon with centered ventilation and wireless symbols.
- Expand the user documentation with the software-only architecture, a full
  entity reference, and Home Assistant screenshots.

### Fixed

- Keep periodically refreshed ventilation-unit telemetry available across the
  faster room-state polls and command read-backs.
- Accept Home Assistant's positional fan turn-on parameters and default to
  ventilation level 1 when no speed is supplied.
- Hide an unset hardware version reported by a ventilation unit as zero.
- Present the filter warning as a clear filter-replacement requirement.

### Added

- Initial HACS-compatible Home Assistant integration structure.
- Local ConnectBox discovery, physical pairing, and certificate pinning.
- ConnectBox and attached ventilation-unit device model.
- Fan-level, standby, operating-mode, temperature, fan-speed, filter, and fault
  entities for the supported single-room ventilation profile.
- Confirmed ComfoSpot 50 and provisional ComfoAir 70 profile identification.
- Privacy-preserving Home Assistant diagnostics.
- Named fan presets for ventilation levels 1–4.
- Device firmware, hardware, and radio signal information.
- Filter warnings derived from the remaining or maximum runtime when the
  device does not report a dedicated warning flag.
- ComfoSpot 50 filter-timer reset button with gateway acknowledgements, state
  readback, and documented dashboard confirmation.

[Unreleased]: https://github.com/ulub81/ha-zehnder-connectbox/compare/0.6.0...HEAD
[0.6.0]: https://github.com/ulub81/ha-zehnder-connectbox/compare/0.5.0...0.6.0
[0.5.0]: https://github.com/ulub81/ha-zehnder-connectbox/compare/0.4.2...0.5.0
[0.4.2]: https://github.com/ulub81/ha-zehnder-connectbox/compare/0.4.1...0.4.2
[0.4.1]: https://github.com/ulub81/ha-zehnder-connectbox/compare/0.4.0...0.4.1
[0.4.0]: https://github.com/ulub81/ha-zehnder-connectbox/releases/tag/0.4.0
[0.3.1]: https://github.com/andyblenk/ha-zehnder-connectbox/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/andyblenk/ha-zehnder-connectbox/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/andyblenk/ha-zehnder-connectbox/releases/tag/v0.2.0
