# Arkansas in Session data feed

This public repository publishes a read-only snapshot of legislation for the 2027 Arkansas regular session. The app is unofficial.

- [Verified session snapshot](https://joshuapdunlap.github.io/arkansas-in-session-feed/data/2027R.json)
- [Official bill records](https://arkleg.state.ar.us/Bills)
- [Official legislative export](https://webftp.blr.arkansas.gov/?folder=SessionInformation)

The GitHub Actions workflow runs daily at 6:17 p.m. America/Chicago. It reads the official export for discovery, verifies each measure against its official ArkLeg record, and publishes the snapshot after a successful refresh. If a source request fails, the previous verified snapshot stays available.

The feed contains public legislative records and their official source links. The refresh needs no user data or account credentials from app users.
