"""FastAPI + HTMX web console (TM5, TM6, E7, H7, H8, SEC4, ADR-0008).

Owned by the console module (docs/build/BUILD_BRIEF.md section 4).

Build the app with :func:`snoozehire.console.app.create_app` from a
:class:`~snoozehire.console.context.ConsoleDeps` and
:class:`~snoozehire.console.settings.ConsoleSettings`.

* :mod:`.auth`: laptop token or Tailscale identity, CSRF, roles.
* :mod:`.sheet` and :mod:`.export`: the monitoring sheet, funnel and exports.
* :mod:`.routes`: sheet, Needs attention, run controls, setup wizard, settings, admin.
* :mod:`.ports`: what the console needs beyond the shared contracts.
"""
