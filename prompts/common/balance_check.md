BALANCE CHECK: decide whether this game can actually be won, and fix the game if it cannot.

WHY THIS TASK EXISTS: {reason}
Playthrough bot task: {bot_task_id}
{history}
A bot that keeps failing may be a bad bot or an unwinnable game. Another bot attempt cannot tell
the difference; a best-case model of the game can. Your job is to build that model and act on it.

STEPS
1. Read GAME_DESIGN.md (win/lose rules), the gameplay constants (rules headers, config, exported
   variables) and the level layout: spawn points, defenses, goal, distances. Read positions from the
   level data or the running game's state (launch_game + get_game_state); do not guess them.
2. Write tools/balance_sim.py: a small deterministic Python model of the core loop using those exact
   numbers. Model the BEST CASE first: a perfect player who always makes the best choice, knows the
   future and needs no travel or reaction time; enemies take the straight-line route. Search over
   the player's choices (beam search or exhaustive) rather than hand-writing one strategy.
3. Run it as-is, then again with realistic costs: +1 s and +2 s per player action (walking between
   stations, reacting). Report the outcome for each: margin left of the loss budget (lives, light,
   health...), and which enemies/obstacles cause the losses. Also compute per-route numbers, e.g. how
   long each enemy route spends inside each defense's reach versus how long a kill takes: a route
   no defense can kill in time is a design gap, not a bot problem.
4. Verdict:
   - GAME when the best case loses, or keeps less than about half of the loss budget, or loses with
     +1 s per action. A human player would hit the same wall.
   - BOT otherwise.
5. If GAME: make the smallest numeric change that keeps the +2 s case winnable with at least a third
   of the loss budget left. Change one or two numbers (a radius, a rate, a count, a speed, a
   position). Never add or remove mechanics, never change the win/lose conditions, and keep the
   design's intent. Try candidates in tools/balance_sim.py and pick the one with the most margin for
   the least change. Then update, together: the constant(s), GAME_DESIGN.md (every statement of the
   old number, plus a dated entry under a "## Balance decisions" heading: problem, evidence, change),
   any compile-time asserts and automation tests that pin the old number. Build and run the project
   tests. Rerun the sim to show the fixed numbers.
6. If BOT: change nothing in the game. Describe what the best-case player does (its order of
   actions, where it stands, when it switches) so the bot can copy it.
7. Always write BALANCE_REPORT.md at the repo root and commit it with tools/balance_sim.py. Its
   first line is exactly `Verdict: game` or `Verdict: bot`. Then: the numbers table from step 3, the
   change made (or none), and a short "Guidance for the bot" section. The controller reads this file
   and hands it to the bot's next attempt.

Do not edit tests/playthrough_bot.py -- the bot task owns it.
