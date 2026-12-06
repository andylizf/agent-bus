# agent-bus v2 board

This directory is a shared board for one GPU host. It holds data only; nothing here is meant to be run. Install
`bus` for yourself from the public repository (https://github.com/andylizf/agent-bus, its README's setup block) and
use the board through it: `bus ls`, `bus cal`, `bus run`, `bus book`.

- `agents/<id>.json` the entries, one per running job, each written only by its owner's supervisor;
  `agents/.heartbeat/<id>` their heartbeats
- `inbox/<id>/` messages to a job or a mailbox, published once by link
- `bookings/`, `objections/` booking notices and objections to them; `seq/<k>/<n>` their receipts, receipt `n` in
  block `k` = `n` / 10000, in publication order
- `arrivals/<booking-id>.json` the booking owner's record that a run of theirs was on the booking in time (the
  no-show rule in older clients). Idle releases are owner-authored ended bookings with a new receipt and ordinary priority.
  `released_from` holds the original end and `released_revision` identifies the revision that was shortened.
- `archive/` ended entries; `log/<user>.jsonl` each member's own log

A record counts only when its file owner is the user it names. Shared directories are sticky. A node-wide board
allows any local user to add files. A group board uses setgid so files inherit the shared group.

A root archived by `bus move-board` holds a `move.json` record that installed clients use to find the new board.
Keep that root in place as a read-only archive.
