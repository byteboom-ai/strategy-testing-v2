"""Trade monitor: watches Version 2's trade records and sends ONE Discord report per trade, after that trade has closed.

A program of its own. It only READS the files Version 2 writes (state_v2/). It has no exchange client, no Claude client and no import from the
bot's code, so it cannot place, change or cancel anything, and a problem in here cannot reach the bot. See README.md in this folder.
"""
