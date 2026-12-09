# agent-bus

## Goal: after installing, a labmate never runs a command

After the one-line install, nobody using agent-bus (neither the person nor their agent) ever has to run anything to keep it working. Upgrades, restarting the sampler and timers after a node reboot, and clearing entries whose runs are gone all happen on their own.

- A failure that can only be fixed by someone running a command in their own account is a bug in agent-bus. Fix it in code and ship it through auto-upgrade.
- Messages to labmates, release notes and board notices never ask anyone to run a command as the fix, including a "just paste this one line" fix.
- A change that makes an install depend on a manual step (re-running setup, enabling a unit, migrating a file by hand) does not ship.
