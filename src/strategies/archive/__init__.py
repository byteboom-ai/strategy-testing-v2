"""Strategies that were taken out of the strategy set. Their code is kept here and is NOT active.

Nothing in the bot, the backtest, the data validation, the dashboard or the reports imports this folder, and `src.strategies.ALL` does
not list what is in it. A test (tests/test_s2_news_archived.py) holds both rules.

  s05_news.py   Strategy 5, News trading. Archived on 2026-12-30: it has no usable news data source and was never validated.
                Its number stays unused, so the other strategies keep their numbers (1-4, 6-10) in every record and report.

To bring a strategy back, a data source and a validation have to be approved first. Then: move the file back to src/strategies/, clear its
`skip_reason`, add the class to ALL in src/strategies/__init__.py, and add its data needs to NEEDS and NAMES in src/validate.py.
"""
