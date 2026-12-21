"""Notebook rendering helpers.

In a Jupyter / IPython context, ``nb.show()`` returns an object that renders
as an inline ``<iframe>`` pointing at the running nebo daemon. The slice of
the run shown is determined by which kwargs are set — there is no separate
``view`` discriminator. Each slice maps directly to a URL query parameter,
so ``nb.show(metric="loss")`` becomes ``?run=<id>&metric=loss`` etc.

Where the iframe points is resolved per call (`_ui_base`), because there is
no fixed address any more: a project's daemon normally listens on a Unix
socket and its UI is served by the gateway under ``/p/<project>/``; a
direct-mode daemon serves on its own port; a remote one has a URL.
"""

from __future__ import annotations

import os
from html import escape
from typing import Any, Optional, Union
from urllib.parse import quote

from nebo.core.state import get_state


_SLICE_KWARGS = ("metric", "image", "audio", "text", "dag")


class _ShowHandle:
    """Renderable returned by :func:`show`. Has a ``_repr_html_`` that emits
    the iframe; in a non-notebook context, ``str()`` shows the URL."""

    def __init__(self, url: Optional[str], width: Union[str, int], height: Union[str, int],
                 hint: Optional[str] = None) -> None:
        self.url = url
        self.width = width
        self.height = height
        self.hint = hint

    def __repr__(self) -> str:
        if self.hint:
            return f"<nebo.show: {self.hint}>"
        return f"<nebo.show: {self.url}>"

    def _repr_html_(self) -> str:
        if not self.url:
            return f'<div style="color: #888; font-size: 13px;">{escape(self.hint or "nebo: nothing to show")}</div>'
        w = self.width if isinstance(self.width, str) else f"{self.width}px"
        h = self.height if isinstance(self.height, str) else f"{self.height}px"
        return (
            f'<iframe src="{escape(self.url)}" '
            f'width="{escape(str(w))}" height="{escape(str(h))}" '
            f'style="border: 1px solid #2a2a2a; border-radius: 6px;" '
            f'sandbox="allow-scripts allow-same-origin"></iframe>'
        )


def _ui_base(state: Any) -> tuple[Optional[str], Optional[str]]:
    """``(base URL ending in "/", None)`` for the UI showing this session's
    runs, or ``(None, hint)`` when nothing is serving it.

    Network mode: the UI is served by the daemon the SDK logs to. File mode:
    it is served by whichever daemon watches the directory the run file is
    in — found through the same registry the CLI uses.
    """
    from nebo.core.client import NetworkTransport
    from nebo.core.uri import Mode, resolve_uri

    transport = getattr(state, "_transport", None)
    if isinstance(transport, NetworkTransport):
        return transport._base_url.rstrip("/") + "/", None

    mode, dest = state._pending_mode, state._pending_dest
    if mode is None:
        # nb.init() hasn't run (e.g. nb.show(run=...) in a fresh kernel):
        # look where it would have logged.
        mode, dest = resolve_uri(os.environ.get("NEBO_URI"))
    if mode is not Mode.FILE:
        return dest.rstrip("/") + "/", None

    from nebo.core import registry
    from nebo.server.workspace import normalize_workspace, served_workspace

    # The open run's own directory beats the uri: the default uri is
    # relative, and a notebook may have changed directory since the run
    # opened (FileTransport pins it for exactly this).
    directory = getattr(transport, "logdir", None) or dest
    workspace, entry = served_workspace(normalize_workspace(directory))
    if entry is None:
        return None, (
            f"No nebo daemon is serving {workspace}. Start one with "
            "`nebo serve` in the project, then call nb.show() again."
        )
    if entry.socket and not registry.gateway_info():
        # A socket daemon is only reachable from a browser through the
        # gateway. nb.show() reports that rather than starting processes.
        return None, (
            f"The daemon for {workspace} is running, but the nebo gateway "
            "that serves its UI to browsers is not. Start it with "
            "`nebo gateway`, then call nb.show() again."
        )
    return entry.ui_url, None


def _param(key: str, value: str) -> str:
    # `/` is how streams nest and `.` how node ids are qualified; keeping
    # them literal leaves the URL readable. Everything else is escaped so a
    # name containing `&` or `#` can't truncate the query.
    return f"{key}={quote(str(value), safe='/')}"


def show(
    *,
    run: Optional[str] = None,
    node: Optional[str] = None,
    metric: Union[str, bool, None] = None,
    image: Union[str, bool, None] = None,
    audio: Union[str, bool, None] = None,
    text: Union[str, bool, None] = None,
    dag: bool = False,
    width: Union[str, int] = "100%",
    height: Union[str, int] = 600,
) -> _ShowHandle:
    """Return a Jupyter-renderable iframe of the daemon UI.

    Each slice kwarg is mutually exclusive: pick at most one, or pass
    nothing to show the full run dashboard.

    Args:
        run: Run ID to embed. Defaults to the currently active run.
        node: Node ID or function name. With no slice kwarg this shows
            the node's full detail card; combined with a slice, it
            filters that slice to the node.
        metric: ``str`` shows a single metric by name; ``True`` shows
            the metrics gallery for the run (or for ``node``).
        image: Same shape as ``metric`` for images.
        audio: Same shape as ``metric`` for audio recordings.
        text: Same shape as ``metric`` for text streams — a ``str``
            shows a single named stream, ``True`` the text panel
            (optionally filtered by ``node``).
        dag: ``True`` shows the DAG-only view.
        width, height: iframe dimensions. Strings (``"100%"``) or ints (px).

    Returns:
        A handle with ``_repr_html_`` for inline notebook display.
    """
    active = {
        "metric": metric,
        "image": image,
        "audio": audio,
        "text": text,
        "dag": dag,
    }
    truthy = {k: v for k, v in active.items() if v}
    if len(truthy) > 1:
        raise ValueError(
            f"At most one slice may be set; got {sorted(truthy)}. "
            "Pass nothing to show the full run."
        )

    state = get_state()
    run_id = run or state._active_run_id
    if run_id is None:
        return _ShowHandle(
            url=None,
            width=width,
            height=height,
            hint="No active run. Call nb.init() and start a run before nb.show().",
        )

    base, hint = _ui_base(state)
    if base is None:
        return _ShowHandle(url=None, width=width, height=height, hint=hint)

    parts: list[str] = [_param("run", run_id)]
    if node is not None:
        parts.append(_param("node", node))

    # Slice flags: a string value becomes the singular form (`metric=NAME`),
    # a True value becomes the plural-flag form (`metrics`). Bare flags
    # (logs / dag) are presence-only.
    if isinstance(metric, str):
        parts.append(_param("metric", metric))
    elif metric is True:
        parts.append("metrics")
    if isinstance(image, str):
        parts.append(_param("image", image))
    elif image is True:
        parts.append("images")
    if isinstance(audio, str):
        parts.append(_param("audio", audio))
    elif audio is True:
        parts.append("audios")
    if isinstance(text, str):
        parts.append(_param("text", text))
    elif text is True:
        parts.append("text")
    if dag:
        parts.append("dag")

    url = base + "?" + "&".join(parts)
    return _ShowHandle(url=url, width=width, height=height)
