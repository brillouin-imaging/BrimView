import ipaddress
import socket
from urllib.parse import urlsplit

import panel as pn

from .environment import is_running_from_docker, running_from_pyodide
from .utils import catch_and_notify
from .logging import logger
from .widgets import CustomPMuiCard, PathSelectorMixin


def _assert_global_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> None:
    if getattr(addr, "scope_id", None) is not None or not addr.is_global:
        raise ValueError(f"Refusing non-public S3 endpoint host: {host!r}")


def validate_s3_url(raw_url: str, *, require_public_host: bool | None = None) -> str:
    """
    Validate that ``raw_url`` is a remote S3 / HTTP(S) URL rather than a local path or
    internal network address.

    When ``require_public_host`` is True (the default in Docker deployments), only ``https://``
    and ``s3://`` URLs are accepted and HTTP endpoint hostnames must resolve exclusively to
    globally routable IP addresses (preventing SSRF to loopback, cluster-internal, or cloud
    metadata endpoints).
    """
    url = raw_url.strip()
    if not url:
        raise ValueError("S3 URL cannot be empty.")

    if require_public_host is None:
        require_public_host = is_running_from_docker()

    parsed = urlsplit(url)
    allowed_schemes = {"https", "s3"} if require_public_host else {"https", "http", "s3"}
    scheme = parsed.scheme.lower()
    if scheme not in allowed_schemes:
        allowed_str = ", ".join(sorted(f"{s}://" for s in allowed_schemes))
        raise ValueError(f"Unsupported S3 URL scheme in {url!r}; expected one of: {allowed_str}")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"Invalid S3 URL (missing host or bucket): {url!r}")

    if require_public_host:
        lowered = hostname.lower().rstrip(".")
        if lowered == "localhost" or lowered.endswith(".localhost"):
            raise ValueError(f"Refusing non-public S3 endpoint host: {hostname!r}")

        # Always reject literal non-public IPs (works even for s3:// and without DNS).
        try:
            literal_ip = ipaddress.ip_address(hostname)
        except ValueError:
            literal_ip = None

        if literal_ip is not None:
            _assert_global_ip(literal_ip, hostname)
        elif scheme in {"http", "https"} and not running_from_pyodide:
            try:
                addrinfos = socket.getaddrinfo(hostname, None)
            except socket.gaierror as exc:
                raise ValueError(f"Could not resolve S3 endpoint host {hostname!r}: {exc}") from exc
            if not addrinfos:
                raise ValueError(f"Could not resolve S3 endpoint host {hostname!r}")
            for _, _, _, _, sockaddr in addrinfos:
                _assert_global_ip(ipaddress.ip_address(sockaddr[0]), hostname)

    return url


class S3FileSelector(PathSelectorMixin, pn.viewable.Viewer):

    def __init__(self, **params):
        super().__init__(**params)
        
        # S3 link input
        self.s3_load_button = pn.ui.Button(
            label="Load S3 file", color="primary", sizing_mode="stretch_width"
        )
        self.s3_load_button.on_click(self._load_s3_file)
        self.s3_link = pn.ui.TextInput(
            label="S3 Link",
            placeholder="Enter S3 link to a file",
            sizing_mode="stretch_width",
        )
        self.s3_link.param.watch(
            self._load_s3_file, ["enter_pressed"], onlychanged=False
        )

    def input_and_load_s3_file(self, s3_url: str):
        """Populate the S3 link field with ``s3_url`` and trigger loading it once ready."""
        self.s3_link.value = s3_url

        def _trigger_s3_loading():
            # Trigger the click of the button
            # https://discourse.holoviz.org/t/how-to-trigger-on-click-event-of-the-button-widget/1996/3
            self.s3_load_button.clicks += 1

        pn.state.onload(_trigger_s3_loading)

    @catch_and_notify(prefix="<b>Load S3 file: </b>")
    def _load_s3_file(self, event):
        s3_path = self.s3_link.value
        if s3_path:
            validated_url = validate_s3_url(s3_path)
            logger.info(f"Selected file: {validated_url}")
            self._after_path_select(validated_url)
        else:
            logger.info("No file selected.")

    def __panel__(self):
        return CustomPMuiCard(
            pn.ui.Column(self.s3_link, self.s3_load_button),
            collapsed=True,
            collapsible=True,
            sizing_mode="stretch_width",
            title="S3 online data", 
            margin=5
            )