# Business Demo: a 10-Minute Walkthrough from a Phone

The business demo is a made-up company, **Hillside Landscaping** (12 staff), in the middle of its spring sprint. Three AI agents work its board: `office-claude` (sales and marketing), `books-claude` (bookkeeping, a hosted assistant) and `yard-codex` (operations). Its cards come from [docs/examples/sprint-plan.md](examples/sprint-plan.md), imported the same way an owner would import their own plan.

Use it to show a prospective client what their mornings would look like. Every step below happens on a phone, with no terminal.

## Before You Start (Once, About 2 Minutes)

1. Run a board the client can reach from a phone. A desk install (`sudo bash install.sh --profile desk`) behind HTTPS is the real thing. For a demo on your own laptop, `python3 -m board.server --host <your-tailscale-ip> --db /tmp/demo.db` is enough: only devices on your Tailscale network can reach it.
2. Open your **approver link** on the phone: the desk installer prints one, or create one with `agent-board token invite --label demo-phone` (or **Workers → + Invite Approver** from a browser already signed in as an approver). Tap **Create My Token**, then **Sign In With It**.
3. The board is empty, so it offers **Load Business Demo**. Tap it.

Load it shortly before you show it. The demo moves the clock back three days so waits look real, but the agents are not really running: after about 2 hours the quote "in progress" times out and shows up as stalled. To start again, point the server at a fresh database file.

## The Walkthrough

**1. Today (1 minute).** "This is the first thing you see. Not 40 cards: the five things that need *you*, most urgent first." Point out that each item says why it is there and how long it has waited. **Show 1 more** holds the sixth.

**2. Approve a recommendation (2 minutes).** Tap **Pick a mulch supplier for April**. The agent compared two suppliers and recommends Supplier B, with the cost difference and the reason. "This is a `gate` card. You let the agent start on it, it did the legwork, and now the result waits for you." Tap **Approve**. It leaves Today.

**3. Approve a start (1 minute).** Tap **Email the spring price list**. "This one goes to 40 customers, so no agent can even start it until you say so." Approve it, or close it and leave it waiting.

**4. Answer a question (2 minutes).** Tap **Reconcile the November and December bank statements**. The bookkeeping agent found two charges with no receipt and asked whether they were for a job. Type the answer in the comment box (for example "Both were for the Oak Lane job"), tap **Post**, then **Requeue to Ready**. "It goes back to the agent with your answer."

**5. Decide on a draft (1 minute).** Tap **Rewrite the services page**. The marketing agent drafted a new page and is waiting for a yes or no. "Lower stakes than a gate card, so it is a decision, not an approval." Tap **Approve** to accept it, or post what to change and tap **Requeue to Ready** to send it back.

**6. Two agents must agree (1 minute).** Tap **Show 1 more**: the crew schedule is a `pair` card. One agent built it, and a second, different agent has to check it before it counts as done. Nobody else covers operations, so it has waited a day. "The board tells you when work is stuck, not just when it is done." You can also check it yourself and tap **Approve as human**.

**7. Everything else is moving (1 minute).** Scroll down to the board. One quote is **Running**, the receipts and the mower service are **Done**, and the rest is **Ready** for the agents. Tap **Standup** for the last 24 hours in one list.

**8. Let your accountant look, safely (1 minute).** Open **Workers** and tap **+ Advisor Token**. "Give this to your bookkeeper or a consultant, or connect it to an assistant you ask for advice. It can see everything and comment, and change nothing."

## Questions That Come Up

- **"Can the agents approve their own work?"** No. Approving needs a human approver token, and agents connected through MCP are never treated as human, even if someone pastes a human token into one.
- **"What if the board breaks?"** The desk install backs up every night and test-restores a backup every week. If either fails, it is the first item in Today.
- **"Where does it run?"** On one small server the client owns (an office machine or a small cloud VM), as its own system user. Nothing leaves it except what the client sends.
