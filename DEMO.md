# Demo script (60-90 seconds)

## Before you record

- Finish the [README setup](README.md#setup) for GitHub and Google, and restart Claude Desktop.
- Use a repo with 2 or 3 open issues that are fine to show in public, and add it to `GITHUB_REPOS`. In the script, replace `OWNER/REPO` with it and `12` with a real issue number.
- Use a calendar with nothing private on it tomorrow, and keep 3 pm free.
- Close the config file. It holds your token.
- Run all the prompts once. Then delete the test event and start a new chat.
- Cut out the waiting time when you edit.

## Script

| Time | Do or type | Say |
|---|---|---|
| 0:00-0:10 | Show an empty chat | "This is One MCP Gateway. It connects Claude to GitHub and Google Calendar through one small server on my own computer." |
| 0:10-0:22 | Type: **Which apps are connected in my gateway?** | "Many servers give the AI a separate tool for every action. This one always has five. Here, Claude checks what is connected." |
| 0:22-0:38 | Type: **List the open issues in OWNER/REPO, then tell me what issue 12 is about.** Open the tool call | "Claude searches for the right action, then runs it. The token can only read issues, and the gateway refuses repos I did not list." |
| 0:38-0:55 | Type: **Book one hour tomorrow at 3 pm to fix issue 12.** Pause on the approval box, if it appears, then approve. Show the event in Google Calendar | "Adding an event changes something, so it uses a separate write tool. If a write times out, it is never sent twice by the gateway." |
| 0:55-1:08 | Type: **I make sales reports in Excel and use HubSpot. What should I add to Claude?** | "It also suggests skills and connectors, with setup steps, from a fixed list." |
| 1:08-1:25 | Show the score tables in the README | "On eight new requests, the search put the right action first about five times, up from three. That is a small test, and the README lists its limits. The code is open source, under MIT." |
