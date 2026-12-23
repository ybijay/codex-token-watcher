# Codex token watcher

See where your Codex tokens and usage limits are going, live, in your browser. It is free, and it is
one plain Python script with nothing to install besides Python.

**It only meters Codex.** It reads the session logs that Codex saves on your computer. It does not
track Claude Code, Cursor or any other tool. Plain ChatGPT chats aren't itemized either, because they
aren't in those logs. If your plan shares one allowance between ChatGPT and Codex, chats only show up
as a higher limit percentage at the next Codex reading.

**Before you start:**

- **You need Python 3.9 or newer.** Windows doesn't include it, but it's a free download from
  [python.org](https://www.python.org/downloads/). To check what you have, run `py --version` on
  Windows or `python3 --version` on a Mac or Linux.
- **It opens as a web page in your browser.** There is no separate app window. The script runs a small
  web app on your own computer (localhost) at http://127.0.0.1:8765, and other computers can't open it.
  A console window stays open while it runs.

![Overview tab with made-up sample data](docs/overview.png)

## Run it

1. On this page, choose **Code > Download ZIP** and unzip it.
2. On Windows, double-click `run_watcher.bat`. On a Mac or Linux, run `python3 codex_watch.py`.
3. Your browser opens the page. Leave the console window open while you watch, and press Ctrl+C in it
   to stop.

It has been used on Windows with the Codex desktop app. Mac and Linux should work too, but nobody has
tried it there with real Codex logs yet.

## What it shows

- **Limits:** how much of each limit your plan reports is used, when it resets, and when you'll run
  out at the current pace.
- **Overview:** the current task, token totals, warnings, and what each message you sent cost.
- **Where tokens went & waste:** use by type of action, time spent polling running jobs, the biggest
  tool outputs, and compactions.
- **Limits & chart:** limit use and context size over time, and how many tokens you get per 1% of
  your limit by model, tier and effort.
- **Recent tool calls:** what Codex ran and how big each result was.

![Waste tab with made-up sample data](docs/waste.png)

## Privacy

The script only reads your log files, and it serves the page to your own computer only. It sends
nothing anywhere and has no telemetry. The page does show your prompts and commands, so check
screenshots before you share them.

## Options

| Option | What it does |
| --- | --- |
| `--dir PATH` | Watch a different sessions folder |
| `--days N` | Load logs written to in the last N days (default 3) |
| `--port N` | Use another port (default 8765) |
| `--replay FILE --speed 30` | Replay an old log at 30x speed |
| `--no-browser` | Don't open the browser automatically |

By default it watches `.codex/sessions` in your home folder (`%USERPROFILE%\.codex\sessions` on
Windows), or `$CODEX_HOME/sessions` if you set `CODEX_HOME`.

## Good to know

- Codex's log format is undocumented, so a Codex update can break some numbers until the script catches
  up.
- Older logs that Codex has compressed (`.jsonl.zst`) aren't read.
- Cost per message is an estimate. Codex reports limits in whole percents, and the limit covers your
  whole account, so other sessions running at the same time blur it.

## License

[MIT](LICENSE): free to use, change and share. This is an unofficial project and is not affiliated
with OpenAI.
