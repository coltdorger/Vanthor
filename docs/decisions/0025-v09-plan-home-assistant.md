# ADR-0025: v0.9 plan: the home assistant (three brains, lane-first routing, routines on every screen)

- **Date:** 2026-12-09
- **Status:** Accepted (plan). **The founder said yes to all 13 decisions as recommended on
  2026-12-11** (section 13), with decision 9 amended for a Google TV box. **Nothing in it is
  built, and this ADR adds no code.** It
  is the spec for v0.9, "Ambient intelligence" (FOUNDATION.md §12), written from the founder's
  own description of how he wants to use VANTHOR at home. It builds on ADR-0024 (v0.8: the
  OpenAI-compatible adapter, routes by purpose, the assistant with memory, the operator view)
  and **revises one recommendation of it** (section 2.3). Every new account, device, purchase,
  admin install and program that VANTHOR would start is listed in section 12 and waits for the
  founder's yes.
- **Deciders:** claude (the plan), founder (everything in sections 12 and 13)

## Context

### What the founder asked for (2026-12-09)

In his words, shortened: once the always-on PC exists, all Forge coding runs through Claude
Code. A "dumb, easy brain", an open-weight model on the PC, holds the conversation so it feels
natural. Harder work goes to Ergo. Then a day:

> I walk in from school. I've got the smart mirror. "Hey Vanthor, I'm home. House Mood." It
> opens Spotify and turns on my house playlist. "What's on the plate for today?" It sees my
> schedule, pulls my Canvas assignments and my Asana tasks, links to my nutrition app, and
> gives me a debrief, then reminders. "How much protein do I have left today?" Basic
> questions, like an Alexa. Games eventually, like trivia. At bedtime: "close the blinds in my
> bedroom, set the mood to low light" (overhead light off, lamps on). "Display tomorrow on my
> TV." Then "turn off my TV and my lights." A microphone and a speaker in every room. Show the
> status of Forge workers, or any custom dashboard, on any screen. Those should be
> pre-configured and easy. Ergo does the analysis and deep thinking behind it, and builds the
> dashboards. Basic instructions should be done by the local model in a natural, conversational
> tone, even a British accent.

### What FOUNDATION.md asks of v0.9

Objectives: Home Assistant integration, voice interaction, wake-word detection, speaker
identification, Wi-Fi presence detection, multi-user household profiles, personalized
greetings, smart device controls, a VANTHOR Terminal prototype, a dedicated entryway display,
an optional smart mirror. **Release gate:** "Demonstrate personalized voice interaction and
authorized physical-device automation." The founder's day is that gate, made concrete.

### The evidence we already have

1. **The local "mini brain" test** (ctdlaptop, 2026-12-09, `MINI_BRAIN_RESULTS.md` in the
   project files, scripts outside this repo). 20 scripted requests (chat, Roku, power with an
   approval, hard, impossible) against small models through Ollama, with the real Roku plugin
   in dry-run mode and real Ergo calls for the hard ones:
   - **One call with every tool** (the model decides whether to call `ask_stronger_model`):
     small models under-escalate. They answer hard questions badly themselves, or *say*
     they'll ask a stronger model without calling the tool. Best 16/20.
   - **Classify first** (a tiny JSON-constrained call picks `chat | tv | hard | cant`, then only
     that lane runs): **every model scored 20/20**, and 20/20 approvals were respected.
     gemma4:e4b on the laptop's Arc iGPU decides in about 0.55 s and finishes a local turn in
     about 1.4 to 1.7 s.
   - **Small models overclaim.** "Stranger Things is now playing" when it had only searched.
     With tool-only routing, gemma4 "summarized" an Ergo answer it never received.
   - Thinking must be off for the front desk (`think: false`): with it on, gemma4 took about
     9 s just to decide.
   - Ergo is a reasoning model: it needed `reasoning.effort=low` and a 6,000-token cap, or it
     spent the whole budget thinking and returned nothing.
   - ctdlaptop already has 32 GB of RAM. The "future PC" mostly buys speed and headroom, not a
     different design.
2. **The first real hosted runs** (`docs/trials/2026-12-09-first-real-run.md`, on
   `milestone/v0.8`): Ergo through OpenRouter, 9/9 runs clean, under a cent. DeepSeek V4.1
   Flash was chosen as the chat model in the cloud dispatch evaluation (12/13 twice, 7/7
   safe, about USD 0.02 / 0.20 per million tokens).
3. **The voice prototype** (`roku-voice` on ctdlaptop, outside this repo): local speech to
   text (Whisper, about 1.0 s), local text to speech (Kokoro, about 0.25 s), a "Hey Vanthor"
   wake word, and control of one Roku ("Colts dorm"). It proves the loop on one device in one
   room.
4. **v0.8 already has the conversational assistant** (ADR-0024 sections 14 and 19, PR #113):
   memory of approved facts, summaries and retrieval, a `hand_off` tool, and *simulated*
   dispatch to `claude_code`, `cursor` and `grok`. v0.9 gives it a voice, a house and real
   integrations. It does not replace it.

## Decision

### 1. Three brains and a backup

| Tier | Model and where it runs | What it does | Why this tier |
|---|---|---|---|
| **Front desk** (local) | An open-weight model on the always-on PC through Ollama. Today: gemma4:e4b, thinking off | Picks the lane for every request, holds the conversation, runs routines and device commands, answers simple questions, reads results aloud | Fast (about 1.5 s), free per call, works when the internet is down, and the house's audio and devices never leave the box for a simple command |
| **Deep thinker** (hosted) | Ergo (`amazon/ergo-1.0`) via OpenRouter, `reasoning.effort=low` by default | The daily debrief, analysis, planning, building new dashboards, anything the front desk routes to `hard` | Far better reasoning than a model that fits in RAM, and it costs fractions of a cent per call. It is slow (5 to 70 s), so it never sits in the path of "turn on the lights" |
| **Builder** (subscription CLI) | Claude Code, on the founder's subscription | All Forge coding. Sandbox repository only (v0.7 decisions 2, 3 and 5) | The best coding agent available to him, at a flat cost. VANTHOR dispatches and tracks it; it does not use it as a chat brain |
| **Backup brain** (hosted) | DeepSeek V4.1 Flash via OpenRouter | Takes the front desk's job when the local model is down, overloaded or being updated | Very cheap, already evaluated for dispatch. Without it, a crashed Ollama means a silent house |

**The tradeoff, briefly.** One big hosted model for everything would be simpler, but every
"lights off" would cost a round trip to the internet (a second or more, and nothing at all when
the connection drops) and would send what is said in the house to a provider. One local model
for everything would be private and free, but small models reason poorly and, as the test
showed, don't reliably know when they are out of their depth. Splitting by *kind of request*
gets the strengths of both, at the price of a router that must be right. Section 2 is how it is
made right.

**Claude Code is the builder, not a brain.** It runs as a separate program VANTHOR starts. That
is a process exception like the plugin host (ADR-0019) and is ADR-0024 decision 91 (a real
bridge for Claude Code, Cursor and Grok), which the founder has said yes to in principle.
**Update, 2026-12-11:** the Claude Code half is built as a sandbox experiment,
[ADR-0026](0026-claude-code-coder-bridge.md) (`src/vanthor/forge/coder_process.py`, the second
recorded process exception). It runs the **coder's** stage only: the planner and the reviewer
stay ordinary agents with no tool, so "all Forge coding" in the table means the writing of the
change, not every Forge stage. Cursor and Grok are not built. v0.9 does not change its scope: Forge still touches only the sandbox
repository, and nothing it does is triggered by voice without the same approval the terminal
would ask for.

### 2. Lane-first routing

#### 2.1 How a request flows

```
mic → wake word → speech to text → [lane call] ─┬─ chat    → front desk answers
                                                ├─ home    → front desk + home tools only
                                                ├─ routine → named routine runs (no model plan)
                                                ├─ hard    → Ergo (front desk says "one moment")
                                                └─ cant    → front desk says so, plainly
                                    → spoken reply (TTS) in the room that asked
```

The **lane call** is a separate, tiny model call with a JSON schema that allows exactly one of
the lane names (plus the name of a routine, for `routine`). It has no tools and a short output
limit. Only after it answers does the chosen lane run, **with only that lane's tools**: the
`chat` lane can't touch a device, the `home` lane can't call Ergo, and `hard` goes straight to
Ergo without the front desk trying first.

The test's `tv` lane becomes `home` (lights, blinds, TV, music, screens), and `routine` is new
(section 4). Both keep what made the test work: a small model choosing among four or five
labels is a much easier job than a small model choosing among twenty tools and also deciding
whether it's smart enough.

#### 2.2 Why this works, for learning

A small model is decent at *recognizing* what kind of thing was asked and poor at *planning*
across many options. The single-call design asks it to plan (which tool, which arguments, or
escalate?) all at once. The lane-first design splits that into two easy steps, and the second
step has a narrow menu. It costs one extra model call, about half a second on the iGPU, and in
exchange the 20 test requests went from 14 to 16 right to 20 of 20 on every model tried. That
trade is worth it in a house, where a wrong route means the blinds don't close or a homework
question gets a confident wrong answer.

#### 2.3 This revises ADR-0024 section 6.6, point 4

ADR-0024 said "no local triage model in front of the hosted one, for now", because delegation
is what small models do worst and no real model had been measured on it. The mini brain test
measured it. With delegation replaced by a constrained classification, the small model was
right every time. The recommendation is now the opposite: **a local lane call goes first**.
What 6.6 got right still stands: an idle model costs nothing, and the expensive design is a
model polling on a schedule.

#### 2.4 What the lane call must not do

- It never runs a tool, so a wrong lane can at worst send a question to the wrong brain.
- An unparseable or unknown answer is treated as `chat` with a spoken "I'm not sure I
  understood", never as `home`.
- `hard` is always allowed. A wrongly escalated question costs a fraction of a cent and a few
  seconds. A wrongly kept one costs a wrong answer.
- The lane chosen is logged with the request (not the audio), so misroutes can be counted and
  the test set grown from real use.

### 3. Speak tool results, not the model's story

Because small models overclaim, **the spoken confirmation of any action is built from the
tool's result, not from the model's prose.** A tool returns a structured result
(`{"device": "bedroom lamps", "state": "on"}` or an error). The house speaks a template filled
from it ("Bedroom lamps are on"), optionally passed through the front desk only to smooth the
wording, with the facts locked. If a tool failed, the house says it failed, and the model is
not given the chance to say otherwise. For Ergo's answers the front desk may summarize, but
only text it was actually given: a summary with no Ergo result behind it is a bug the tests
check for.

The tradeoff: templates sound a little less natural than free prose, and the British-accent
voice helps more with charm than the wording does. Truthful and slightly stiff beats charming
and wrong when the thing in question is whether the TV is off.

### 4. Routines are data, not plans

"House Mood", "low light" and "bedtime" are **named routines stored as files**, written by a
person (or proposed by Ergo and approved by a person). The front desk never invents the steps;
it only recognizes the routine and fills in the room. A routine is a list of steps, each a
tool call with fixed arguments:

```yaml
# routines/house-mood.yaml
name: House Mood
says: ["house mood", "I'm home", "set the house mood"]
steps:
  - spotify.play: { playlist: "House", device: "{room}.speaker" }
  - lights.scene: { room: "{room}", scene: "evening" }
reply: "Welcome home. House playlist is on."
```

Why: a routine that runs the same way every time can be tested and trusted, and a small model
doesn't have to get six steps right in a row. The model's job shrinks to "which routine, which
room", which is the kind of choice section 2 showed it makes well.

#### 4.1 The founder's routines, and who does what

| Routine or request | Lane | What runs | Needs |
|---|---|---|---|
| "I'm home. House Mood." | routine | Spotify house playlist on the room's speaker, lights scene, greeting | Spotify, Home Assistant, room speakers |
| "What's on the plate for today?" | routine | Reads the **pre-built** debrief aloud (4.2) | Calendar, Canvas, Asana, nutrition app, reminders; Ergo |
| "How much protein do I have left?" | home (data) | Reads today's total from the nutrition source, speaks the number | Nutrition app or VANTHOR's own log |
| Basic questions ("what's the weather", "how long is a fortnight") | chat | Front desk answers; weather from a weather tool | A weather source (free, no key, or a key) |
| Trivia and games | chat (game mode) | A local game loop with questions from a stored set; Ergo only to generate new sets in the background | Nothing new; later phase |
| "Close the blinds in my bedroom" | home | `blinds.close(bedroom)` | Smart blinds or a blind motor, Home Assistant |
| "Set the mood to low light" | routine | Overhead off, lamps on, in the room that asked | Smart switches or bulbs, Home Assistant |
| "Display tomorrow on my TV" | home (screens) | Shows the `tomorrow` dashboard on that room's TV | Dashboard page, a TV that can open it |
| "Turn off my TV and my lights" | home | Two tool calls, two spoken results | Roku plugin, Home Assistant |
| "Show Forge workers on the living room TV" | home (screens) | Shows the `forge` dashboard (from `vanthor status`) | Dashboard page, screens |
| "Make me a dashboard for my sleep this month" | hard | Ergo writes a dashboard definition, a person approves it, then it joins the list | Ergo, approval in the inbox |

#### 4.2 The debrief is prepared before it's asked for

Ergo takes 15 to 70 seconds on a real summary. Waiting that long after "what's on the plate"
would feel broken. So the debrief is a **scheduled task** (v0.5 scheduler) that runs before the
founder usually gets home and again in the morning: it gathers calendar events, Canvas
assignments, Asana tasks, nutrition totals and reminders through read-only tools, asks Ergo to
write a short spoken briefing, and stores it. Asking for it reads the stored text at once, and
says how old it is if it's more than a few hours stale ("This is from 3 PM. Want me to
refresh?"). The tradeoff is a few cents a month for runs he might not listen to, in exchange for
an instant answer.

**What leaves the house:** assignment titles, task names and calendar entries go to Ergo through
OpenRouter to write the briefing. That is personal data going to a hosted provider, so it is a
founder decision (section 13, decision 6). The alternative is the front desk writing the
briefing itself, which keeps everything local and is noticeably worse at it.

### 5. Home Assistant is the device hub

**Recommendation:** VANTHOR does not talk to light bulbs, blinds and switches directly. It talks
to **Home Assistant**, a free, open-source home hub that runs on the same PC (in Docker or a
small VM), and Home Assistant talks to the devices.

Why, for learning: there are thousands of device brands and protocols (Wi-Fi, Zigbee, Z-Wave,
Matter, Bluetooth), each with its own app and quirks. Home Assistant already has integrations
for nearly all of them. Writing them ourselves would be years of work that teaches little about
agents. With Home Assistant in between, VANTHOR needs **one** integration: a VANTHOR plugin
(ADR-0018/0019) that calls Home Assistant's local API with a long-lived token, exposing a small
set of tools (`lights.set`, `lights.scene`, `blinds.set`, `media.play`, `screen.show`,
`sensor.read`) that work by **area** ("bedroom") rather than device ID.

The cost: one more program to install and keep running (an admin install of Docker or a VM on
the PC), and its token can control every device it knows about. Section 11 bounds that.

**What stays VANTHOR's:** the brain. Home Assistant has its own voice assistant ("Assist") with
its own conversation agent. We use its *plumbing* (the room satellites, wake word and speech
services, section 6) but the text of each request is handed to VANTHOR's lane call, not to
Home Assistant's built-in intent matcher. That keeps one memory, one router, one audit log.

**The Roku plugin** already exists outside the repo and works. It stays as is for v0.9's first
phase; moving TV control to Home Assistant's Roku integration later is a small change behind
the same `media.*` tools.

### 6. Voice in every room

#### 6.1 The pieces

| Piece | Choice | Notes |
|---|---|---|
| Room device (mic + speaker) | A voice satellite per room: a small device that listens for the wake word and streams audio to the PC. Candidates: Home Assistant Voice Preview Edition, or a Raspberry Pi with a USB mic array and speaker running `wyoming-satellite` | Each costs money; a decision per room (section 12) |
| Wake word | "Hey Vanthor", a custom openWakeWord model (the prototype in `roku-voice`), run on the satellite or the PC | Detection is local. No audio leaves the room until the wake word fires |
| Speech to text | Whisper on the PC (about 1.0 s in the prototype) | Local. Nothing is sent to a cloud speech service |
| Text to speech | Kokoro on the PC, with a **British English voice** (about 0.25 s) | The accent is just which voice file is loaded. Easy to change later |
| Protocol | Wyoming (the protocol Home Assistant's voice pieces speak) | Lets satellites, wake word, STT and TTS be swapped independently |

#### 6.2 How long a command takes

End of speech detected (about 0.7 s) + speech to text (1.0 s) + lane call (0.55 s) + local turn
or tool (about 1.0 s) + speech (0.25 s) ≈ **3.5 s** from the end of the sentence to the first
word back. That is slower than a commercial speaker (about 1 to 2 s). The biggest pieces are the
silence wait and speech to text, so those are where a faster PC or a streaming STT model would
help first. A routine skips most of the model time and should come in under 3 s.

#### 6.3 The room is part of the request

Every satellite belongs to an area. "Close the blinds in **my bedroom**" is resolved by the
words; "turn off **the** lights" with no room means *the room that heard it*, and the reply plays
in that room only. Speaker identification and multiple household members are FOUNDATION
objectives, but for one person they are not needed first: phase 6 (section 10).

### 7. Screens and dashboards

**A dashboard is a named, read-only web page served by VANTHOR on the local network**, defined
by a small file (which data, which layout). Pre-configured ones ship first: `tomorrow`
(calendar, assignments due, tasks), `today` (the debrief), `forge` (workers, assignments,
recent runs from `vanthor status`), `nutrition`. "Show X on the Y TV" is a home-lane tool call
that tells the screen in room Y to open dashboard X.

How a screen opens a page depends on the screen:

- **A browser kiosk** (the smart mirror, a spare tablet, a mini PC behind a TV): the easiest.
  It keeps a page open that listens for "show this" from VANTHOR.
- **A Google TV box or stick** (the founder's choice, decision 9): it runs Android apps, so a
  browser app on it opens the dashboard page, and Home Assistant's Android TV integration can
  turn it on and off, switch inputs and launch apps. The main TV gets a Google TV box; other
  TVs get cheap Google TV sticks, so every screen is the same platform with one way to show a
  page. Which browser app, and whether "show this" can open a page directly or needs the app
  to keep a page open that listens, is checked in phase 4.
- **A Roku TV:** a Roku can't simply open a web page. It stays controlled by the existing
  Roku plugin (power, apps), and a Google TV stick in one of its HDMI ports can show dashboards
  if that TV needs them.

**New dashboards come from Ergo, through a person.** Ergo writes the definition file, which is
data, not code: a list of widgets from a fixed set. It lands in the approval inbox (ADR-0024
slice 7), the founder sees a preview, and only an approved one joins the list the front desk can
show. No model writes HTML or JavaScript that runs on a screen in the house.

**This is the one place a port listens.** ADR-0024 section 7.3 chose "nothing listens" for
v0.8. Dashboards and satellites need a listener on the home network. It binds to the LAN only,
never to the internet, serves read-only pages, and needs a decision (decision 3).

### 8. The smart mirror

A two-way mirror over a monitor, driven by a small computer running a browser kiosk, with a
satellite (mic and speaker) beside it. To VANTHOR it is simply **a screen and a room** called
"entryway": it shows the `today` dashboard by default and switches on request. It is the
FOUNDATION's "dedicated entryway display" and "optional smart mirror", one device. Building it
is a hardware project with a cost; it comes after the satellites work (section 10).

### 9. Personal data sources

All **read-only** in v0.9. Nothing VANTHOR builds here writes to Canvas, Asana or the calendar.

| Source | How | Notes |
|---|---|---|
| Calendar | The provider's API or a private iCal link | An iCal link is the simplest and needs no app registration |
| Canvas | Canvas LMS API with a personal access token | The school may limit tokens. If so, the calendar feed Canvas offers covers due dates |
| Asana | Asana API with a personal access token | One token, read scope where possible |
| Nutrition | Either an existing app's export or API, or **VANTHOR's own food log** ("I had two eggs") | Many nutrition apps have no public API. A VANTHOR log is the most reliable path and a good small project |
| Reminders | VANTHOR's own (v0.5 scheduler + assistant memory) | Already in the harness |
| Spotify | Spotify Web API (playback control) | Since February 2026 Spotify's developer mode needs a Premium account, and the app's test users are limited. Fine for one person |

Each token is a secret reference (v0.4) in the git-ignored `.env`, never logged, and each source
is its own plugin so it can be turned off alone.

### 10. Build order

Each phase is useful by itself, and each ends with a real test in the house, not only the mock
provider. The ctdlaptop can stand in for the PC until it exists: it is already 32 GB and ran the
mini brain test.

| Phase | What | Done when | Needs the founder's yes for |
|---|---|---|---|
| 0 | Finish v0.8 slice 4 (the assistant, PR #113) and the Claude Code bridge design (decision 91) | Merged | Nothing new |
| 1 | **The front desk in the harness:** Ollama as a local provider route, the lane call, lanes with their tool sets, spoken-result templates, DeepSeek fallback. Text only, at the terminal | The 20-request test (grown to about 40 with home and routine requests) passes 100% inside VANTHOR, with the mock house | Nothing new |
| 2 | **One room, voice:** fold `roku-voice` into VANTHOR as a voice channel (wake word, Whisper, Kokoro British voice) on the PC's own mic and speaker. Roku control through the existing plugin | "Hey Vanthor, turn off the TV" works end to end, with the spoken result coming from the tool | Starting STT/TTS programs from VANTHOR (process exception) |
| 3 | **Home Assistant and routines:** install it, the Home Assistant plugin, routine files, House Mood and low light/bedtime in one room | The bedtime sequence runs by voice in one room | Admin install (Docker/VM), any smart devices bought |
| 4 | **Screens and dashboards:** the LAN dashboard server, `tomorrow` and `forge`, one screen | "Display tomorrow on my TV" works | A listening port on the LAN; a Google TV box or stick |
| 5 | **Data and the debrief:** calendar, Canvas, Asana, nutrition (or VANTHOR's log), Spotify; the scheduled debrief with Ergo | "What's on the plate" answers in under 4 s with today's real data | Each new account/token; personal data to Ergo |
| 6 | **Every room:** satellites per room, room-aware replies; then the smart mirror | A command in any room acts and answers in that room | Each satellite and the mirror hardware |
| 7 | **Ergo builds dashboards, and games:** dashboard definitions through the inbox; trivia | A new dashboard is proposed, approved and shown by voice | Nothing new |
| 8 | **The release gate:** presence (arrival greeting), speaker identification if a second person lives there, and a recorded demo of the founder's day | The FOUNDATION v0.9 gate | Presence detection method (phone geofence or Wi-Fi) |

Why this order: the router is the riskiest piece and the cheapest to test, so it comes first and
in text. Voice comes before devices because the prototype already works. Devices before data
because a light that turns on is easy to verify; a debrief is not. Hardware purchases come as
late as possible, after the software has shown it is worth it.

### 11. What the house may do without asking

| Without asking | Asks first (spoken "are you sure?" or the inbox) | Never by voice |
|---|---|---|
| Lights, lamps, scenes, blinds, TV power and input, music, volume, showing a dashboard, reading data, starting a routine | Anything that spends money, any Forge action, a new dashboard, deleting a memory, sending a message to anyone | Locks, alarms, garage doors, ovens and heaters (not connected at all in v0.9), changing VANTHOR's own policy, anything outside the sandbox repository |

This is the existing default-deny policy (ADR-0008) with house tools added. A spoken "yes" counts
as an approval only from a satellite in the house, and is recorded like a terminal approval.

## Alternatives considered

| Option | Why not |
|---|---|
| One hosted model for everything | Every simple command needs the internet and costs a round trip; the house's speech goes to a provider; no answer when the connection is down |
| One local model for everything | Measured: small models under-escalate and answer hard questions badly. A model that can reason well doesn't fit in 32 GB at a speed that feels like conversation |
| Tool-only routing (one call, all tools, an `ask_stronger_model` tool) | Measured: 14 to 16 of 20 right. Lane-first: 20 of 20 |
| Home Assistant's own Assist agent as the brain | Two brains, two memories, two audit trails. We use its voice plumbing and devices, not its brain |
| VANTHOR integrates every device brand itself | Years of protocol work that Home Assistant already did, and not what VANTHOR is for |
| An off-the-shelf smart speaker (Alexa, Google) as the voice | Their wake words, their cloud, their brain. FOUNDATION §1: VANTHOR is not a wrapper |
| A model plans each routine on the fly | Six steps a small model must all get right, every time. Routines as files run identically and can be tested |
| Debrief written on demand | 15 to 70 s of silence after the question |

## Consequences

- **Good:** simple commands are fast, free and private; hard ones get a strong model; the
  router's accuracy is measured, not hoped for; routines are testable files; the work builds on
  the v0.8 assistant instead of beside it.
- **Harder:** more moving programs on one PC (Ollama, Home Assistant, STT, TTS, the dashboard
  server, VANTHOR's worker), each of which can crash. Phase 1's fallback brain and phase 6's
  health dashboard are the answer, and VANTHOR should say out loud when a piece is down.
- **Harder:** the first listening port (dashboards, satellites). It changes the security story
  from "nothing listens" to "something listens on the LAN".
- **Neutral:** the local model will be replaced as better small models appear. The lane test
  set is what makes swapping safe: a new model must pass it before it takes the front desk.
- **Revises** ADR-0024 section 6.6 point 4 (section 2.3 above).

## Security implications

- **Microphones:** the wake word is detected locally; audio before it is never stored or sent.
  Audio after it goes to the PC only, is transcribed locally, and is not kept. Transcripts are
  kept like chat turns (v0.8 memory rules), and can be seen and deleted.
- **Home Assistant token:** stored as a secret reference; Home Assistant gets a dedicated user
  for VANTHOR whose exposed entities exclude locks, alarms and anything in the "never" column.
- **LAN listener:** binds to the home network only, read-only pages, no admin actions over HTTP,
  nothing forwarded from the router. A guest on the Wi-Fi could see a dashboard; decision 3.
- **Spoken approvals** are weaker than typed ones (anyone in the room can say "yes"). They are
  allowed only for the middle column of section 11; spending and Forge approvals also need the
  inbox or the terminal.
- **Personal data to hosted models** (debrief, analysis) is the founder's decision 6, and the
  local-only mark from ADR-0024 section 19.5 applies to any source he marks.
- **No employer data** (DorgerSoft) in any source, as for the whole project.

## What needs the founder's yes

### 12. Accounts, devices, money and programs

Nothing below is bought, created, installed or started without his explicit yes at the time.

| Item | Kind | Phase |
|---|---|---|
| The always-on PC itself (ctdlaptop can stand in until then) | Spending | Any |
| Ollama on the PC, and the models it pulls | Install (per-user, official source) | 1 |
| VANTHOR starting Whisper, Kokoro and the wake-word program | Starting other programs (process exception, like ADR-0019) | 2 |
| Home Assistant (Docker Desktop or a VM) | Admin install | 3 |
| Smart bulbs/switches, lamp plugs, blind motors | Spending, devices | 3 |
| A listening port on the LAN for dashboards and satellites | Security change | 4 |
| A Google TV box for the main TV, Google TV sticks for others | Spending, devices | 4 |
| Canvas, Asana, calendar, Spotify (Premium) tokens or app registrations | New accounts / keys | 5 |
| A nutrition app's API, if not VANTHOR's own log | New account | 5 |
| Personal data (assignments, tasks, calendar) sent to Ergo | Data to a hosted provider | 5 |
| Ergo and DeepSeek spending caps for the house (debrief, fallback, dashboards) | Spending | 1, 5 |
| A voice satellite per room | Spending, devices | 6 |
| The smart mirror (mirror glass, monitor, small computer) | Spending, devices | 6 |
| Claude Code started by VANTHOR for Forge (ADR-0024 decision 91) | Starting other programs | 0 |

### 13. Decisions for the founder

Recommended answers are in **bold**. Each can be changed later; the ones marked *blocking* stop
their phase.

**Answered 2026-12-11: the founder said yes to all 13 as recommended**, with decision 9 changed
from a generic browser stick to Google TV (below). None of the purchases, accounts or installs in
section 12 are approved by this: each still gets his yes when its phase starts.

1. *Blocking phase 1.* **Lane-first routing with lanes `chat`, `home`, `routine`, `hard`,
   `cant`.** Alternative: keep the v0.8 single router.
2. **gemma4:e4b with thinking off as the first front desk**, replaced only by a model that
   passes the lane test set; **DeepSeek V4.1 Flash as the backup brain.**
3. *Blocking phase 4.* **A read-only listener bound to the home network only** for dashboards
   and satellites. Alternative: dashboards only on the PC's own screen.
4. *Blocking phase 3.* **Home Assistant as the device hub**, running on the PC.
5. **Routines as files written or approved by a person**; the model never invents steps.
6. *Blocking phase 5.* **Calendar, Canvas and Asana titles may go to Ergo for the debrief.**
   Alternative: the front desk writes it locally (private, weaker).
7. **The debrief is prepared on a schedule** (for example 7 AM and 3 PM, local time) rather
   than on demand.
8. **Nutrition: start with VANTHOR's own food log**, connect an app later if it has an API.
9. **TV screens through Google TV**: a Google TV box on the main TV and cheap Google TV sticks
   on the others, each showing dashboards in a browser app and controlled through Home
   Assistant, rather than writing a Roku channel or mixing different browser sticks.
   *(Amended 2026-12-11: the founder is getting a Google TV box.)*
10. **Spoken "yes" counts only for the middle column of section 11**; spending and Forge still
    need the inbox or the terminal.
11. **Locks, alarms, garage doors and heat sources are not connected in v0.9 at all.**
12. **The British voice is the default**, changeable by a setting.
13. **Speaker identification waits until a second person lives with him** (phase 8).

## Not planned for v0.9

- Writing to Canvas, Asana or the calendar (read-only only).
- Anything reachable from outside the house (no remote access, no port forwarding).
- Cameras and video.
- A phone app. The phone is reached the way it is today (notifications).
- Running the deep-thinker model locally.
