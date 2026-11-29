# Ops log

Append-only, git-tracked record of changes to a **live DataQ deployment** that someone will
later ask "was this deliberate?" about: credential rotations and service start, stop or roll.

Each entry: the UTC timestamp, who, the action, the services or credentials it touched, and
the expected state afterwards. For a rotation, list **every** secret-store key written from
the credential and its new expiry. Never record a secret value, only identifiers and dates.

The project's own test estate was retired on 2026-10-03; its log is in git history before
2026-11-29.

## Entries

None yet.
