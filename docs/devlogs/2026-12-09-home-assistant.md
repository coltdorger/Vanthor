# Devlog 2026-12-09: the home assistant spec (v0.9 plan)

**Agent:** Claude Code. **Docs only, no code.**

## What happened

The founder described how he wants VANTHOR at home: walk in, "Hey Vanthor, I'm home, House
Mood", a spoken debrief of calendar, Canvas, Asana and nutrition, protein left, trivia, a bedtime
sequence (blinds, lamps, TV off), and Forge status or any dashboard on any screen, with a
microphone and speaker in every room and a British voice. He asked for it as a spec in the plan.

Written as [ADR-0025](../decisions/0025-v09-plan-home-assistant.md), the v0.9 plan:

- Three brains and a backup: a local open-weight front desk (gemma4:e4b, thinking off), Ergo for
  deep work, Claude Code for Forge coding (sandbox only), DeepSeek V4.1 Flash as backup.
- Lane-first routing, from the mini brain test (20/20 routed on every model, against 14 to 16
  of 20 with one tool-only call). This reverses ADR-0024 section 6.6 point 4.
- Spoken confirmations built from tool results, because small models overclaim.
- Routines as files, a pre-built debrief, Home Assistant as the device hub, LAN-only dashboards.
- A build order in 9 phases (0 to 8) and a list of everything that needs the founder's yes.

## Next

The founder reviews ADR-0025 and its 13 decisions. Phase 0 is v0.8 slice 4 (PR #113).
