"""One place that returns the dash page text for the static page checks. Today the page is dash/index.html alone; when the page is assembled from parts (page track J1+) only this function changes, not the tests."""
import os

_INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "index.html")


def page_source():
    with open(_INDEX, encoding="utf-8") as f:
        return f.read()
