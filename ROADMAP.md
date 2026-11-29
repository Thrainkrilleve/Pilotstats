# Roadmap

What's planned for Pilot Stats, roughly in order. Released work is in the [changelog](CHANGELOG.md).

## Next

1. **AA Desktop release.** Pilot Stats now exposes the JSON the desktop app needs to render the leaderboard, dashboard, My Stats, sessions, compare, events and fleets itself (`desktop.pilotstats.read`), alongside the existing upload routes. What's left is on the AA Desktop side: its redesign, publishing `aa-desktop-bridge`, and the first release. The app can start using the characters route's `parse_version` to re-send logs an older parser read, the way the folder scanner does. The in-browser folder scanner on the Upload page stays for everyone else.

## Released

**v0.3.1** adds a weekly weapon trend to My Stats, a fleet history with totals by corporation and alliance, the JSON routes AA Desktop uses to render Pilot Stats itself, and a Status warning when zKill tracks nothing. Details are in the [changelog](CHANGELOG.md).

**v0.3.0** adds a per-weapon breakdown (with re-reading of older sessions), comparing sessions side by side, a battle report for tracked fleets, and, for admins, a Status page with `pilotstats_status`, task run tracking and optional session retention. Details are in the [changelog](CHANGELOG.md).

**v0.2.0** shipped everything from the previous roadmap: ISK per hour (with the ESS share), the damage-over-time chart, My Stats, activity types, corporation and alliance totals with CSV export, MariaDB in CI, leaderboard caching, and the AA Desktop upload endpoint. Details are in the [changelog](CHANGELOG.md).
