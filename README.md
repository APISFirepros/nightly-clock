# nightly-clock

Runs a private repo's nightly workflow phases at fixed Eastern times (caches 11 PM,
reports 4 AM, morning 7 AM), because GitHub's `schedule:` crons run hours late.

- **Clock** keeps time with environment wait timers (`clock-wait-240`, `-60`, `-10`;
  no runner minutes while waiting) and starts **Phase** when one is due.
- **Phase** starts the target repo's workflows (one at a time where needed) and waits
  for them. Logs show item numbers only.
- **Keepalive** restarts the clock if its chain ever stops.

Which workflows run comes from a `# nightly:` tag in each of the target repo's workflow files.
Private settings (not in this repo): secret `TARGET_TOKEN`, variables `TARGET_REPO`
and `RELAY_PLAN` (fallback copy of the tags). Start the clock once from Actions → Clock → Run workflow.
