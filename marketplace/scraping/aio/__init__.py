"""The async scraper core: a Tor transport, per-site adapters, an async walk and one writer.

Nothing in production imports this package yet. It reuses the pure pieces split out of the
synchronous scrapers and `marketplace/scraping/walk.py`, and a test writes the same rows through
both paths from the same recorded responses.
"""
