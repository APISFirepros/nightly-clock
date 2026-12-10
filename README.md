# nightly-clock

Starts a private workflow's nightly phases at fixed Eastern times (11 PM, 4 AM, 7 AM),
because GitHub's `schedule:` crons run hours late. Time is kept with environment wait
timers (`clock-wait-240`, `clock-wait-60`, `clock-wait-10`), which cost no runner minutes.
Needs secret `TARGET_TOKEN`. Start it once from Actions → Clock → Run workflow.
