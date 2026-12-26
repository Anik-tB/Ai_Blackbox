# AI Black Box (aidbg)

A flight recorder for programs. When your program fails, aidbg keeps the values, the calls and the steps before the error, explains the cause, and suggests a fix.

![A recorded problem with its cause, patch and values](docs/problem.png)

## Start

Needs Python 3.10 or newer. Node.js is only needed to watch Node programs.

```bash
pip install -e .            # in this folder

cd your-project
aidbg up                    # server and dashboard on http://127.0.0.1:8765
aidbg run python app.py     # or: uvicorn main:app, flask run, node server.js, npm run dev...
```

Your code does not need any change. After an error:

```bash
aidbg incidents
aidbg explain 81B420C0
aidbg fix 81B420C0 --branch # applies the patch on a new Git branch, without a commit
```

To try it, use the [buggy demo](examples/buggy_app).

## What it does

- **Records** exceptions in Python (scripts, threads, asyncio, FastAPI, Flask, logged exceptions) and Node.js. For other programs it keeps the end of their error output when they fail.
- **Explains** with the real source code and the recorded values. Every explanation says whether it is *confirmed* by the values, *likely*, or *unknown*. It does not guess.
- **Suggests a patch** for missing None checks, mistyped names and keys, and similar errors. A patch is only shown if it applies to your files.
- **Writes a test** that repeats the failing call, when the arguments are simple values.
- **Groups** equal errors, counts them per hour, and opens a solved problem again when it comes back.
- **Asks an AI model** for a second opinion, if you configure one.

aidbg records exceptions. It does not notice wrong results that raise no error.

## Commands

| Command | |
|---|---|
| `up`, `down`, `status`, `doctor` | The server |
| `run PROGRAM` | Run and watch a program |
| `incidents` | List problems (`--all`, `--severity`, `--search`, `--json`) |
| `explain ID` | Cause and facts (`--ai` asks the model too) |
| `fix ID` | Show the patch (`--apply`, `--branch`, `--ai`) |
| `trace ID`, `logs ID` | Values, and what happened before |
| `resolve ID`, `ignore ID`, `open ID` | Change the state |
| `export ID -o report.md` | Write a report |

## In your code (optional)

```python
import aidbg

aidbg.add_breadcrumb("Payment started")
aidbg.set_tag("shop", "berlin")
aidbg.capture_exception(error)              # an error you handled yourself
app.add_middleware(aidbg.AidbgMiddleware)   # separate steps for each web request
```

## Privacy

- Everything stays on your computer, in `.aidbg/` of your project, unless you configure another database or an AI model.
- Passwords, tokens, keys, cookies and card numbers are hidden before a report leaves your program, and again on the server. This works by names and patterns, so it cannot find every secret. Add your own names with `AIDBG_REDACT=name1,name2`.
- The server only answers your own computer. To open it to others, set `AIDBG_TOKEN`.

## Settings

Copy `.env.example` to `.aidbg/env` in your project, or use environment variables.

- **AI model:** `AIDBG_AI_PROVIDER` is `anthropic`, `openai`, `gemini` or `ollama`, with `AIDBG_AI_MODEL` and the key of the provider. The error, the code around it and the recorded values are sent to that provider.
- **PostgreSQL or Supabase:** `pip install -e ".[postgres]"` and set `AIDBG_DATABASE_URL`.
- **Docker:** `AIDBG_TOKEN=... PROJECT=/path/to/code docker compose -f docker/docker-compose.yml up`

## Development

```bash
pip install -e ".[dev]"
pytest
```
