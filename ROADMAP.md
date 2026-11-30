# Roadmap

What's planned for Pilot Stats, roughly in order. Released work is in the [changelog](CHANGELOG.md).

## Next

1. **Mining from Gamelogs.** Read the mining lines of uploaded and scanned Gamelogs (ore, units and m³ per cycle), so a session shows its yield and m³ per hour next to the ledger totals. It waits for a sample Gamelog from a mining session to build the parser against.

Requests and ideas go in [issues](https://github.com/Thrainkrilleve/PilotStats/issues).

## Released

**v0.4.1** breaks the mining leaderboard down by ore type (the ores each pilot mined, and an Ores view ranking ore types) and prices a newly mined ore right after the pull. Details are in the [changelog](CHANGELOG.md).

**v0.4.0** adds Mining: a mining leaderboard and My Mining from each pilot's EVE mining ledger, with estimated ISK. Details are in the [changelog](CHANGELOG.md).

**AA Desktop.** The desktop app and `aa-desktop-bridge` 0.2.0 are out, with the bridge on PyPI. Pilot Stats 0.3.1 has everything they use: background Gamelog uploads and the JSON for the leaderboard, dashboard, My Stats, sessions, compare, events and fleets. Setup is in the README's [AA Desktop](README.md#aa-desktop) section.

**v0.3.1** adds a weekly weapon trend to My Stats, a fleet history with totals by corporation and alliance, the JSON routes AA Desktop uses to render Pilot Stats itself, and a Status warning when zKill tracks nothing. Details are in the [changelog](CHANGELOG.md).

**v0.3.0** adds a per-weapon breakdown (with re-reading of older sessions), comparing sessions side by side, a battle report for tracked fleets, and, for admins, a Status page with `pilotstats_status`, task run tracking and optional session retention. Details are in the [changelog](CHANGELOG.md).

**v0.2.0** shipped everything from the previous roadmap: ISK per hour (with the ESS share), the damage-over-time chart, My Stats, activity types, corporation and alliance totals with CSV export, MariaDB in CI, leaderboard caching, and the AA Desktop upload endpoint. Details are in the [changelog](CHANGELOG.md).
