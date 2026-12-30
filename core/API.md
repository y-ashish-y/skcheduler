# `skcheduler.core` API

Pure domain/timing library for daemon and desktop UI. Package `skcheduler.core`, namespace
`skcheduler.core`, caps `.Fs`, dep `time`. No process/network/UI code.

## Timing model

```blood
@derive(Eq, Show)
pub struct Timing {
    pub years: Vec<u64>     // 1..=9999
    pub months: Vec<u64>    // 1..=12
    pub days: Vec<u64>      // 1..=31 (day of month)
    pub weekdays: Vec<u64>  // 0..=6 (Sunday=0)
    pub hours: Vec<u64>     // 0..=23
    pub minutes: Vec<u64>   // 0..=59
}

@derive(Eq, Show)
pub struct TimingError { pub message: str }

@derive(Copy, Eq, Show)
pub struct LocalParts {
    pub year: i64
    pub month: u64
    pub day: u64
    pub weekday: u64
    pub hour: u64
    pub minute: u64
    pub second: u64
    pub offset_secs: i32
}
```

- Empty list = unrestricted for that dimension. All dimensions are ANDed (Cronicle semantics).
- `Option<Timing>.None` = on-demand only; `.Some(Timing::new())` (`{}` in JSON) = every minute.
- Parsed lists are sorted, deduplicated, and a list covering a complete fixed domain
  (months, days, weekdays, hours, minutes) is normalized to empty/unrestricted.

## Exact public signatures

### Timing construction and JSON

```blood
pub fn Timing.new() -> Timing
pub fn Timing.every_minute() -> Timing

pub fn parse_timing_value(v: std.json.Value) -> Option<Timing> fails { TimingError }
pub fn parse_timing_json(text: str) -> Result<Option<Timing>, TimingError>

pub fn timing_to_value(t: Timing) -> std.json.Value
pub fn timing_to_json(t: Timing) -> str
```

- `parse_timing_value` / `parse_timing_json`: JSON `null` -> `None` (on-demand); JSON object -> `Some`.
  Strict: unknown keys, duplicate keys, non-array dimensions, non-integer/negative entries,
  out-of-range entries, non-string `crontab`, and `crontab` combined with dimension keys fail.
- `crontab` convenience: `{"crontab": "30 4 * * *"}` parses as the equivalent dimensions.
- `timing_to_value` omits unrestricted dimensions (`{}` for every minute); `timing_to_json` is
  compact RFC 8259 JSON.

### Crontab import

```blood
pub fn crontab_to_timing(expr: str) -> Timing fails { TimingError }
pub fn try_crontab_to_timing(expr: str) -> Result<Timing, TimingError>
```

- 5 fields: `minute hour day-of-month month weekday`. Six fields (leading seconds) are rejected
  with a clear message.
- Supports `*`, lists, ranges (including wrap ranges like `22-2`), steps (`*/n`, `a-b/n`),
  and case-insensitive 3-letter month (`JAN`..`DEC`) / weekday (`SUN`..`SAT`) names.
  Weekday `7` maps to Sunday `0`.
- Day-of-month / weekday combination: Cronicle ANDs them, POSIX cron ORs them. If either field
  is `*` the common case is exact. If both fields are non-`*` the expression fails validation
  (`TimingError`) because OR semantics cannot be represented.
- Not supported: `@reboot` and other macros, `L`/`W`/`#`, `?`, seconds.

### Matching and timezone-aware iteration

```blood
pub fn matches_civil(
    t: Timing,
    year: i64,
    month: u64,
    day: u64,
    weekday: u64,
    hour: u64,
    minute: u64,
) -> bool

pub fn local_parts(unix_secs: i64, tz: time.TimeZone) -> LocalParts

pub fn next_match(t: Timing, after_unix: i64, tz: time.TimeZone) -> Option<i64>
pub fn matching_minutes_between(
    t: Timing,
    after_unix: i64,
    until_unix: i64,
    tz: time.TimeZone,
    limit: u64,
) -> Vec<i64>
```

- `matches_civil` checks already-computed local civil parts (weekday Sunday=0).
- `local_parts` uses `time.TimeZone.offset_at` and proleptic Gregorian conversion.
- `next_match` returns the next matching wall-clock minute strictly after `after_unix` as
  Unix epoch seconds. Scans at most ~5 years (`1830` local days), then returns `.None`.
- DST: spring-forward nonexistent local times are skipped; fall-back repeated local times
  fire once, at the earlier UTC occurrence (first pass). Only local wall time matters, so
  matching is stable across zone transitions.
- `matching_minutes_between` returns matching instants strictly after `after_unix` and
  `<= until_unix` (inclusive), ascending, deduplicated, capped at `limit`. Use it to advance a
  catch-up cursor: pass the last processed cursor as `after_unix` and now as `until_unix`, then
  set the cursor to the last returned element (or leave unchanged when empty).

### Timezone loading / validation

```blood
pub fn timezone_name_valid(name: str) -> bool
pub fn timezone_valid(name: str) -> bool needs { std.sys.Fs }
pub fn load_timezone(name: str) -> time.TimeZone needs { std.sys.Fs } fails { TimingError }
```

- `timezone_name_valid` is a pure syntactic/path-safety check (no filesystem).
- `timezone_valid` and `load_timezone` load from the system IANA zoneinfo database
  (`time.load_system`); they fail/return false for unknown zones and traversal names.
  No caching is performed; load once per event/call site and reuse the `TimeZone`.

### Formatting

```blood
pub fn timing_summary(timing: Option<Timing>) -> str
pub fn format_local(unix_secs: i64, tz: time.TimeZone) -> str
```

- `timing_summary` examples: `"On demand"` (`.None`), `"Every minute"`, `"Every hour at :00"`,
  `"Every hour at :00, :30"`, `"Daily at 04:30"`, `"Days [1] at 00:00"`,
  `"Months [1, 6] every hour at :00"`, `"Weekdays [Mon, Wed, Fri] at 09:00"`.
- `format_local` emits RFC 3339-like local time, e.g. `2024-03-10T01:30:00-05:00`, or
  `2024-01-01T00:00:00Z` when the offset is zero.

### Ids and validation helpers

```blood
pub const VERSION: str = "0.1.0"
pub fn random_id(seed: u64, len: u64) -> str
pub fn title_valid(title: str) -> bool
```

- `random_id` is deterministic SplitMix64 -> lowercase hex of exactly `len` chars
  (`random_id(0, 8) == "e220a839"`). For job ids: `"j"` + `random_id(seed, 10)`.
- `title_valid`: non-empty after `trim()`, at most 255 UTF-8 bytes.

### Script files

```blood
pub const SCRIPT_FILE_MAX_BYTES: u64 = 1_048_576u64;

pub fn script_file_resolve(raw: str, home: str) -> Result<str, str>
pub fn script_file_read(path: str) -> Result<str, str> needs { std.sys.Fs }
```

- `script_file_resolve`: trims the input; absolute paths pass through; `~` and `~/...` expand
  against `home`; empty, relative paths and `~` without `home` return an error message.
- `script_file_read`: validates the path exists, is not a directory, is non-empty, is at most
  `SCRIPT_FILE_MAX_BYTES` bytes, contains no NUL bytes, and is valid UTF-8; normalizes CRLF to LF.
  Errors are human-readable strings for the desktop picker and the MCP `script_path` tool error.
- Shared by the desktop event-editor **Choose File** picker and the daemon MCP bridge.

## Usage examples

Blood has no imports; name `skcheduler.core.*` directly. The package must depend on
`skcheduler.core` and its tests/roots provide `std.sys.SystemFs` (or `std.sys.Host`) for the
filesystem-backed timezone helpers.

```blood
// Parse event timing JSON and format its summary for the UI.
let parsed: Result<Option<skcheduler.core.Timing>, skcheduler.core.TimingError> =
    skcheduler.core.parse_timing_json(r#"{"crontab":"30 4 * * *"}"#)
let timing_opt: Option<skcheduler.core.Timing> = try { parsed? } catch {
    skcheduler.core.TimingError { .. } => .None,
}
let label = skcheduler.core.timing_summary(timing_opt) // "Daily at 04:30"
let timing_json = skcheduler.core.timing_to_json(timing_opt ?? skcheduler.core.Timing.new())
```

```blood
// Timezone-aware next fire time and catch-up drain (inside a root/test that provides Fs).
fn plan() needs { std.sys.Fs } fails { skcheduler.core.TimingError } {
    let ny = skcheduler.core.load_timezone("America/New_York")?
    let timing = skcheduler.core.crontab_to_timing("30 2 * * *")?
    let now = 1_710_050_400i64 // 2024-03-10T06:00:00Z = 01:00 EST
    let next = skcheduler.core.next_match(timing, now, ny)
    // next == .Some(1_710_138_600) // 2024-03-11 02:30 EDT; Mar 10 02:30 is a DST gap
    let due = skcheduler.core.matching_minutes_between(timing, now, now + 86_400i64 * 3, ny, 10u64)
    // due == [1_710_138_600, ...] // ascending, no duplicates
    let local = skcheduler.core.format_local(now, ny) // "2024-03-10T01:00:00-05:00"
    let _ = next
    let _ = due
    let _ = local
}
```

```blood
// Build a timing by hand (all fields are public) or with the empty constructor.
let t = skcheduler.core.Timing.new()
t.hours.push(4)
t.minutes.push(30)
// equivalent: skcheduler.core.crontab_to_timing("30 4 * * *")
```

Construct timings via `parse_timing_json`, `parse_timing_value`, `crontab_to_timing`,
`Timing.new()`, or struct literal with `Vec.new()` fields.

Catch-up cursor pattern:

```blood
let due = skcheduler.core.matching_minutes_between(t, cursor, now_unix, tz, 100u64)
for i in 0..due.len() {
    // launch a job for due[i] (or queue it if blocked)
    cursor = due[i]
}
```

Note: Blood values are affine; `Timing`, `time.TimeZone`, and `Vec` are not `Copy`. Pass them
where borrowed (normal function params are read borrows), and `.clone()` only when storing a
second owner (e.g. `timing_summary(.Some(t.clone()))`).
