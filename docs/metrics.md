# Metric definitions

## 1. Unique local commits

- Scan the top-level Git roots detected under the user's home folder.
- Re-detect those roots for each daily report so new locations are included.
- Skip hidden folders, `Library`, `.Trash`, dependency folders, caches, and build output. `CORRAL_PRODUCTIVITY_CODE_ROOT` bypasses detection when explicitly set.
- Deduplicate primary checkouts and linked worktrees by their shared Git common directory.
- Read creation events from all reflogs within the requested date range.
- Include every commit whose creation (commit, merge, cherry-pick, or rebase) is recorded in a local reflog. Reflogs only record actions performed on this machine, so no email or identity matching is needed and identity changes never affect history.
- Do not count fast-forward merges: they move a ref onto a commit created elsewhere. Only merges that create a merge commit locally count.
- Count each commit hash once, even if several worktrees or refs contain it.
- Do not count pushes, fetched upstream commits, or branch movements by themselves.

## 2. Active agent sessions

- Count a session on every local Mac calendar day where its native registry records activity.
- Do not count a session file that has no real turn. A real turn is an instruction-bearing message or a `session_init` entry. Empty drafts do not count.
- Include GUI, CLI, headless, resumed, parent, subagent, delegated, and automated sessions.
- Exception: Hermes cron job runs and Cloudroom `provider-maintenance-workspace` health checks do not count. They are scheduled scripts or background probes, not agent work.
- Cloudroom cloud threads (`execution_target='cloud'` or remote registered hosts in `~/.gui-cloudroom/cloudroom.db`) count under their underlying harness using native session IDs so teleported or synced sessions deduplicate with local native collectors.
- Each native child transcript is its own session, including OMP task files and advisor files. Do not fold them into the parent.
- Deduplicate with a private HMAC fingerprint of the harness plus native session identity. Genuine child sessions stay separate.
- After both the Mac and cloud collectors initialize, daily totals are the set union of fingerprints from both machines. Earlier days stay Mac-only.

## 3. Instruction-bearing prompts

- Count stored inputs with user, system, or developer roles when they contain an instruction.
- Include human prompts, automation, system setup, parent-agent delegation, and subagent instructions.
- Exclude assistant responses, tool results, empty messages, and duplicate storage copies.
- Fingerprint prompts with the harness, original native message identity, and normalized native timestamp. Copied fork history keeps those original identities and counts once. New child turns still count.
- Records without message IDs use the original session identity, native timestamp, role, and canonical instruction content inside the HMAC. If that provenance is missing, exclude the event and mark coverage partial.
- Counter-only stores keep the existing baseline rules. Deduplicate cumulative prompt ordinals within each native session. Never add replicated counters together.
- Never store prompt text in the aggregate database. Fingerprints never enter Discord or chart-rendering requests.

## 4. Human-message cloud adoption

- Count messages sent in BB and Cloudroom each Mac-local day, including retained history in archived or deleted threads. Pending drafts do not count until dispatched.
- Read `client/turn/requested` metadata with `initiator='user'`, no sender thread, and visible text or attachments. Exclude agent/system input, automation markers, retries, continuations, and provider echoes. Grouped input counts each visible message, not one provider turn.
- Cloud share is `100 × cloud human messages / (local + cloud human messages)`. Local is complementary. Days without known-location messages have no percentage. Today's preview is day-to-date; scheduled reports still end yesterday.
- Cloudroom's explicit cloud target takes precedence. Otherwise use the event's recorded environment host, falling back to the thread's environment only when the event has none. The app's own host is Local; other registered hosts are Cloud, including historical destroyed hosts. Missing placement remains unknown and is excluded, with counts in the local summary.
- Deduplicate by an HMAC of the native request ID and message index, across both apps and copied fork history. A copied event cannot establish location because forks rewrite environments. Known original locations stay fixed; unknown locations may be resolved later. Persisted counts survive deletion of native history.
- Store only day, location, source, and opaque fingerprint. SQL checks content presence without returning prompt text or attachments. Only aggregate percentages leave the Mac.
- Backfill from retained message events, never from open-thread samples. An unavailable expected source leaves a chart gap, not a misleading 0% or 100%. A never-measured absent app is optional. Local summaries retain source coverage and unknown-location counts.
- This is separate from the instruction-bearing prompt metric, which includes system and delegated input. Historical attribution cannot recover permanently deleted, never-observed messages or missing original environments.

## Legacy open-thread placement

- On every hourly Mac run, query official BB's machine/thread lists and read Cloudroom's `~/.gui-cloudroom/cloudroom.db` (falling back to legacy `bb.db`) in read-only mode. No AI agent runs the scan.
- Count visible, unarchived, undeleted threads across all projects, including idle and pending threads. This is not completed tasks, execution time, or daily unique sessions. Short-lived threads can fall between scans.
- **Local** matches each app's own `host-id`. **Cloud** includes Cloudroom's explicit `execution_target='cloud'` and other registered BB hosts, even disconnected ones. Another physical computer also counts as cloud in the chart. Never infer placement from names or model providers.
- Cloudroom's explicit target takes precedence over its absent BB environment. Missing or removed hosts on native threads are unknown; exclude them from the percentages and report their share separately.
- Store only aggregate counts and coverage, once per source per five-minute interval. Retries replace the same interval. Never retain thread/host IDs, names, prompts, or paths. Overlapping BB/Cloudroom profiles fail rather than count twice.
- Daily remote percentage is `100 × sum(remote counts) / sum(local + remote counts)` across paired, available observations on the Mac's local day. Local is complementary. Never mix successful readings from different intervals to fill a failed pair.
- An absent, never-measured app is not required. Once observed, a missing profile is unavailable, not zero. An unreadable or unsupported expected source excludes the pair from percentages. Empty fleets and unknown-only days have no percentage.
- Keep historical BB observations unchanged and label them **BB-only**. On the rollout day, use only scans from the new paired collector. No backfill from today's thread state.
- Legacy tables retain readable/absent counts per source and sampled slots. Sleeping Macs and failed scans leave gaps; there is no extrapolation. These diagnostics are no longer included in the daily report.
- Keep placement separate from native session totals to avoid counting app wrappers twice.

## Time window

- Daily boundaries use the Mac's automatically detected local timezone.
- The scheduled report covers the 90 days ending yesterday.
- Manual collection supports 1 to 366 days.

## Charts

- Commits use a daily line and area chart.
- Sessions and prompts use stacked daily bars. Bar height is the total; colored segments are harness contributions.
- The original three charts have a dashed least-squares trend: one straight line across the displayed window.
- Session and prompt trendlines use the combined daily total across all harnesses.
- Sessions and prompts: the title is yesterday's total, and the subtitle says whether the trend is up, down (by 10% or more from its start), or flat. Each harness has a fixed brand color, and the legend shows its share of the window. Harnesses under 1% of the window are left off the bars, but every total, label, and trend still counts them. The peak day and yesterday are labeled.
- Human-message adoption uses Local and Cloud lines on a fixed 0–100% axis, one point per week. Weeks are full 7-day blocks counted back from the report day, labeled by their last day. Each point pools that week's messages, so a quiet day cannot swing it. The title states the latest week's Cloud share. Unmeasured days are skipped; a week with none breaks the lines. Coverage details stay in the local summary. Legacy open-thread samples never feed this chart.
- Only the message-adoption chart adapts its window: up to 14 unique measured dates → last 14 days; 15–30 → last 30 days; more than 30 → last 90 days (2, 4, or 12 weekly points). Count dates with a known local/cloud message percentage within the requested report history, including 0% and 100%. Failed, empty, and unknown-only days do not qualify. A shorter explicit report window remains the upper limit.
- Charts are PNGs with a dark navy background, a top legend, and sparse date labels. Commits are 2048 × 1080; sessions, prompts, and message adoption are 3:2 (1620 × 1080).
