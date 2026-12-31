"""dash/srv: the modules app.py is being split into (see reviews/DASH-REFACTOR-PLAN-2026-12-16.md).

Slice S0 only creates the package and the test-safe facade (srv.facade); no code lives here yet.
A srv module never imports `app`: prod runs `python3 app.py`, so the dash is `__main__`.
"""
